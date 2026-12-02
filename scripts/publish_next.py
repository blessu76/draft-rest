#!/usr/bin/env python3
"""Publish one reviewed draft journal article per KST day from an external queue.

Queue layout: <queue>/posts/<slug>/{ko.md,en.md,translations/*.md,iris-review.json}.
Dry-run uses the existing origin/main snapshot and a scratch checkout. Use
--verify-cutover to also read the legacy workflow state without modifying it.
Live mode requires writer.json, a disabled legacy workflow and no unfinished runs.
"""
import argparse
import concurrent.futures
import datetime as dt
import fcntl
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

# Direct execution should leave neither checkout nor persistent state dirty.
sys.dont_write_bytecode = True
import auto_publish  # noqa: E402
import build_site  # noqa: E402
import check_queue  # noqa: E402
import pick_publish_time  # noqa: E402
import publish_post  # noqa: E402
import stage_site  # noqa: E402
import stamp_published  # noqa: E402

KST = auto_publish.KST
MAIN = "refs/remotes/origin/main"
STOCK_TARGET = 7
LAST_SLOT = 17 * 60 + 54
TICK = 5
SHA = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
LANG_FILES = {
    code: Path(code + ".md") if code in ("en", "ko") else Path("translations", code + ".md")
    for code in build_site.BLOG_CODES
}
EVIDENCE = Path("iris-review.json")
REPOSITORY = "blessu76/draft-rest"
LEGACY_WORKFLOW = 423154484
LEGACY_PATH = ".github/workflows/publish-scheduled.yml"
WRITER = {"writer": "rest.ipe.draft-publish", "public_source_markdown": True}
ACTIVE_RUNS = ("queued", "in_progress", "requested", "waiting", "pending")
PUBLIC_FIELDS = frozenset((*build_site.REQUIRED, "updated", "keywords", "about", "section",
                           "copy_review", "copy_review_date"))


class GateError(Exception):
    pass


class RetryError(Exception):
    pass


