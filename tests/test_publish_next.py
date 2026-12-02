import contextlib
import datetime as dt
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

WHEN = dt.datetime(2026, 12, 2, 17, 59, tzinfo=publisher.KST)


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
        publisher.git(ROOT, "clone", "--quiet", "--shared", "--no-checkout", "--", str(ROOT), str(self.repo))
        self.head = publisher.git(self.repo, "rev-parse", "HEAD").stdout.strip()
        publisher.git(self.repo, "update-ref", publisher.MAIN, self.head)
        self.args = SimpleNamespace(repo=self.repo, queue=self.queue, dry_run=True)
        self.log = io.StringIO()
        redirect = contextlib.redirect_stdout(self.log)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def tick(self, verify=lambda slug: False):
        return publisher.publish_tick(self.args, self.state, now=lambda: WHEN, verify=verify)

    def test_dry_run_skips_old_unreviewed_post_and_leaves_persistent_files_untouched(self):
        write(self.queue, "a-unreviewed")
        reviewed(self.queue, "b-reviewed")
        before = {file: file.read_bytes() for file in self.queue.rglob("*") if file.is_file()}
        real_gates = publisher.run_gates
        with patch.object(publisher, "fetch_main") as fetch, patch.object(
            publisher, "run_gates", side_effect=lambda work, full: real_gates(work, full=False)
        ):
            self.tick()
            self.tick()
        fetch.assert_not_called()
        self.assertEqual(self.log.getvalue().count("DRY_RUN OK b-reviewed"), 2)
        self.assertIn("REJECTED a-unreviewed", self.log.getvalue())
        self.assertEqual(list(self.state.iterdir()), [self.repo])
        self.assertEqual(publisher.git(self.repo, "rev-parse", "HEAD").stdout.strip(), self.head)
        self.assertEqual(before, {file: file.read_bytes() for file in self.queue.rglob("*") if file.is_file()})

    def test_missing_review_evidence_and_translation_are_hard_gates(self):
        first = reviewed(self.queue, "a-translation")
        path = first / publisher.LANG_FILES["tr"]
        path.write_text(path.read_text().replace("copy_review: iris", "copy_review: legacy-2026-11-14"))
        second = reviewed(self.queue, "b-tampered")
        with (second / "en.md").open("a") as handle:
            handle.write("changed after review\n")
        with patch.object(publisher, "run_gates") as gates:
            with self.assertRaisesRegex(publisher.GateError, "no candidate passes"):
                self.tick()
        gates.assert_not_called()
        self.assertIn("REJECTED a-translation", self.log.getvalue())
        self.assertIn("en_sha256", self.log.getvalue())

    def test_failed_build_cannot_commit_or_push(self):
        reviewed(self.queue, "checked-post")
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
        blocked = publisher.blocked_ticks(["2026-12-02T15:06:00+09:00"], day)
        self.assertEqual(blocked, {15 * 60 + 5, 15 * 60 + 10, 15 * 60 + 15})
        minute = publisher.slot_for(day, {16}, blocked)
        self.assertEqual(publisher.slot_for(day, {16}, blocked), minute)
        self.assertLessEqual(minute, publisher.LAST_SLOT)
        slot = dt.datetime.combine(day, dt.time(*divmod(minute, 60)), publisher.KST)
        self.assertFalse(publisher.auto_publish.in_push_blocked(slot))
        self.assertNotIn(publisher.next_tick(minute), blocked)
        self.assertNotEqual(publisher.next_tick(minute) // 60, 16)
        for hour, minute in [(13, 20), (15, 10), (16, 15), (18, 0)]:
            when = WHEN.replace(hour=hour, minute=minute)
            self.assertFalse(publisher.can_publish(when, 12 * 60, {16}, blocked))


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
