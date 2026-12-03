import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_check_queue import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import publish_next as publisher  # noqa: E402
import publish_peers as peers  # noqa: E402


IDLE_RULES = """
import datetime as dt

def day_target(day, previous):
    return dt.time(17, 40) if previous and previous[-1].hour == 15 else dt.time(15, 14)

def decide(now, today, previous):
    return now.time() >= day_target(now.date(), previous), "plan"
"""

PAWSTCARD_RULES = """
import datetime as dt

class bj:
    @staticmethod
    def parse_kst_stamp(stamp):
        instant = dt.datetime.fromisoformat(stamp)
        assert instant.utcoffset() == dt.timedelta(hours=9)
        return instant

    @staticmethod
    def kst(stamp):
        return stamp.astimezone(dt.timezone(dt.timedelta(hours=9)))

    @staticmethod
    def parse_stamp(stamp):
        instant = dt.datetime.fromisoformat(stamp)
        assert instant.utcoffset() == dt.timedelta(hours=-5)
        return instant

def check(now, published):
    if published and bj.kst(published[-1]).hour == now.hour:
        return "previous hour"
"""


class PeerScheduleTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.queue = self.root / "pawstcard-queue"
        self.queue.mkdir()
        self.slot = self.root / "daily-slot.json"
        self.when = dt.datetime(2026, 12, 4, 14, 30, tzinfo=peers.KST)
        self.tips = {}
        for site, filename, source in (("idle", "publish_next.py", IDLE_RULES),
                                       ("pawstcard", "slot_rules.py", PAWSTCARD_RULES)):
            repo = self.repo(site)
            (repo / "scripts").mkdir(parents=True)
            (repo / "scripts" / filename).write_text(source)
            (repo / peers.PUBLIC_POSTS[site]).mkdir(parents=True)
            peers.git(repo, "init", "--quiet")
            self.snapshot(site)
        self.write_slot()
        self.remote = patch.object(peers, "current_remote", side_effect=lambda repo, site: self.tips[site])
        self.remote.start()
        self.addCleanup(self.remote.stop)

    def repo(self, site):
        return self.root / (site + "-publish") / "repo"

    def snapshot(self, site):
        repo = self.repo(site)
        peers.git(repo, "add", "--all")
        peers.git(repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "--quiet", "-m", "fixture")
        tip = peers.git(repo, "rev-parse", "HEAD").strip()
        peers.git(repo, "update-ref", peers.MAIN, tip)
        self.tips[site] = tip

    def post(self, site, name, **meta):
        path = self.repo(site) / peers.PUBLIC_POSTS[site] / (name + ".md")
        self.write_header(path, meta)
        self.snapshot(site)

    def queued(self, name, **meta):
        path = self.queue / (name + ".md")
        self.write_header(path, {"slug": name, **meta})
        return path

    def write_header(self, path, meta):
        header = "\n".join(f"{key}: {value}" for key, value in meta.items())
        path.write_bytes(f"---\n{header}\n---\n".encode() + b"\xff private body")

    def write_slot(self, day=None):
        publisher.write_json(self.slot, {"day": str(day or self.when.date()), "slot": "17:45"})

    def reservations(self, when=None):
        return peers.reservations(self.root, self.slot, self.queue, when or self.when)

    def pawstcard(self):
        return peers.installed_ticks(self.root, self.queue, "pawstcard", self.when)

    def test_next_day_has_a_slot_without_draft_daily_input(self):
        yesterday = self.when.date() - dt.timedelta(days=1)
        self.post("idle", "earlier", date=yesterday, time='"15:14"')
        self.post("pawstcard", "earlier", published_at=f"{yesterday}T12:10+09:00")
        self.queued("future", publish_at="2026-12-04T07:00-05:00")
        reserved = self.reservations()
        self.assertEqual(self.pawstcard(), set())
        self.assertIn(17 * 60 + 35, reserved)
        self.assertIn(17 * 60 + 45, reserved)
        self.assertNotIn(15 * 60 + 15, reserved)
        self.assertIsNotNone(publisher.slot_for(self.when.date(), set(), reserved, not_before=870))

    def test_idle_overdue_blocks_later_ticks_until_real_publication(self):
        self.assertIn(16 * 60 + 5, self.reservations())
        self.post("idle", "today", date=self.when.date(), time='"15:14"')
        blocked = self.reservations(self.when.replace(hour=16))
        self.assertIn(15 * 60 + 15, blocked)
        self.assertNotIn(16 * 60 + 5, blocked)

    def test_pawstcard_floor_and_actual_stamp_are_distinct(self):
        self.queued("waiting", publish_at="2026-12-04T00:32-05:00")
        blocked = self.pawstcard()
        self.assertNotIn(14 * 60 + 20, blocked)
        self.assertIn(14 * 60 + 25, blocked)
        self.assertIn(17 * 60 + 55, blocked)
        self.post("pawstcard", "waiting", published_at="2026-12-04T14:24+09:00")
        self.assertEqual(self.pawstcard(), {14 * 60 + 15, 14 * 60 + 20, 14 * 60 + 25})

    def test_pawstcard_prior_hour_and_no_publish_proof(self):
        self.post("pawstcard", "old", published_at="2026-12-03T16:10+09:00")
        path = self.queued("next", publish_at="2026-12-04T04:00-05:00")
        self.assertEqual(self.pawstcard(), set())
        self.write_header(path, {"slug": "next", "publish_at": "2026-12-04T01:00-05:00"})
        self.assertIn(16 * 60 + 55, self.pawstcard())
        self.assertIn(17 * 60 + 55, self.pawstcard())
        self.assertNotIn(16 * 60 + 5, self.pawstcard())
        path.unlink()
        self.assertEqual(self.pawstcard(), set())
        self.queue.rmdir()
        with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
            self.pawstcard()

    def test_pawstcard_translation_backfill_holds_even_with_actual_original(self):
        self.post("pawstcard", "today", published_at="2026-12-04T14:05+09:00")
        (self.queue / "today.ko.md").write_bytes(b"\xff")
        blocked = self.pawstcard()
        self.assertIn(12 * 60, blocked)
        self.assertIn(17 * 60 + 50, blocked)

    def test_pawstcard_completed_backfill_blocks_ticks_without_using_original_slot(self):
        self.when = self.when.replace(hour=16, minute=15)
        self.post("pawstcard", "old", published_at="2026-12-03T15:05+09:00")
        self.post("pawstcard", "old.ko", published_at="2026-12-04T16:05+09:00")
        blocked = self.pawstcard()
        self.assertEqual(blocked, {16 * 60, 16 * 60 + 5, 16 * 60 + 10})
        for minute in (0, 5, 10):
            self.assertFalse(publisher.can_publish(self.when.replace(minute=minute), 16 * 60, set(), blocked))

        self.queued("next", publish_at="2026-12-04T00:00-05:00")
        blocked = self.pawstcard()
        self.assertNotIn(15 * 60 + 15, blocked)
        self.assertIn(16 * 60 + 30, blocked)

    def test_pawstcard_original_cap_and_same_day_translation_ticks(self):
        self.when = self.when.replace(hour=16, minute=15)
        self.post("pawstcard", "old", published_at="2026-12-03T13:00+09:00")
        self.post("pawstcard", "today", published_at="2026-12-04T15:05+09:00")
        self.post("pawstcard", "today.ko", published_at="2026-12-04T15:05+09:00")
        self.post("pawstcard", "old.ko", published_at="2026-12-04T16:05+09:00")
        self.queued("next", publish_at="2026-12-04T00:00-05:00")
        self.assertEqual(self.pawstcard(), {hour * 60 + minute for hour in (15, 16) for minute in (0, 5, 10)})

    def test_pawstcard_unconfirmed_public_translation_holds(self):
        self.post("pawstcard", "old", published_at="2026-12-03T13:00+09:00")
        for meta in ({"published_at": "2026-12-04T14:31+09:00"},
                     {"published_at": "not a time"}, {}):
            with self.subTest(meta=meta):
                self.post("pawstcard", "old.ko", **meta)
                with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
                    self.pawstcard()

        self.post("pawstcard", "old.ko", published_at="2026-12-03T13:00+09:00")
        self.post("pawstcard", "orphan.ko", published_at="2026-12-04T14:15+09:00")
        with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
            self.pawstcard()

    def test_future_and_duplicate_publications_hold(self):
        self.post("pawstcard", "future", published_at="2026-12-04T15:00+09:00")
        with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
            self.pawstcard()
        self.post("pawstcard", "second", published_at="2026-12-04T13:00+09:00")
        with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
            self.pawstcard()
        self.post("idle", "first", date="2026-12-03", time="15:10")
        self.post("idle", "second", date="2026-12-03", time="15:10")
        with self.assertRaisesRegex(peers.PeerUnavailable, "idle"):
            peers.installed_ticks(self.root, self.queue, "idle", self.when)

    def test_stale_remote_or_active_lock_holds(self):
        tip = self.tips["pawstcard"]
        self.tips["pawstcard"] = "0" * 40
        with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
            self.pawstcard()
        self.tips["pawstcard"] = tip
        lock = self.repo("pawstcard").parent / "lock"
        lock.mkdir()
        with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
            self.pawstcard()
        (lock / "pid").write_text(str(os.getpid()))
        with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
            self.pawstcard()
        self.assertEqual((lock / "pid").read_text(), str(os.getpid()))

    def test_w01_missing_stale_future_and_malformed_records_hold(self):
        self.slot.unlink()
        with self.assertRaisesRegex(peers.PeerUnavailable, "ipe.rest"):
            self.reservations()
        for relative in (-1, 1):
            self.write_slot(self.when.date() + dt.timedelta(days=relative))
            with self.assertRaisesRegex(peers.PeerUnavailable, "ipe.rest"):
                self.reservations()
        for invalid in ('{"day":', '{"day":"2026-12-04","slot":"15:10","slot":"17:45"}'):
            self.slot.write_text(invalid)
            with self.assertRaisesRegex(peers.PeerUnavailable, "ipe.rest"):
                self.reservations()

    def test_concurrent_queue_and_slot_changes_fail_soft(self):
        tip = self.tips["pawstcard"]

        def mutate_queue(repo, site):
            self.queued("waiting", publish_at="2026-12-04T02:00-05:00")
            return tip

        with patch.object(peers, "current_remote", side_effect=mutate_queue):
            with self.assertRaisesRegex(peers.PeerUnavailable, "pawstcard"):
                self.pawstcard()

        def replace_slot(root, queue, site, when):
            if site == "idle":
                self.write_slot()
            return set()

        with patch.object(peers, "installed_ticks", side_effect=replace_slot):
            with self.assertRaisesRegex(peers.PeerUnavailable, "changed"):
                self.reservations()

    def test_wrong_origin_is_rejected_without_transport(self):
        self.remote.stop()
        with patch.object(peers, "git", return_value="https://elsewhere.invalid/idle-rest.git\n") as git:
            with self.assertRaisesRegex(ValueError, "unexpected peer origin"):
                peers.current_remote(self.repo("idle"), "idle")
        git.assert_called_once()


if __name__ == "__main__":
    unittest.main()
