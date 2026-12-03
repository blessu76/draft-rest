"""Read the other journal publishers' schedules without running their publishing commands."""
import concurrent.futures
import datetime as dt
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

KST = dt.timezone(dt.timedelta(hours=9))
TICK = 5
MAIN = "refs/remotes/origin/main"
REMOTE_REPOS = {"idle": "idle-rest", "pawstcard": "pawstcard-landing"}
PUBLIC_POSTS = {"idle": "content/journal/en", "pawstcard": "journal/posts"}
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


class PeerUnavailable(Exception):
    """The peer could still publish at a conflicting time."""


def command(*args, payload=None):
    result = subprocess.run(
        args, input=payload, capture_output=True, text=True, timeout=12,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0"),
    )
    if result.returncode:
        raise ValueError("peer command failed")
    return result.stdout


def git(repo, *args):
    return command("git", "-C", str(repo), *args)


def fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def stable_read(path, read, *, buffering=-1):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("peer input must be a regular file")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb", buffering=buffering) as handle:
        opened = fingerprint(os.fstat(handle.fileno()))
        if fingerprint(before) != opened:
            raise ValueError("peer input changed before read")
        value = read(handle)
        if opened != fingerprint(os.fstat(handle.fileno())):
            raise ValueError("peer input changed during read")
    if opened != fingerprint(path.lstat()):
        raise ValueError("peer input changed during read")
    return value, opened


def front_matter(path, fields, *, private=False):
    def read(handle):
        if handle.readline(6) not in (b"---\n", b"---\r\n"):
            raise ValueError("missing peer metadata")
        meta = {}
        size = 0
        while size < 16384:
            line = handle.readline(16384 - size)
            size += len(line)
            if line in (b"---\n", b"---\r\n", b"---"):
                return meta
            if not line:
                break
            key, sep, value = line.partition(b":")
            key = key.strip().lower()
            if sep and key in fields:
                if key in meta:
                    raise ValueError("duplicate peer metadata")
                value = value.decode("utf-8").strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                meta[key] = value
        raise ValueError("unclosed peer metadata")

    # Unbuffered reads stop at the closing delimiter of a private manuscript.
    return stable_read(path, read, buffering=0 if private else -1)[0]


def active_lock(base):
    lock = base / "lock"
    try:
        if not stat.S_ISDIR(lock.lstat().st_mode):
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        pid = int(stable_read(lock / "pid", lambda handle: handle.read(32))[0])
        if pid > 0:
            os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, OverflowError):
        pass
    return True


def clean_head(repo, site):
    if git(repo, "status", "--porcelain", "--untracked-files=all", "--", "scripts", PUBLIC_POSTS[site]):
        raise ValueError("peer worktree is changing")
    refs = git(repo, "rev-parse", "--verify", "HEAD").strip(), git(repo, "rev-parse", "--verify", MAIN).strip()
    if refs[0] != refs[1] or not re.fullmatch(r"[0-9a-f]{40}", refs[0]):
        raise ValueError("peer worktree has not caught up")
    return refs[0]


def current_remote(repo, site):
    expected = {
        f"{prefix}blessu76/{REMOTE_REPOS[site]}{suffix}"
        for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
        for suffix in ("", ".git")
    }
    urls = git(repo, "remote", "get-url", "--all", "origin").splitlines()
    if len(urls) != 1 or urls[0] not in expected:
        raise ValueError("unexpected peer origin")
    line = git(repo, "ls-remote", "--refs", "--exit-code", "origin", "refs/heads/main").splitlines()
    if len(line) != 1 or not re.fullmatch(r"[0-9a-f]{40}\trefs/heads/main", line[0]):
        raise ValueError("unconfirmed peer origin/main")
    return line[0].split("\t")[0]


