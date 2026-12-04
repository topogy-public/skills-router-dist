#!/usr/bin/env python3
"""Install the org's skills library from the Topogy marketplace into the plugin's data dir.

Claude Code installs the library as a plugin from the org's marketplace. Codex accepts
only Git or local marketplaces, so under Codex the engine is the installer: it fetches
the org's catalog with the developer's marketplace token, downloads the archive the
catalog pins, checks its sha256 and unpacks it to <data>/libraries/<sha8>/.
<data>/library.json names the live one, and lib resolves the library from it.

    library_sync.py refresh <data_dir>   sync once, silently (SessionStart starts it detached)
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402

try:
    import fcntl
except ImportError:  # not POSIX (Windows): the lock, and so the sync, isn't available
    fcntl = None

DEFAULT_MARKETPLACE_URL = "https://marketplace.topogy.com"
AUTH = "auth.json"  # marketplace_auth.AUTH, read here without importing it (it needs fcntl)
POINTER = "library.json"
LIBRARIES = "libraries"
LOCK = "library-sync.lock"
# The last attempt, finished or failed: lets a waiting SessionStart stop early and keeps
# a failing marketplace from being asked on every session.
LAST_ATTEMPT = "library-sync.json"
# How long a synced library stands before SessionStart asks the catalog again.
REFRESH_S = 600
# How long a machine with no library waits for its first sync; fits SessionStart's 15 s.
FIRST_SYNC_WAIT_S = 10
HTTP_TIMEOUT_S = 5
# A detached sync that hangs dies after this, which releases the lock for the next one.
SYNC_DEADLINE_S = 120
POLL_S = 0.05
# Prefixes the outcome when the marketplace couldn't be reached at all, as opposed to
# answering with an error.
UNREACHABLE_PREFIX = "couldn't reach the marketplace: "
SIGN_IN_CHANGED = "the sign-in changed during the sync; left the library as it was"
AUTH_BUSY = "couldn't take auth.lock to confirm the sign-in; left the library as it was"


def _pointer(data_dir: str) -> dict | None:
    ptr = harness.read_json(os.path.join(data_dir, POINTER))
    return ptr if isinstance(ptr, dict) and os.path.isdir(str(ptr.get("dir") or "")) else None


def installed(data_dir: str) -> dict | None:
    """The live library: {"dir", "sha256", "version", "name", "slug", "synced_at"}, or None.
    Another org's library, left by an earlier sign-in, isn't this sign-in's."""
    ptr = _pointer(data_dir)
    if ptr is None or not _org_matches(ptr, harness.read_json(os.path.join(data_dir, AUTH))):
        return None
    return {k: ptr.get(k) for k in ("dir", "sha256", "version", "name", "slug", "synced_at")}


def _org_matches(ptr: dict, auth) -> bool:
    slug = ptr.get("slug")
    return isinstance(slug, str) and bool(slug) and isinstance(auth, dict) and auth.get("slug") == slug


def _identity(auth) -> tuple:
    """The sign-in a sync runs for. A token refresh keeps it; a new sign-in changes
    signed_in_at, and a sign-in to another org changes the slug."""
    auth = auth if isinstance(auth, dict) else {}
    return auth.get("slug"), auth.get("signed_in_at")


def _signed_in_at(auth):
    return auth.get("signed_in_at") if isinstance(auth, dict) else None


def _publish(data_dir: str, identity: tuple, write) -> str | None:
    """Run `write` (a library.json update) only while the sign-in the sync started under
    is current. Under auth.lock, which a sign-in saves under, so none can land between
    the check and the write. Returns why it didn't write, or None."""
    import marketplace_auth as ma

    with ma.locked(data_dir, ma.LOCK_WAIT_S) as got:
        if not got:
            return AUTH_BUSY
        if _identity(ma.read_auth(data_dir)) != identity:
            return SIGN_IN_CHANGED
        write()
    return None


def due(data_dir: str, now: float) -> bool:
    """Whether to ask the catalog again: nothing installed, or the last sync or attempt is
    older than REFRESH_S."""
    ptr = installed(data_dir)
    if ptr is None:
        return True
    last = harness.read_json(os.path.join(data_dir, LAST_ATTEMPT)) or {}
    tried = 0.0 if last.get("retry") else harness.number(last.get("at"))
    return now - max(harness.number(ptr.get("synced_at")), tried) >= REFRESH_S