def git(repo, *args, allowed=(0,)):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"), timeout=90,
    )
    if result.returncode not in allowed:
        # Git transport errors can include credentials embedded in remote URLs.
        raise GateError("git %s failed (exit %d)" % (args[0], result.returncode))
    return result


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(value, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def next_tick(minute):
    return ((minute + TICK - 1) // TICK) * TICK


def blocked_ticks(reservations, day):
    if not isinstance(reservations, list) or any(not isinstance(item, str) for item in reservations):
        raise GateError("reservations.json must be a list of ISO timestamps with offsets")
    blocked = set()
    for reservation in reservations:
        when = auto_publish.parse_aware(reservation, "reservation")
        if when.date() == day:
            minute = auto_publish.minute_of_day(when) + bool(when.second or when.microsecond)
            tick = next_tick(minute)
            blocked.update((tick - TICK, tick, tick + TICK))
    return blocked


def peer_clock(clock):
    if not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
        raise GateError("invalid peer slot HH:MM")
    hour, minute = map(int, clock.split(":"))
    return 60 * hour + minute


def pawstcard_ticks(state, when):
    # Pawstcard's timestamp is a floor. An overdue post can claim any later tick
    # until it publishes, so a floor cannot be treated as an exact reservation.
    hold_all = set(range(12 * 60, LAST_SLOT + 1, TICK))
    status = load_json(state / "pawstcard-day.json", {})
    if not isinstance(status, dict):
        raise GateError("invalid Pawstcard day record")
    day = when.date()
    if status.get("day") != day.isoformat():
        return hold_all
    if set(status) == {"day", "published"} and isinstance(status["published"], str):
        published = auto_publish.parse_aware(status["published"], "Pawstcard publication")
        if published.date() != day or published > when + dt.timedelta(seconds=59):
            raise GateError("Pawstcard publication must be an actual time for today")
        return blocked_ticks([status["published"]], day)
    if set(status) == {"day", "floor"}:
        first_tick = peer_clock(status["floor"]) // TICK * TICK
        return {tick for tick in hold_all if tick >= first_tick - TICK}
    if set(status) == {"day", "no_publish"} and status["no_publish"] is True:
        return set()
    raise GateError("Pawstcard day needs published, floor, or confirmed no_publish")


def peer_reservations(state, peer_slot, when):
    day = when.date()
    reservations = load_json(state / "reservations.json", None)
    if reservations is None:
        raise RetryError("waiting for reservations.json")
    reserved = blocked_ticks(reservations, day)
    peer = load_json(peer_slot, None)
    if peer is None:
        raise RetryError("waiting for the ipe.rest daily slot")
    if not isinstance(peer, dict) or not isinstance(peer.get("day"), str):
        raise GateError("invalid ipe.rest daily slot record")
    if dt.date.fromisoformat(peer["day"]) != day:
        raise RetryError("waiting for today's ipe.rest daily slot")
    clock = peer.get("slot")
    peer_clock(clock)
    return reserved | blocked_ticks([f"{day}T{clock}:00+09:00"], day) | pawstcard_ticks(state, when)


def available(minute, previous_hours, reserved):
    return (12 * 60 <= minute <= LAST_SLOT and minute not in reserved
            and minute // 60 not in previous_hours
            and not any(start <= minute < end for start, end in auto_publish.PUSH_BLOCKED))


def slot_for(day, previous_hours, reserved, not_before=None):
    pool = [minute for minute in pick_publish_time.candidates(previous_hours, not_before)
            if available(minute, previous_hours, reserved)
            and available(next_tick(minute), previous_hours, reserved)]
    if not pool:
        return None
    return random.Random("draft:" + day.isoformat()).choice(pool)


def daily_slot(state, when, previous_hours, reserved, dry_run):
    day = when.date()
    path = state / "slot.json"
    saved = load_json(path, {})
    if not isinstance(saved, dict):
        raise GateError("invalid slot record")
    if saved.get("day") == day.isoformat():
        minute = saved.get("minute")
        if type(minute) is not int or not 12 * 60 <= minute <= LAST_SLOT:
            raise GateError("invalid saved slot minute")
        if available(minute, previous_hours, reserved) and available(next_tick(minute), previous_hours, reserved):
            return minute
    minute = slot_for(day, previous_hours, reserved, auto_publish.minute_of_day(when))
    if not dry_run:
        if minute is not None:
            write_json(path, {"day": day.isoformat(), "minute": minute})
        elif saved.get("day") == day.isoformat():
            path.unlink(missing_ok=True)
    return minute


def can_publish(when, slot, previous_hours, reserved):
    minute = auto_publish.minute_of_day(when)
    return (slot is not None and slot <= minute <= LAST_SLOT
            and available(minute // TICK * TICK, previous_hours, reserved))


def writer_approved(state):
    approval = state / "writer.json"
    if approval.is_symlink() or load_json(approval, {}) != WRITER:
        raise RetryError("waiting for local single-writer and public source approval (writer.json)")


def github_json(gh, endpoint):
    try:
        run = subprocess.run([gh, "api", "--hostname", "github.com", endpoint],
                             capture_output=True, text=True, timeout=12,
                             env=dict(os.environ, GH_PROMPT_DISABLED="1"))
        if run.returncode == 0:
            data = json.loads(run.stdout)
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    raise RetryError("GitHub Actions state could not be verified")


def verify_cutover(repo, gh):
    urls = {f"https://github.com/{REPOSITORY}{suffix}" for suffix in ("", ".git")}
    urls.update(f"{prefix}{REPOSITORY}{suffix}"
                for prefix in ("git@github.com:", "ssh://git@github.com/") for suffix in ("", ".git"))
    for options in ((), ("--push",)):
        configured = git(repo, "remote", "get-url", "--all", *options, "origin").stdout.splitlines()
        if len(configured) != 1 or configured[0] not in urls:
            raise GateError("origin fetch and push must target the draft production repository")
    endpoint = f"repos/{REPOSITORY}/actions/workflows/{LEGACY_WORKFLOW}"
    workflow = github_json(gh, endpoint)
    if (workflow.get("id") != LEGACY_WORKFLOW or workflow.get("path") != LEGACY_PATH
            or workflow.get("state") != "disabled_manually"):
        raise RetryError("legacy scheduled/manual workflow must be disabled manually")
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ACTIVE_RUNS)) as pool:
        runs = list(pool.map(lambda status: github_json(gh, f"{endpoint}/runs?status={status}&per_page=1"), ACTIVE_RUNS))
    if any(type(run.get("total_count")) is not int or run["total_count"] != 0
           or run.get("workflow_runs") != [] for run in runs):
        raise RetryError("legacy workflow still has unfinished runs or its run state is unavailable")


def fetch_main(repo):
    try:
        git(repo, "fetch", "--quiet", "--no-tags", "origin", "+refs/heads/main:" + MAIN)
    except (GateError, subprocess.TimeoutExpired, OSError) as ex:
        raise RetryError("origin/main fetch failed") from ex


def make_checkout(repo, checkout, sha):
    git(repo, "clone", "--quiet", "--shared", "--no-checkout", "--", str(repo), str(checkout))
    git(checkout, "checkout", "--quiet", "--detach", sha)


def queue_problem(queue, slug, day):
    folder = queue / "posts" / slug
    if folder.is_symlink() or (folder / "translations").is_symlink():
        return "symlinked manuscript directory"
    for lang, rel in LANG_FILES.items():
        file = folder / rel
        if not file.is_file() or file.is_symlink():
            return "%s manuscript is missing or symlinked" % lang
        meta = build_site.parse_post_file(file)
        if not meta["draft"] or meta.get("published"):
            return "%s must be an unpublished draft" % lang
        date = meta.get("copy_review_date", "")
        if (meta.get("copy_review") != "iris" or not auto_publish.DATE_RE.fullmatch(date)
                or dt.date.fromisoformat(date) > day):
            return "%s needs a valid Iris review date and mark" % lang
    if (folder / EVIDENCE).is_symlink():
        return "symlinked Iris evidence"
    problems = auto_publish.sidecar_evidence(queue, slug)
    if problems:
        return problems[0]
    proof = load_json(folder / EVIDENCE, {})
    date = proof.get("date") if isinstance(proof, dict) else None
    if (not isinstance(date, str) or not auto_publish.DATE_RE.fullmatch(date)
            or dt.date.fromisoformat(date) > day):
        return "Iris evidence needs a valid review date"
    problems = check_queue.check_post(folder)
    return problems[0] if problems else None


def queue_order(state):
    order = load_json(state / "queue-order.json", None)
    if order is None:
        raise RetryError("waiting for explicit queue-order.json")
    if (not isinstance(order, list) or any(not isinstance(slug, str) or not SLUG.fullmatch(slug)
                                           for slug in order) or len(set(order)) != len(order)):
        raise GateError("queue-order.json must be an ordered array of unique post slugs")
    return order


def eligible_items(queue, work, day, order, published):
    base = queue / "posts"
    if not base.is_dir() or base.is_symlink():
        raise GateError("external queue needs a regular posts/ directory")
    results = {}
    for slug in order:
        if slug in published:
            continue
        try:
            destination = work / "posts" / slug
            problem = ("origin/main already contains an unpublished path" if destination.exists() or destination.is_symlink()
                       else queue_problem(queue, slug, day))
        except (OSError, ValueError) as ex:
            problem = str(ex)
        if problem:
            print("REJECTED %s: %s" % (slug, problem), flush=True)
        results[slug] = problem
    return results


def public_source(text):
    head, _, body = text[4:].partition("\n---")
    fields = {}
    for line in head.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        if key not in PUBLIC_FIELDS and key != "draft":
            continue
        if key in fields:
            raise GateError("duplicate public manuscript field: " + key)
        fields[key] = value
    return "---\n" + "\n".join(f"{key}:{value}" for key, value in fields.items()) + "\n---" + body


def copy_reviewed_post(queue, snapshot, work, slug, day):
    relative = Path("posts", slug)
    source, copied = queue / relative, snapshot / relative
    files = list(LANG_FILES.values())
    for rel in files + [EVIDENCE]:
        target = copied / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / rel, target, follow_symlinks=False)
    problem = queue_problem(snapshot, slug, day)
    if problem:
        raise GateError("G1/G2 snapshot: " + problem)
    for rel in files:
        target = work / relative / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        text = (copied / rel).read_text(encoding="utf-8")
        target.write_text(public_source(text), encoding="utf-8")
    # Look for the exact private proof digests as well as the sidecar path.
    proof = load_json(copied / EVIDENCE, {})
    hashes = [proof[lang + "_sha256"].lower() for lang in ("en", "ko")]
    for rel in files:
        text = (work / relative / rel).read_text(encoding="utf-8").lower()
        if EVIDENCE.name in text or any(digest in text for digest in hashes):
            raise GateError("private review evidence found in prospective public Markdown")
    return {(relative / rel).as_posix() for rel in files}


def run_gates(work, full):
    commands = auto_publish.gate_cmds(work, full=full)
    if full and (work / "scripts/check.sh").is_file():
        commands.append(("check.sh", ["bash", "scripts/check.sh"]))
    for label, argv in commands:
        run = subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=180,
                             env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        if run.returncode:
            tail = "\n".join((run.stdout + run.stderr).strip().splitlines()[-8:])
            raise GateError("%s failed (exit %d)\n%s" % (label, run.returncode, tail))
        print(label + " OK", flush=True)


def post_urls(slug):
    return {build_site.post_url(code, slug) for code in build_site.BLOG_CODES}


def sitemap_locations(xml):
    return {item.text for item in ET.fromstring(xml).findall("{*}url/{*}loc")}


def verify_staging(work, slug):
    public = set(stage_site.public_files(work))
    pages = {Path(build_site.journal_rel(code), slug, "index.html") for code in build_site.BLOG_CODES}
    if (not pages <= public or any(path.parts[0] in {"posts", "queue"} or path.name == EVIDENCE.name for path in public)
            or not post_urls(slug) <= sitemap_locations((work / "sitemap.xml").read_bytes())):
        raise GateError("Pages staging or sitemap does not match the reviewed journal post")


def changes_to_stage(work, manuscripts):
    if git(work, "diff", "--name-only", "--diff-filter=D", "--no-renames").stdout:
        raise GateError("G7 generated changes delete tracked files")
    changed = {
        path for output in (git(work, "diff", "--name-only", "-z").stdout,
                            git(work, "ls-files", "--others", "--exclude-standard", "-z").stdout)
        for path in output.split("\0") if path
    }
    allowed = manuscripts | set(build_site.build(work))
    if not manuscripts <= changed <= allowed:
        raise GateError("G7 unexpected staged paths or missing manuscripts")
    return sorted(changed)


def live_check(slug):
    def get(url, read=False):
        request_url = "%s?v=%d" % (url, dt.datetime.now(KST).timestamp())
        with urllib.request.urlopen(request_url, timeout=8) as response:
            if response.status != 200 or response.geturl().split("?", 1)[0] != url:
                raise OSError("live URL did not return a direct HTTP 200")
            return response.read(4 * 1024 * 1024) if read else None

    urls = post_urls(slug)
    try:
        if not urls <= sitemap_locations(get(build_site.SITE + "/sitemap.xml", read=True)):
            return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(get, sorted(urls)))
    except (OSError, ValueError, ET.ParseError):
        return False
    return True