def run_rules(repo, source, payload):
    # Load the installed peer's rules in a separate interpreter. Only send clocks and
    # dates. Its status and dry-run CLIs load private bodies and review evidence.
    answer = json.loads(command(
        sys.executable, "-IB", "-c",
        "import sys; sys.path.insert(0, sys.argv[1])\n" + source,
        str(repo / "scripts"), payload=json.dumps(payload),
    ))
    if not isinstance(answer, list) or any(type(m) is not int or not 0 <= m < 1440 for m in answer):
        raise ValueError("invalid response from peer rules")
    return ticks_for_minutes(answer)


def minute(clock):
    if not isinstance(clock, str) or not CLOCK.fullmatch(clock):
        raise ValueError("invalid peer clock")
    hour, mins = map(int, clock.split(":"))
    return hour * 60 + mins


def ticks_for_minutes(minutes):
    # Draft's launchd tick can land at any minute in its five-minute bucket.
    return {adjacent // TICK * TICK
            for m in minutes for adjacent in range(max(0, m - TICK), min(1439, m + TICK) + 1)}


def unique_object(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate peer record field")
    return row


def w01_slot(path, day):
    try:
        raw, identity = stable_read(path, lambda handle: handle.read(1025))
        if len(raw) > 1024:
            raise ValueError("invalid daily slot size")
        row = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(row, dict) or set(row) != {"day", "slot"} or row["day"] != day.isoformat():
            raise ValueError("missing slot for today")
        slot = minute(row["slot"])
        if not 12 * 60 <= slot < 18 * 60:
            raise ValueError("slot outside daily window")
        return ticks_for_minutes(range(slot, slot + TICK)), identity
    except (OSError, ValueError, TypeError, KeyError):
        raise PeerUnavailable("waiting for today's confirmed ipe.rest daily slot") from None


def drafted(meta):
    return meta.get(b"draft", "").lower() in ("true", "yes", "1")


IDLE_RULES = """
import datetime as dt
import json
from publish_next import decide, day_target

day, previous = json.load(sys.stdin)
day = dt.date.fromisoformat(day)
previous = [dt.time.fromisoformat(hm) for hm in previous]
target = day_target(day, previous)
midnight = dt.datetime.combine(day, dt.time(), dt.timezone(dt.timedelta(hours=9)))
print(json.dumps(sorted({target.hour * 60 + target.minute} | {
    m for m in range(12 * 60, 18 * 60)
    if decide(midnight + dt.timedelta(minutes=m), [], previous)[0]
})))
"""


def idle_ticks(repo, paths, when):
    today, yesterday = [], []
    for path in paths:
        if path.suffix != ".md" or path.name.lower() == "readme.md":
            continue
        meta = front_matter(path, {b"date", b"time", b"draft"})
        if drafted(meta):
            continue
        day = dt.date.fromisoformat(meta[b"date"])
        if day == when.date():
            today.append(minute(meta[b"time"]))
        elif day == when.date() - dt.timedelta(days=1):
            minute(meta[b"time"])
            yesterday.append(meta[b"time"])
        elif day > when.date():
            raise ValueError("future idle publication")
    if len(today) > 1 or len(yesterday) > 1:
        raise ValueError("ambiguous idle publication")
    if today:
        if today[0] > when.hour * 60 + when.minute:
            raise ValueError("future idle publication")
        return ticks_for_minutes(today)
    return run_rules(repo, IDLE_RULES, [when.date().isoformat(), yesterday])


PAWSTCARD_RULES = """
import datetime as dt
import json
from slot_rules import check, bj

now, published, translations, floors, backfill = json.load(sys.stdin)
now = dt.datetime.fromisoformat(now)
published = sorted(bj.parse_kst_stamp(stamp) for stamp in published)
translations = [bj.kst(bj.parse_kst_stamp(stamp)) for stamp in translations]
floors = [bj.parse_stamp(stamp) for stamp in floors]
actual = [bj.kst(stamp) for stamp in published if bj.kst(stamp).date() == now.date()]
if len(actual) > 1 or any(stamp > now for stamp in published + translations):
    raise ValueError("unconfirmed Pawstcard publication")
# Translations protect their actual publication times. Only originals drive slot gates.
minutes = {stamp.hour * 60 + stamp.minute for stamp in actual + translations if stamp.date() == now.date()}
if backfill:
    # The installed publisher can push a queued translation of a live original
    # independently of the one-original-per-day slot gate.
    minutes.update(range(12 * 60, 18 * 60))
elif not actual and floors:
    floor = min(floors)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for m in range(12 * 60, 18 * 60):
        stamp = midnight + dt.timedelta(minutes=m)
        if stamp >= floor and check(stamp, published) is None:
            minutes.add(m)
print(json.dumps(sorted(minutes)))
"""


def pawstcard_queue(queue):
    # Observe identity/mtime before and after: a concurrent rename, replacement
    # or front-matter edit may change which tick is safe.
    before = queue.lstat()
    if not stat.S_ISDIR(before.st_mode):
        raise ValueError("unconfirmed Pawstcard queue directory")
    return fingerprint(before), {path: fingerprint(path.lstat()) for path in queue.iterdir() if path.suffix == ".md"}


def pawstcard_ticks(repo, paths, queue, entries, when):
    published, public_names = {}, {path.name for path in paths}
    translations = []
    for path in paths:
        if path.suffix != ".md" or path.name.lower() == "readme.md":
            continue
        meta = front_matter(path, {b"published_at", b"draft"})
        slug, dot, _ = path.stem.rpartition(".")
        if dot:
            translations.append((slug, meta[b"published_at"]))
        elif not drafted(meta):
            published[path.stem] = meta[b"published_at"]
    if any(slug not in published for slug, _ in translations):
        raise ValueError("unconfirmed Pawstcard translation source")
    floors = []
    backfill = False
    for path in sorted(entries):
        if path.name in public_names or path.name.lower() == "readme.md":
            continue
        slug, translation, _ = path.stem.partition(".")
        if translation:
            backfill |= slug in published
            continue
        meta = front_matter(path, {b"publish_at", b"published_at", b"draft", b"slug"}, private=True)
        if meta.get(b"slug") != slug or meta.get(b"published_at"):
            raise ValueError("unconfirmed Pawstcard queue entry")
        if not drafted(meta):
            floors.append(meta[b"publish_at"])
    return run_rules(repo, PAWSTCARD_RULES, [when.isoformat(), list(published.values()),
                                             [stamp for _, stamp in translations], floors, backfill])


def installed_ticks(root, queue, site, when):
    base = root / (site + "-publish")
    repo = base / "repo"
    try:
        if not (repo / ".git").is_dir() or active_lock(base):
            raise ValueError("peer clone is unavailable or publishing")
        sha = clean_head(repo, site)
        tree = git(repo, "ls-tree", "-rz", "--name-only", sha, "--", PUBLIC_POSTS[site]).split("\0")
        folder = Path(PUBLIC_POSTS[site])
        paths = [repo / name for name in tree if name and Path(name).parent == folder]
        if site == "idle":
            blocked = idle_ticks(repo, paths, when)
        else:
            queue_before, entries = pawstcard_queue(queue)
            blocked = pawstcard_ticks(repo, paths, queue, entries, when)
        if (current_remote(repo, site) != sha or clean_head(repo, site) != sha
                or (site == "pawstcard" and pawstcard_queue(queue) != (queue_before, entries))
                or active_lock(base)):
            raise ValueError("peer evidence changed or is stale")
        return blocked
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
        raise PeerUnavailable(f"waiting for confirmed {site} schedule or publication evidence") from None


def reservations(root, peer_slot, queue, when):
    w01, identity = w01_slot(peer_slot, when.date())
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        reports = [pool.submit(installed_ticks, root, queue, site, when) for site in REMOTE_REPOS]
        blocked = w01.union(*(report.result() for report in reports))
    if any(active_lock(root / (site + "-publish")) for site in REMOTE_REPOS):
        raise PeerUnavailable("a peer publisher started during schedule verification")
    if w01_slot(peer_slot, when.date())[1] != identity:
        raise PeerUnavailable("ipe.rest daily slot changed during peer verification")
    return blocked