def first_sync_blocked(data_dir: str) -> bool:
    """Whether a machine with no library should skip asking for one: there is no sign-in,
    or Topogy's last answer was a definite no. Asking would rotate the refresh token and
    call ASI on every session; the access check asks again on its own schedule, and a
    grant or a new sign-in clears the status."""
    import marketplace_auth as ma

    if ma.read_auth(data_dir) is None:
        return True
    status = ma.get_status(data_dir) or ""
    return status == ma.STATUS_NOT_ENTITLED or status.startswith(("refused:", "expired"))


def _get(req: urllib.request.Request) -> bytes:
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        return resp.read()


def _request(url: str, token: dict | None) -> urllib.request.Request:
    req = urllib.request.Request(url, headers={"User-Agent": "topogy-router"})
    if token:
        # Unredirected: the pod answers a zip with a 302 to a signed GCS URL, which must
        # not receive the marketplace token.
        req.add_unredirected_header("Authorization", token["Authorization"])
    return req


def _origin(url: str) -> tuple[str, str]:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.netloc.lower()


def _archive_entry(catalog) -> dict | None:
    plugins = catalog.get("plugins") if isinstance(catalog, dict) else None
    for entry in plugins if isinstance(plugins, list) else []:
        src = entry.get("source") if isinstance(entry, dict) else None
        if (isinstance(src, dict) and src.get("source") == "archive" and isinstance(src.get("url"), str)
                and isinstance(src.get("sha256"), str) and len(src["sha256"]) == 64):
            return entry
    return None


def _no_token(ma, got) -> str:
    """Why there is no marketplace token, as an outcome first_sync reads: a sign-in at work
    retries next session, and Topogy out of reach is a network problem."""
    if got.kind == ma.BUSY:
        return AUTH_BUSY
    if got.kind == ma.SUPERSEDED:
        return SIGN_IN_CHANGED
    if got.kind == ma.UNREACHABLE:
        return f"{UNREACHABLE_PREFIX}couldn't get a marketplace token from Topogy ({got.detail or 'no answer'})"
    return f"no marketplace token ({got.kind})"


def sync(data_dir: str, *, get=_get) -> str:
    """Fetch the org's catalog and install the library it pins, if it isn't already live.
    Returns what happened. Never raises for network or archive trouble; whatever was
    installed stays."""
    import marketplace_auth as ma  # here, not at the top: it needs fcntl

    before = ma.read_auth(data_dir)
    token, got = ma.headers_outcome(data_dir)
    if not token:
        return _no_token(ma, got)
    auth = ma.read_auth(data_dir) or {}
    # The token and the org it's for must come from one sign-in. Compared by sign-in time,
    # not token: another run refreshing the token keeps the sign-in, and the grant that
    # issues a token may add the org to it.
    if _signed_in_at(before) != _signed_in_at(auth):
        return SIGN_IN_CHANGED
    identity = _identity(auth)
    slug = auth.get("slug")
    if not isinstance(slug, str) or not slug:
        return "the sign-in names no org marketplace"
    base = auth.get("marketplace_url")
    base = (base if isinstance(base, str) and base else DEFAULT_MARKETPLACE_URL).rstrip("/")
    catalog_url = f"{base}/{urllib.parse.quote(slug)}/marketplace.json"
    try:
        entry = _archive_entry(json.loads(get(_request(catalog_url, token))))
        if entry is None:
            return "the catalog lists no library archive"
        src = entry["source"]
        sha = src["sha256"].lower()
        ptr = _pointer(data_dir)
        if ptr and ptr.get("sha256") == sha:
            ptr.update(synced_at=time.time(), slug=slug)
            return (_publish(data_dir, identity, lambda: harness.write_json(os.path.join(data_dir, POINTER), ptr))
                    or f"library up to date ({ptr.get('version')})")
        previous = (ptr or {}).get("previous")
        if isinstance(previous, dict) and previous.get("sha256") == sha and os.path.isdir(str(previous.get("dir"))):
            return (_publish(data_dir, identity, lambda: _point(data_dir, dict(previous, slug=slug), ptr))
                    or f"switched back to library {previous.get('name')} {previous.get('version')}")
        zip_url = urllib.parse.urljoin(catalog_url, src["url"])
        # The token goes only to the marketplace itself, whatever the catalog names.
        blob = get(_request(zip_url, token if _origin(zip_url) == _origin(catalog_url) else None))
    except urllib.error.HTTPError as exc:  # the marketplace answered, with an error
        return f"library sync failed: {exc!r}"
    except OSError as exc:  # DNS, refused connections, timeouts: URLError is an OSError
        return f"{UNREACHABLE_PREFIX}{exc!r}"
    except ValueError as exc:
        return f"library sync failed: {exc!r}"
    if hashlib.sha256(blob).hexdigest() != sha:
        return "the downloaded library failed its sha256 check; kept the installed one"
    try:
        current = _unpack(data_dir, blob, sha)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        return f"couldn't install the library: {exc}"
    current.update(name=entry.get("name"), sha256=sha, slug=slug)
    problem = _publish(data_dir, identity, lambda: _point(data_dir, current, _pointer(data_dir)))
    if problem:
        _drop_unpublished(data_dir, current["dir"])
        return problem
    return f"installed library {current.get('name')} {current.get('version')}"