def reconcile(repo, base, receipts, verify):
    """A push may finish remotely even after the caller is interrupted or sees an error."""
    if not isinstance(receipts, dict) or any(
        not SLUG.fullmatch(slug) or not isinstance(sha, str) or not SHA.fullmatch(sha)
        for slug, sha in receipts.items()
    ):
        raise GateError("invalid pending publication records")
    pending = {}
    for slug, sha in receipts.items():
        # The remote fetch only has this object when it actually received the commit.
        known = git(repo, "cat-file", "-e", sha + "^{commit}", allowed=(0, 1, 128))
        if known.returncode != 0:
            continue
        ancestor = git(repo, "merge-base", "--is-ancestor", sha, base, allowed=(0, 1))
        if ancestor.returncode == 0:
            if verify(slug):
                print("LIVE %s %s: %d HTTP 200 + sitemap" % (slug, sha, len(LANG_FILES)), flush=True)
            else:
                pending[slug] = sha
    return pending


def publish_tick(args, state, now=auto_publish.now_kst, verify=live_check):
    if args.dry_run and args.verify_cutover:
        verify_cutover(args.repo, args.gh)
        print("CUTOVER OK legacy workflow disabled and drained", flush=True)
    if not args.dry_run:
        fetch_main(args.repo)
    sha = git(args.repo, "rev-parse", "--verify", MAIN + "^{commit}").stdout.strip()
    if not args.dry_run:
        receipts = state / "pending.json"
        pending = reconcile(args.repo, sha, load_json(receipts, {}), verify)
        write_json(receipts, pending)
    when = now()
    day = when.date()
    with tempfile.TemporaryDirectory(prefix="draft-publish-") as scratch:
        scratch = Path(scratch)
        work = scratch / "checkout"
        make_checkout(args.repo, work, sha)
        posts, errors = build_site.load_posts(work)
        if errors:
            raise GateError("origin/main has invalid journal posts: " + errors[0])
        today_done = any(build_site.when_key(post["date"])[0] == day for post in posts)
        published = {post["slug"] for post in posts}
        previous_hours = pick_publish_time.hours_on(work, day - dt.timedelta(days=1))
        order = queue_order(state)
        candidates = eligible_items(args.queue, work, day, order, published)
        stock = sum(problem is None for problem in candidates.values())
        if not args.dry_run:
            stock_flag(state, stock)
            if today_done:
                print("SKIP already published today", flush=True)
                return
        reserved = peer_reservations(state, args.peer_slot, when)
        slot = daily_slot(state, when, previous_hours, reserved, args.dry_run)
        print("MAIN %s | slot %s | eligible %d/%d" %
              (sha, "%02d:%02d KST" % divmod(slot, 60) if slot is not None else "unavailable",
               stock, STOCK_TARGET), flush=True)
        due = can_publish(when, slot, previous_hours, reserved)
        if slot is None and candidates and not args.dry_run and auto_publish.minute_of_day(when) <= LAST_SLOT:
            raise RetryError("no safe slot remains; check peer reservations and Pawstcard day clearance")
        if not candidates or (not args.dry_run and not due):
            print("SKIP waiting for a slot or explicitly queued post", flush=True)
            return
        slug, problem = next(iter(candidates.items()))
        if problem:
            raise GateError(f"first queued post {slug} fails the external queue and Iris gates: {problem}")
        if args.dry_run and (today_done or not due):
            print("DRY_RUN live mode would wait for the next eligible tick", flush=True)
        if not args.dry_run:
            writer_approved(state)
            verify_cutover(args.repo, args.gh)
        manuscripts = copy_reviewed_post(args.queue, scratch / "snapshot", work, slug, day)
        publish_post.publish(work, slug, when)
        run_gates(work, full=True)
        stamp_time = now()
        if not args.dry_run and stamp_time.date() != day:
            raise RetryError("day changed during publication checks")
        if not args.dry_run and stamp_time != when:
            stamp_published.stamp(work, slug, stamp_time)
            run_gates(work, full=False)
        verify_staging(work, slug)
        changed = changes_to_stage(work, manuscripts)
        if args.dry_run:
            print("DRY_RUN OK %s (%d manuscript files, %d permitted changes)" %
                  (slug, len(manuscripts), len(changed)), flush=True)
            return
        git(work, "add", "--", *changed)
        if (set(git(work, "diff", "--cached", "--name-only", "--no-renames", "-z").stdout.rstrip("\0").split("\0"))
                != set(changed) or auto_publish.deleted_files(work)):
            raise GateError("G7 index differs from the permitted publication changes")
        git(work, *auto_publish.BOT, "commit", "--quiet",
            "-m", "publish: %s (%s)" % (slug, day),
            "--trailer", "Auto-Publish: %s %s" % (slug, stamp_time.isoformat(timespec="minutes")))
        commit = git(work, "rev-parse", "HEAD").stdout.strip()
        committed = git(work, "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", commit)
        if set(committed.stdout.rstrip("\0").split("\0")) != set(changed):
            raise GateError("G7 commit paths differ from the permitted publication changes")
        push_url = git(args.repo, "remote", "get-url", "--push", "origin").stdout.strip()
        git(work, "remote", "set-url", "--push", "origin", push_url)
        fetch_main(args.repo)
        tip = git(args.repo, "rev-parse", "--verify", MAIN + "^{commit}").stdout.strip()
        if tip != sha:
            raise RetryError("origin/main changed during preparation; next tick will rebuild")
        verify_cutover(args.repo, args.gh)
        writer_approved(state)
        current_order = [item for item in queue_order(state) if item not in published]
        if current_order[:1] != [slug]:
            raise RetryError("first approved queue candidate changed during preparation")
        source = args.queue / "posts" / slug
        snapshot = scratch / "snapshot" / "posts" / slug
        try:
            unchanged = all((source / rel).read_bytes() == (snapshot / rel).read_bytes()
                            for rel in (*LANG_FILES.values(), EVIDENCE))
        except OSError:
            unchanged = False
        if not unchanged:
            raise RetryError("approved queue files changed during preparation")
        current_time = now()
        if current_time.date() != day:
            raise RetryError("day changed before push")
        reserved = peer_reservations(state, args.peer_slot, current_time)
        if (not can_publish(current_time, slot, previous_hours, reserved)
                or not available(next_tick(slot), previous_hours, reserved)
                or not dt.timedelta() <= current_time - stamp_time <= dt.timedelta(minutes=5)):
            raise RetryError("G8 push time outside the allowed slot or publication stamp too old")
        pending[slug] = commit
        write_json(receipts, pending)
        try:
            git(work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        except (GateError, subprocess.TimeoutExpired, OSError) as ex:
            raise RetryError("push not confirmed; next tick will reconcile origin/main") from ex
        print("PUSHED %s %s; waiting for Pages" % (slug, commit), flush=True)
        stock_flag(state, stock - 1)


def stock_flag(state, count):
    path = state / "low_queue"
    if count < STOCK_TARGET:
        print("low_queue %d/%d" % (count, STOCK_TARGET), flush=True)
        write_json(path, {"eligible": count, "target": STOCK_TARGET})
    else:
        path.unlink(missing_ok=True)


def paths_overlap(a, b):
    return a == b or a in b.parents or b in a.parents


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--publish", action="store_true")
    parser.add_argument("--verify-cutover", action="store_true", help="also check GitHub Actions during dry-run")
    parser.add_argument("--gh", default="gh", help="GitHub CLI executable")
    parser.add_argument("--queue", type=Path, default=Path.home() / ".ipe/queue/draft")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".ipe/draft-publish")
    parser.add_argument("--repo", type=Path, help="dedicated clone (default: <state-dir>/repo)")
    parser.add_argument("--peer-slot", type=Path, default=Path.home() / ".ipe/ipe-rest-publish/daily-slot.json")
    args = parser.parse_args(argv)
    state = args.state_dir.expanduser().resolve()
    args.queue = args.queue.expanduser().resolve()
    args.repo = (args.repo or state / "repo").expanduser().resolve()
    args.peer_slot = args.peer_slot.expanduser().resolve()
    if (paths_overlap(args.queue, args.repo) or paths_overlap(args.queue, state)
            or state == args.repo or args.repo in state.parents):
        parser.error("queue and state must be outside the checkout and separate from each other")
    if args.publish and (state not in args.repo.parents or not (args.repo / ".git").is_dir()):
        parser.error("--publish requires a standalone clone under --state-dir")
    try:
        if args.dry_run:
            publish_tick(args, state)
            return 0
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (state / "publish.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("SKIP another publisher holds the lock")
                return 0
            failed = state / "FAILED"
            if failed.exists() or failed.is_symlink():
                print("SKIP FAILED latch present; operator review required", file=sys.stderr)
                return 1
            try:
                publish_tick(args, state)
            except RetryError as ex:
                print("SOFT_ALERT %s" % ex, flush=True)
                warning = {"reason": str(ex)}
                pending = load_json(state / "pending.json", {})
                if pending:
                    warning["pending"] = pending
                write_json(state / "SOFT_ALERT", warning)
                return 0
            except (GateError, OSError, ValueError, SystemExit, subprocess.TimeoutExpired, build_site.BuildError) as ex:
                write_json(failed, {"reason": str(ex)})
                raise GateError(str(ex)) from ex
            pending = load_json(state / "pending.json", {})
            if pending:
                write_json(state / "SOFT_ALERT", {"awaiting_live": pending})
                print("SOFT_ALERT awaiting Pages verification: " + ", ".join(sorted(pending)), flush=True)
            else:
                (state / "SOFT_ALERT").unlink(missing_ok=True)
            return 0
    except (GateError, RetryError, OSError, ValueError, SystemExit, subprocess.TimeoutExpired, build_site.BuildError) as ex:
        print("FAILED %s" % ex, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
