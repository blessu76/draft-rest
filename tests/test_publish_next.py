import contextlib
import datetime as dt
import errno
import fcntl
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_check_queue import ROOT, write

sys.path.insert(0, str(ROOT / "scripts"))
import publish_next as publisher  # noqa: E402

WHEN = dt.datetime(2026, 12, 2, 17, 50, tzinfo=publisher.KST)


def reviewed(queue, slug):
    write(queue, slug)
    folder = queue / "posts" / slug
    for rel in publisher.LANG_FILES.values():
        path = folder / rel
        text = path.read_text(encoding="utf-8").replace(
            "copy_review: legacy-2026-11-14", "copy_review: iris\ncopy_review_date: 2026-12-01")
        if rel == publisher.LANG_FILES["ko"]:
            text = text.replace("가" * 1400, "합성원고입니다 " * 175)
        path.write_text(text, encoding="utf-8")
    proof = {"slug": slug, "reviewer": "iris", "date": "2026-12-01"}
    for lang in ("en", "ko"):
        proof[lang + "_sha256"] = hashlib.sha256((folder / (lang + ".md")).read_bytes()).hexdigest()
    (folder / "iris-review.json").write_text(json.dumps(proof), encoding="utf-8")
    return folder


class ExternalPublishTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.state = root / "state"
        self.state.mkdir()
        self.repo = self.state / "repo"
        self.queue = root / "private"
        # Reuse the tracked tree while giving simulated pushes a complete history in CI.
        objects = publisher.git(ROOT, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.strip()
        tree = publisher.git(ROOT, "rev-parse", "HEAD^{tree}").stdout.strip()
        publisher.git(self.state, "init", "--quiet", "--initial-branch=main", str(self.repo))
        (self.repo / ".git/objects/info/alternates").write_text(objects + "\n", encoding="utf-8")
        self.head = publisher.git(
            self.repo, *publisher.auto_publish.BOT, "commit-tree", tree, "-m", "Test site snapshot",
        ).stdout.strip()
        publisher.git(self.repo, "update-ref", "HEAD", self.head)
        publisher.git(self.repo, "remote", "add", "origin", str(self.repo))
        publisher.git(self.repo, "update-ref", publisher.MAIN, self.head)
        self.peer = root / "peer.json"
        self.peer.write_text('{"day":"2026-12-02","slot":"12:00"}')
        self.args = SimpleNamespace(repo=self.repo, queue=self.queue, dry_run=True,
                                    verify_cutover=False, gh="gh", peer_slot=self.peer,
                                    peer_root=root, pawstcard_queue=root / "pawstcard-queue")
        schedules = patch.object(publisher.publish_peers, "installed_ticks", return_value=set())
        self.schedules = schedules.start()
        self.addCleanup(schedules.stop)
        publisher.write_json(self.state / "writer.json", publisher.WRITER)
        cutover = patch.object(publisher, "verify_cutover")
        self.cutover = cutover.start()
        self.addCleanup(cutover.stop)
        self.log = io.StringIO()
        redirect = contextlib.redirect_stdout(self.log)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def order(self, *slugs):
        publisher.write_json(self.state / "queue-order.json", list(slugs))

    def cli(self, mode):
        return publisher.main([mode, "--state-dir", str(self.state), "--queue", str(self.queue),
                               "--peer-slot", str(self.peer)])

    def tick(self, verify=lambda slug: False, now=lambda: WHEN):
        return publisher.publish_tick(self.args, self.state, now=now, verify=verify)

    def test_dry_run_skips_old_unreviewed_post_and_leaves_persistent_files_untouched(self):
        write(self.queue, "a-unreviewed")
        reviewed(self.queue, "b-reviewed-but-not-ordered")
        reviewed(self.queue, "c-reviewed")
        self.order("c-reviewed")
        before = {file: file.read_bytes() for file in self.queue.rglob("*") if file.is_file()}
        state_before = sorted(self.state.iterdir())
        real_gates = publisher.run_gates
        with patch.object(publisher, "fetch_main") as fetch, patch.object(
            publisher, "run_gates", side_effect=lambda work, full: real_gates(work, full=False)
        ):
            self.tick()
            self.tick()
        fetch.assert_not_called()
        self.assertEqual(self.log.getvalue().count("DRY_RUN OK c-reviewed"), 2)
        self.assertIn("eligible 1/7", self.log.getvalue())
        self.assertEqual(sorted(self.state.iterdir()), state_before)
        self.assertEqual(publisher.git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.head)
        self.assertEqual(before, {file: file.read_bytes() for file in self.queue.rglob("*") if file.is_file()})

    def test_missing_review_evidence_and_translation_are_hard_gates(self):
        first = reviewed(self.queue, "a-translation")
        path = first / publisher.LANG_FILES["tr"]
        path.write_text(path.read_text().replace("copy_review: iris", "copy_review: legacy-2026-11-14"))
        second = reviewed(self.queue, "b-tampered")
        reviewed(self.queue, "c-reviewed")
        self.order("a-translation", "b-tampered", "c-reviewed")
        with (second / "en.md").open("a") as handle:
            handle.write("changed after review\n")
        with patch.object(publisher, "run_gates") as gates:
            with self.assertRaisesRegex(publisher.GateError, "first queued post a-translation"):
                self.tick()
        gates.assert_not_called()
        self.assertIn("REJECTED a-translation", self.log.getvalue())
        self.assertIn("en_sha256", self.log.getvalue())

    def test_failed_build_cannot_commit_or_push(self):
        reviewed(self.queue, "checked-post")
        self.order("checked-post")
        self.args.dry_run = False
        real_git = publisher.git
        with patch.object(publisher, "fetch_main"), patch.object(publisher, "git", wraps=real_git) as git:
            with patch.object(publisher, "run_gates", side_effect=publisher.GateError("synthetic sitemap failure")):
                with self.assertRaisesRegex(publisher.GateError, "sitemap failure"):
                    self.tick()
        self.assertFalse(any("commit" in args or "push" in args for args, _ in git.call_args_list))
        self.assertEqual(json.loads((self.state / "pending.json").read_text()), {})
        self.assertEqual(publisher.git(self.repo, "rev-parse", publisher.MAIN).stdout.strip(), self.head)

    def test_ambiguous_push_reconciles_and_rechecks_live_without_publishing_again(self):
        reviewed(self.queue, "first-post")
        reviewed(self.queue, "second-post")
        self.order("first-post", "second-post")
        real_git = publisher.git
        real_gates = publisher.run_gates
        attempts = []

        def simulated_git(work, *args, **kwargs):
            if args[0] != "push":
                return real_git(work, *args, **kwargs)
            attempts.append(args)
            # Model a remote that received the commit before the connection failed.
            real_git(self.repo, "fetch", "--quiet", "--no-tags", str(work), "HEAD:" + publisher.MAIN)
            raise subprocess.TimeoutExpired(["git", "push"], 90)

        with patch.object(publisher, "fetch_main"), patch.object(publisher, "git", side_effect=simulated_git):
            with patch.object(publisher, "run_gates", side_effect=lambda work, full: real_gates(work, full=False)):
                self.args.dry_run = False
                with self.assertRaises(publisher.RetryError):
                    self.tick()
                self.tick()
                self.assertIn("first-post", json.loads((self.state / "pending.json").read_text()))
                self.tick(verify=lambda slug: slug == "first-post")
        self.assertEqual(attempts, [("push", "--quiet", "origin", "HEAD:refs/heads/main")])
        self.assertEqual(json.loads((self.state / "pending.json").read_text()), {})
        self.assertIn("LIVE first-post", self.log.getvalue())
        files = real_git(self.repo, "diff", "--name-only", self.head, publisher.MAIN).stdout.splitlines()
        self.assertEqual({path for path in files if path.startswith("posts/")}, {
            "posts/first-post/" + rel.as_posix() for rel in publisher.LANG_FILES.values()
        })

    def test_hard_failure_latches_across_ticks_and_dry_run_can_diagnose(self):
        with patch.object(publisher, "publish_tick", side_effect=publisher.GateError("synthetic build")) as tick:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.cli("--publish"), 1)
                self.assertEqual(self.cli("--publish"), 1)
            self.assertEqual(tick.call_count, 1)
        with patch.object(publisher, "publish_tick") as tick:
            self.assertEqual(self.cli("--dry-run"), 0)
            tick.assert_called_once()
        self.assertEqual(json.loads((self.state / "FAILED").read_text()), {"reason": "synthetic build"})

    def test_soft_failure_preserves_pending_and_clean_tick_clears_warning(self):
        receipt = {"sample": "a" * 40}
        publisher.write_json(self.state / "pending.json", receipt)
        with patch.object(publisher, "publish_tick", side_effect=publisher.RetryError("unconfirmed")):
            self.assertEqual(self.cli("--publish"), 0)
        self.assertFalse((self.state / "FAILED").exists())
        self.assertEqual(json.loads((self.state / "SOFT_ALERT").read_text())["pending"], receipt)
        (self.state / "pending.json").unlink()
        with patch.object(publisher, "publish_tick"):
            self.assertEqual(self.cli("--publish"), 0)
        self.assertFalse((self.state / "SOFT_ALERT").exists())

    def test_low_stock_marker_clears_at_seven_eligible_posts(self):
        publisher.stock_flag(self.state, 6)
        self.assertEqual(json.loads((self.state / "low_queue").read_text()), {"eligible": 6, "target": 7})
        publisher.stock_flag(self.state, 7)
        self.assertFalse((self.state / "low_queue").exists())

    def test_cutover_rechecked_and_refused_before_push(self):
        reviewed(self.queue, "checked-post")
        self.order("checked-post")
        self.args.dry_run = False
        self.cutover.side_effect = [None, publisher.RetryError("legacy re-enabled")]
        real_gates = publisher.run_gates
        with (patch.object(publisher, "fetch_main"), patch.object(publisher, "git", wraps=publisher.git) as git,
              patch.object(publisher, "run_gates", side_effect=lambda work, full: real_gates(work, full=False))):
            with self.assertRaisesRegex(publisher.RetryError, "legacy re-enabled"):
                self.tick()
        self.assertEqual(self.cutover.call_count, 2)
        self.assertFalse(any("push" in args for args, _ in git.call_args_list))
        self.assertEqual(json.loads((self.state / "pending.json").read_text()), {})

    def test_late_peer_slot_or_date_change_stops_before_push(self):
        reviewed(self.queue, "checked-post")
        self.order("checked-post")
        self.args.dry_run = False
        real_gates = publisher.run_gates
        for change in ("peer", "pawstcard", "date", "during_final_peer_read"):
            with self.subTest(change=change):
                self.schedules.side_effect = None
                self.peer.write_text('{"day":"2026-12-02","slot":"12:00"}')

                def gates(work, full):
                    real_gates(work, full=False)
                    if change == "peer":
                        self.peer.write_text('{"day":"2026-12-02","slot":"17:45"}')
                    if change == "pawstcard":
                        self.schedules.side_effect = lambda root, queue, site, when: (
                            {1070} if site == "pawstcard" else set()
                        )

                tomorrow = WHEN + dt.timedelta(days=1)
                times = iter([WHEN, WHEN, tomorrow if change == "date" else WHEN, WHEN,
                              tomorrow if change == "during_final_peer_read" else WHEN])
                with (patch.object(publisher, "fetch_main"), patch.object(publisher, "git", wraps=publisher.git) as git,
                      patch.object(publisher, "run_gates", side_effect=gates)):
                    with self.assertRaises(publisher.RetryError):
                        self.tick(now=lambda: next(times))
                self.assertFalse(any("push" in args for args, _ in git.call_args_list))
                self.assertEqual(json.loads((self.state / "pending.json").read_text()), {})

    def test_unknown_peer_schedule_soft_alert_preserves_pending_and_removes_unsafe_slot(self):
        reviewed(self.queue, "checked-post")
        self.order("checked-post")
        publisher.write_json(self.state / "slot.json", {"day": str(WHEN.date()), "minute": 1070})
        publisher.write_json(self.state / "pawstcard-day.json", {"day": str(WHEN.date()), "no_publish": True})
        publisher.write_json(self.state / "reservations.json", [])
        self.schedules.side_effect = publisher.publish_peers.PeerUnavailable("peer schedule unconfirmed")
        pending = {"prior-post": self.head}
        tick = publisher.publish_tick
        with (patch.object(publisher, "fetch_main"), patch.object(publisher, "reconcile", return_value=pending),
              patch.object(publisher, "publish_tick", side_effect=lambda args, state:
                           tick(args, state, now=lambda: WHEN)),
              patch.object(publisher, "run_gates") as gates):
            self.assertEqual(self.cli("--publish"), 0)
        gates.assert_not_called()
        self.assertFalse((self.state / "slot.json").exists())
        self.assertFalse((self.state / "FAILED").exists())
        self.assertEqual(json.loads((self.state / "SOFT_ALERT").read_text()),
                         {"reason": "peer schedule unconfirmed", "pending": pending})

    def test_missing_writer_approval_stops_before_build_or_push(self):
        reviewed(self.queue, "checked-post")
        self.order("checked-post")
        self.args.dry_run = False
        (self.state / "writer.json").unlink()
        with patch.object(publisher, "fetch_main"), patch.object(publisher, "run_gates") as gates:
            with self.assertRaisesRegex(publisher.RetryError, "single-writer"):
                self.tick()
        gates.assert_not_called()
        self.cutover.assert_not_called()

    def test_snapshot_build_only_gets_final_public_source_fields(self):
        folder = reviewed(self.queue, "checked-post")
        file = folder / publisher.LANG_FILES["tr"]
        file.write_text(file.read_text().replace("draft: true", "draft: true\nreview_hash: private\n# evidence"))
        scratch = self.state / "scratch"
        work = self.state / "work"
        sources = publisher.copy_reviewed_post(self.queue, scratch, work, "checked-post", WHEN.date())
        publisher.publish_post.publish(work, "checked-post", WHEN)
        self.assertEqual(len(sources), len(publisher.LANG_FILES))
        self.assertFalse((work / "posts/checked-post/iris-review.json").exists())
        final = (work / "posts/checked-post" / publisher.LANG_FILES["tr"]).read_text()
        self.assertNotIn("review_hash", final)
        self.assertNotIn("draft: true", final)
        self.assertNotIn("# evidence", final)
        self.assertIn("copy_review: iris", final)
        self.assertIn("published: 2026-12-02T17:50:00+09:00", final)

    def test_repository_inside_queue_refused_before_start(self):
        with contextlib.redirect_stderr(io.StringIO()), patch.object(publisher, "publish_tick") as tick:
            with self.assertRaises(SystemExit) as ex:
                publisher.main(["--dry-run", "--state-dir", str(self.state),
                                "--repo", str(self.repo), "--queue", str(self.repo / "private")])
        self.assertEqual(ex.exception.code, 2)
        tick.assert_not_called()

    def test_second_live_process_skips_without_fetching(self):
        with (self.state / "publish.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(publisher, "publish_tick") as tick:
                self.assertEqual(publisher.main(["--publish", "--state-dir", str(self.state),
                                                "--queue", str(self.queue)]), 0)
        tick.assert_not_called()
        self.assertIn("holds the lock", self.log.getvalue())


class SlotTest(unittest.TestCase):
    def test_fixed_slot_avoids_existing_windows_and_reserved_ticks(self):
        day = WHEN.date()
        blocked = publisher.publish_peers.ticks_for_minutes([15 * 60 + 6])
        self.assertEqual(blocked, {15 * 60, 15 * 60 + 5, 15 * 60 + 10})
        minute = publisher.slot_for(day, {16}, blocked)
        self.assertEqual(publisher.slot_for(day, {16}, blocked), minute)
        self.assertLessEqual(minute, publisher.LAST_SLOT)
        slot = dt.datetime.combine(day, dt.time(*divmod(minute, 60)), publisher.KST)
        self.assertFalse(publisher.auto_publish.in_push_blocked(slot))
        self.assertNotIn(publisher.next_tick(minute), blocked)
        self.assertNotEqual(publisher.next_tick(minute) // 60, 16)
        for hour, minute in [(13, 20), (15, 10), (16, 15), (17, 55), (18, 0)]:
            when = WHEN.replace(hour=hour, minute=minute)
            self.assertFalse(publisher.can_publish(when, 12 * 60, {16}, blocked))
        self.assertTrue(publisher.can_publish(WHEN.replace(minute=54), 12 * 60, set(), set()))

    def test_reservation_added_after_plan_replaces_slot_and_persists_it(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            when = WHEN.replace(hour=12, minute=0)
            publisher.write_json(state / "slot.json", {"day": str(when.date()), "minute": 910})
            reserved = {905, 910, 915}
            minute = publisher.daily_slot(state, when, set(), reserved, dry_run=True)
            self.assertEqual(json.loads((state / "slot.json").read_text())["minute"], 910)
            self.assertEqual(publisher.daily_slot(state, when, set(), reserved, dry_run=False), minute)
            self.assertEqual(json.loads((state / "slot.json").read_text())["minute"], minute)
            self.assertNotIn(publisher.next_tick(minute), reserved)
            held = set(range(12 * 60, publisher.LAST_SLOT + 1, publisher.TICK))
            self.assertIsNone(publisher.daily_slot(state, when, set(), held, dry_run=True))
            self.assertTrue((state / "slot.json").exists())
            self.assertIsNone(publisher.daily_slot(state, when, set(), held, dry_run=False))
            self.assertFalse((state / "slot.json").exists())


class ScratchTest(unittest.TestCase):
    def test_cleanup_retries_transient_directory_not_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            real_rmtree = publisher.shutil.rmtree

            def remove_on_retry(path):
                if remove.call_count == 1:
                    raise OSError(errno.ENOTEMPTY, "busy")
                return real_rmtree(path)

            with patch.object(publisher.shutil, "rmtree", side_effect=remove_on_retry) as remove:
                with publisher.private_scratch(Path(directory)) as scratch:
                    self.assertEqual(scratch.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(scratch.parent, Path(directory))
            self.assertEqual(remove.call_count, 2)
            self.assertFalse(scratch.exists())

    def test_cleanup_failure_keeps_original_soft_error(self):
        with tempfile.TemporaryDirectory() as directory:
            stderr = io.StringIO()
            with (contextlib.redirect_stderr(stderr),
                  patch.object(publisher, "remove_scratch", side_effect=OSError("private path"))):
                with self.assertRaisesRegex(publisher.RetryError, "peer changed"):
                    with publisher.private_scratch(Path(directory)):
                        raise publisher.RetryError("peer changed")
                with self.assertRaisesRegex(publisher.GateError, "could not remove private"):
                    with publisher.private_scratch(Path(directory)):
                        pass
            self.assertIn("could not remove private publication scratch", stderr.getvalue())
            self.assertNotIn("private path", stderr.getvalue())


class CutoverTest(unittest.TestCase):
    def test_active_wrong_and_unfinished_workflows_fail_closed(self):
        workflow = {"id": publisher.LEGACY_WORKFLOW, "path": publisher.LEGACY_PATH, "state": "disabled_manually"}
        reads = []

        def api(gh, endpoint):
            if "/runs?" not in endpoint:
                return workflow
            reads.append(endpoint)
            return {"total_count": unfinished if "status=waiting" in endpoint else 0, "workflow_runs": []}

        with (patch.object(publisher, "git", return_value=SimpleNamespace(stdout="https://github.com/blessu76/draft-rest.git\n")) as git,
              patch.object(publisher, "github_json", side_effect=api)):
            unfinished = 0
            publisher.verify_cutover(Path("/synthetic"), "gh")
            self.assertEqual(len(reads), len(publisher.ACTIVE_RUNS))
            unfinished = 1
            with self.assertRaisesRegex(publisher.RetryError, "unfinished runs"):
                publisher.verify_cutover(Path("/synthetic"), "gh")
            workflow["state"] = "active"
            with self.assertRaisesRegex(publisher.RetryError, "disabled manually"):
                publisher.verify_cutover(Path("/synthetic"), "gh")
            git.return_value.stdout += "ssh://another-host/public-repo\n"
            with self.assertRaisesRegex(publisher.GateError, "origin fetch and push"):
                publisher.verify_cutover(Path("/synthetic"), "gh")


class LiveCheckTest(unittest.TestCase):
    def test_all_canonical_urls_must_return_200_and_be_in_sitemap(self):
        urls = publisher.post_urls("sample")
        sitemap_url = publisher.build_site.SITE + "/sitemap.xml"
        calls = []
        status = {}
        sitemap_urls = sorted(urls)

        @contextlib.contextmanager
        def open_url(request_url, timeout):
            url = request_url.split("?", 1)[0]
            calls.append(url)
            xml = "<urlset>" + "".join("<url><loc>" + loc + "</loc></url>" for loc in sitemap_urls) + "</urlset>"
            yield SimpleNamespace(status=status.get(url, 200), geturl=lambda: request_url,
                                  read=lambda limit: xml.encode())

        with patch.object(publisher.urllib.request, "urlopen", side_effect=open_url):
            self.assertTrue(publisher.live_check("sample"))
            self.assertEqual(set(calls), urls | {sitemap_url})
            self.assertEqual(len(calls), 13)
            status[sitemap_urls[0]] = 404
            self.assertFalse(publisher.live_check("sample"))
            sitemap_urls.pop()
            self.assertFalse(publisher.live_check("sample"))


if __name__ == "__main__":
    unittest.main()