def _drop_unpublished(data_dir: str, unpacked: str) -> None:
    """Delete a library unpacked for a sign-in that's gone, unless library.json uses it."""
    libraries = os.path.join(data_dir, LIBRARIES)
    ptr = _pointer(data_dir) or {}
    top = _top(libraries, unpacked)
    if top and top not in {_top(libraries, p.get("dir")) for p in (ptr, ptr.get("previous") or {})}:
        shutil.rmtree(os.path.join(libraries, top), ignore_errors=True)


def _unpack(data_dir: str, blob: bytes, sha: str) -> dict:
    """Unpack to libraries/<sha8>/ and return {"dir", "version"}. Raises when the archive
    is unsafe or isn't a skills library."""
    libraries = os.path.join(data_dir, LIBRARIES)
    os.makedirs(libraries, exist_ok=True)
    dest = os.path.join(libraries, sha[:8])
    tmp = f"{dest}.{os.getpid()}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            _extract(zf, tmp)
        root = _plugin_root(tmp)
        manifest = harness.read_json(os.path.join(root, ".claude-plugin", "plugin.json")) or {}
        if not isinstance(manifest, dict) or not manifest.get("skillsRouterLibrary"):
            raise ValueError("the archive is not a skills library")
        shutil.rmtree(dest, ignore_errors=True)
        os.rename(tmp, dest)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return {"dir": os.path.join(dest, os.path.relpath(root, tmp)) if root != tmp else dest,
            "version": manifest.get("version")}


def _extract(zf: zipfile.ZipFile, dest: str) -> None:
    """extractall, keeping each file's mode: library zips mark skill scripts 0755."""
    base = os.path.realpath(dest)
    infos = zf.infolist()
    for info in infos:
        name = info.filename
        target = os.path.realpath(os.path.join(dest, name))
        if (os.path.isabs(name) or ".." in name.replace("\\", "/").split("/")
                or (target != base and not target.startswith(base + os.sep))):
            raise ValueError(f"unsafe path in the library archive: {name}")
    os.makedirs(dest)
    for info in infos:
        path = zf.extract(info, dest)
        mode = (info.external_attr >> 16) & 0o777
        if mode and not info.is_dir() and not stat.S_ISLNK(info.external_attr >> 16):
            os.chmod(path, mode | stat.S_IRUSR | stat.S_IWUSR)


def _plugin_root(tree: str) -> str:
    """The directory holding .claude-plugin/plugin.json: the zip's root or one level down."""
    if os.path.isfile(os.path.join(tree, ".claude-plugin", "plugin.json")):
        return tree
    for name in sorted(os.listdir(tree)):
        if os.path.isfile(os.path.join(tree, name, ".claude-plugin", "plugin.json")):
            return os.path.join(tree, name)
    return tree


def _point(data_dir: str, current: dict, ptr: dict | None) -> None:
    """Make `current` live, keep the one it replaces as previous, and delete the rest."""
    previous = {k: v for k, v in ptr.items() if k != "previous"} if ptr else None
    current = {k: current.get(k) for k in ("dir", "sha256", "version", "name", "slug")}
    current["synced_at"] = time.time()
    if previous and previous.get("dir") != current["dir"]:
        current["previous"] = previous
    harness.write_json(os.path.join(data_dir, POINTER), current)
    libraries = os.path.join(data_dir, LIBRARIES)
    keep = {_top(libraries, p.get("dir")) for p in (current, current.get("previous") or {})}
    for name in os.listdir(libraries):
        if name not in keep:
            path = os.path.join(libraries, name)
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                harness.unlink(path)


def _top(libraries: str, path) -> str | None:
    """The libraries/ entry a library dir lives in."""
    if not isinstance(path, str):
        return None
    rel = os.path.relpath(path, libraries)
    return None if rel.startswith("..") else rel.split(os.sep)[0]


def locked_sync(data_dir: str, **kwargs) -> str | None:
    """sync() while holding the lock; None, at once, when another sync holds it. The
    kernel drops the lock when its holder dies, so a crashed sync never leaves it stuck."""
    if not available():
        return _record_attempt(data_dir, "library sync needs fcntl, which this platform lacks")
    os.makedirs(data_dir, exist_ok=True)
    fd = os.open(os.path.join(data_dir, LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        try:
            outcome = sync(data_dir, **kwargs)
        except Exception as exc:
            outcome = f"library sync failed: {exc!r}"
        # A busy auth.lock is a sign-in or refresh at work, not a marketplace failure: it
        # still ends a waiting SessionStart, but the next session syncs again.
        return _record_attempt(data_dir, outcome, retry=outcome == AUTH_BUSY)
    finally:
        os.close(fd)


def available() -> bool:
    """Whether this platform can sync (the lock needs fcntl)."""
    return fcntl is not None


def _record_attempt(data_dir: str, outcome: str, retry: bool = False) -> str:
    try:
        os.makedirs(data_dir, exist_ok=True)
        attempt = {"at": time.time(), "outcome": outcome}
        if retry:
            attempt["retry"] = True
        harness.write_json(os.path.join(data_dir, LAST_ATTEMPT), attempt)
    except OSError:
        pass
    return outcome


def last_attempt(data_dir: str) -> dict:
    """The last sync attempt's {"at", "outcome"}, or {} when there is none."""
    last = harness.read_json(os.path.join(data_dir, LAST_ATTEMPT))
    return last if isinstance(last, dict) else {}


def wait_for_library(data_dir: str, timeout: float, *, since: float | None = None) -> bool:
    """Wait up to `timeout` s for a library to be installed, by whichever process syncs it.
    With `since`, stop early once a sync that finished after it left no library."""
    deadline = time.monotonic() + timeout
    while True:
        if installed(data_dir) is not None:
            return True
        if since is not None and harness.number(last_attempt(data_dir).get("at")) >= since:
            return installed(data_dir) is not None
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_S)


# How a first sync went, for SessionStart's notice. NOT_INSTALLED: the marketplace answered,
# but no library came of it. BLOCKED: no sync was started, for want of a sign-in or because
# Topogy said no, so the sign-in notice is the explanation.
INSTALLED, DOWNLOADING, UNREACHABLE, NOT_INSTALLED, BLOCKED = (
    "installed", "downloading", "unreachable", "not_installed", "blocked")


def first_sync(data_dir: str, wait: float) -> tuple[str, str | None]:
    """On a machine with no library, start the first sync and wait up to `wait` s for it.
    Returns (status, the failed attempt's outcome)."""
    if first_sync_blocked(data_dir):
        return BLOCKED, None
    since = time.time()
    if not start_refresh(data_dir):
        return NOT_INSTALLED, None
    if wait > 0 and wait_for_library(data_dir, wait, since=since):
        return INSTALLED, None
    last = last_attempt(data_dir)
    if harness.number(last.get("at")) < since:
        return DOWNLOADING, None
    outcome = str(last.get("outcome") or "")
    if outcome in (AUTH_BUSY, SIGN_IN_CHANGED):  # a sign-in at work: the next session syncs again
        return DOWNLOADING, outcome
    return (UNREACHABLE if outcome.startswith(UNREACHABLE_PREFIX) else NOT_INSTALLED), outcome


def start_refresh(data_dir: str) -> bool:
    """Start a detached sync. It doesn't hold the hook's output streams, so the harness
    doesn't wait on it, and it outlives the hook."""
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "refresh", data_dir],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True,
        )
        return True
    except Exception:
        return False


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == "refresh":
        try:
            if hasattr(signal, "alarm"):  # POSIX only
                signal.alarm(SYNC_DEADLINE_S)
            locked_sync(argv[2])
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
