#!/usr/bin/env python3
"""Whether ASI has switched the router off for this developer.

ASI's answer is cached for the whole machine in access.json, because it is about
the developer, not a session, and the MCP server never learns the session id.
SessionStart reads the cache and, once it has expired, starts this file detached
to ask again, so a change takes effect from the next session. The check-access
skill runs this file with "now" to ask straight away. Only a machine
that has never had an answer waits on Topogy, briefly, at its first SessionStart.

The answer follows the developer's Topogy sign-in. It asks the marketplace headers
helper for a token: ASI grants one only to a signed-in developer the router is on
for, so a token means on. A definite answer (not signed in, sign-in expired or
refused, not enabled, not set up) switches it off; only Topogy or Auth0 being
unreachable, or another run holding the sign-in, keeps the last answer. The sign-in
lives in the plugin's data dir; without one there is nothing to ask, and the cached
answer stands.

The router is on only when Topogy said so, and a machine Topogy has never answered
stays off. Opting out of telemetry (TOPOGY_ROUTER_TELEMETRY=0) does not stop this
check.
"""
import contextlib
import json
import math
import os
import subprocess
import sys
import time

import harness

AWAIT_POLL_S = 0.1
LOCK_STALE_S = 60
# After a failed check, keep the last answer and ask again this soon rather than waiting out a full TTL.
RETRY_S = 300
# Floor on the TTL of an "on" answer, so a token about to be replaced doesn't hammer Topogy.
MIN_TTL_S = 60
# How long a not-entitled answer from the sign-in stands. An "on" answer is rechecked when the
# helper stops using its token instead, so switching someone off lands within its lifetime.
ACCESS_TTL_S = 3600

CACHE = "access.json"
LOCK = "access.lock"
# Recorded with each answer. An answer without it, such as one from the email check older
# engines made, counts as no answer.
SOURCE = "sign_in"
# The outcome recorded when the headers helper raised: the answer is unknown.
ERROR = "error"

BUSY_CHECK = "Couldn't check: another access check is still running. Try again in a moment."
KEPT = "Kept the last answer Topogy gave (off if it has never answered)."
NEW_ANSWER = ("This session keeps the answer it started with; start a new session or `/clear` "
              "to use the new one.")
NO_DATA_DIR = ("Couldn't check: Claude Code didn't give the plugin a data directory, so there's "
               "no Topogy sign-in to check.")
TO_SIGN_IN = "Type `/skills-router:login` to sign in (it opens your browser), then start a new session."
TO_SIGN_IN_AGAIN = ("Type `/skills-router:login` to sign in again (it opens your browser), "
                    "then start a new session.")


def enabled(state_dir):
    """The cached answer. On only when Topogy said so."""
    return _answer(_read_cache(state_dir)) is True


def answer(state_dir):
    """Topogy's on/off answer, or None when Topogy has never answered this machine: no
    cache, or only the placeholder off a failed check wrote."""
    cache = _read_cache(state_dir)
    return None if cache.get("unanswered") is True else _answer(cache)


def sign_in_data_dir():
    """The plugin's data dir, where the sign-in lives, or None."""
    try:
        # Imported here: a bug in the sign-in code must never stop a hook.
        import signin
        return signin.plugin_data_dir()
    except Exception:
        return None


def check(state_dir, data_dir=None, deadline=None):
    """Whether the router is on, for SessionStart and the MCP server's tool list. With no
    answer cached yet, ask now (briefly); otherwise answer from the cache and refresh it in
    the background. A machine whose checks have all failed asks again the same way, so
    the next session tries as the off notice promises. A `deadline` (time.monotonic())
    caps the wait for a first answer: the question then goes to a detached check, which
    lands for a later session if it misses."""
    if not data_dir:
        return enabled(state_dir)
    if answer(state_dir) is None:
        if deadline is not None:
            wait = min(_first_check_budget(), deadline - time.monotonic())
            if _spawn_refresh(state_dir, data_dir) and wait > 0:
                _await_answer(state_dir, wait)
        elif refresh(state_dir, data_dir) is None:
            _await_answer(state_dir)
        return enabled(state_dir)
    maybe_refresh(state_dir, data_dir)
    return enabled(state_dir)


def _first_check_budget():
    """How long a first check may take: the helper's lock wait plus its two requests, which
    still fits SessionStart's 15 s limit."""
    import marketplace_auth as ma
    return ma.LOCK_WAIT_S + 2 * ma.HTTP_TIMEOUT_S + 1


def _await_answer(state_dir, wait=None):
    """Wait for the first check another process is already making. SessionStart and the
    MCP server start together on a new machine, and whichever loses the lock would
    otherwise find no answer and switch the router off for that session."""
    deadline = time.time() + (_first_check_budget() if wait is None else wait)
    # A failed check rewrites the cache without an answer; that ends the wait too.
    before = _cache_stamp(state_dir)
    while (answer(state_dir) is None and _cache_stamp(state_dir) == before
           and time.time() < deadline):
        time.sleep(AWAIT_POLL_S)


def _cache_stamp(state_dir):
    try:
        st = os.stat(os.path.join(state_dir, CACHE))
        return st.st_ino, st.st_mtime_ns
    except OSError:
        return None


def maybe_refresh(state_dir, data_dir):
    """Start a detached check when the cached answer has expired."""
    try:
        cache = _read_cache(state_dir)
        if time.time() < harness.number(cache.get("checked_at")) + harness.number(cache.get("ttl")):
            return False
        return _spawn_refresh(state_dir, data_dir)
    except Exception:
        return False


def _spawn_refresh(state_dir, data_dir):
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "refresh", state_dir, data_dir],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True,
        )
        return True
    except Exception:
        return False


def check_now(state_dir, data_dir, headers_outcome=None):
    """Ask now, whatever the cache says, for the check-access skill: skips both the cached
    answer and the cached marketplace token, so ASI is asked afresh. A check another
    process is making is waited out first, so this one still asks rather than skipping."""
    deadline = time.time() + _first_check_budget() + 1
    while True:
        answer = refresh(state_dir, data_dir, headers_outcome=headers_outcome, fresh=True)
        if answer is not None or time.time() >= deadline:
            return answer
        time.sleep(AWAIT_POLL_S)


def report(state_dir, data_dir, headers_outcome=None, no_library=None):
    """What the check-access skill shows: the fresh answer, and why when it is off.
    `no_library` is what SessionStart tells the developer when no library is installed
    (None when one is): with access on, the router is still off, and this says why, so
    check-access agrees with SessionStart. Topogy's answer comes first when it is off."""
    if not data_dir:
        on = enabled(state_dir)
        if on and no_library:
            return "\n".join(["Topogy Router: off.", no_library, NO_DATA_DIR])
        return "\n".join([f"Topogy Router: {'on' if on else 'off'}.", NO_DATA_DIR])
    import marketplace_auth as ma
    answer = check_now(state_dir, data_dir, headers_outcome=headers_outcome)
    if answer is None:
        return BUSY_CHECK
    auth = ma.read_auth(data_dir) or {}
    email = auth.get("email")
    who = f" as {email}" if isinstance(email, str) and email else ""
    if answer["enabled"] and no_library:
        lines = [f"Topogy Router: off (no skills library is installed; your Topogy sign-in{who} has access)."]
    else:
        lines = [f"Topogy Router: {'on' if answer['enabled'] else 'off'} (from your Topogy sign-in{who}; "
                 f"next automatic check in {answer['ttl']}s)."]
    why = _why(answer.get("outcome"), answer.get("detail"), data_dir)
    if why:
        lines.append(why)
    if answer["enabled"] and no_library:
        lines.append(no_library)
    lines.append(NEW_ANSWER)
    return "\n".join(lines)


def _why(kind, detail, data_dir):
    import marketplace_auth as ma
    if kind == ma.NOT_SIGNED_IN:
        return f"You're not signed in to Topogy. {TO_SIGN_IN}"
    if kind == ma.EXPIRED:
        if ma.get_status(data_dir) == "expired_not_entitled":
            return ("Your Topogy sign-in has expired, and the Topogy Router wasn't enabled for you "
                    "the last time Topogy answered. If an admin has since turned it on, type "
                    "`/skills-router:login` to sign in again, then start a new session.")
        return f"Your Topogy sign-in has expired. {TO_SIGN_IN_AGAIN}"
    if kind == ma.REFUSED:
        return (f"Topogy didn't accept your sign-in ({detail}). Type `/skills-router:login` to sign "
                "in again, then start a new session.")
    if kind == ma.NOT_ENTITLED:
        return "The Topogy Router isn't enabled for you. Ask a Topogy admin to turn it on."
    if kind == ma.NOT_SET_UP:
        return "Your organization isn't serving a skills library from Topogy yet."
    if kind == ma.UNREACHABLE:
        return f"Couldn't reach Topogy. {KEPT}"
    if kind == ma.BUSY:
        return f"Couldn't check: another run is refreshing your sign-in. {KEPT}"
    if kind == ma.SUPERSEDED:
        return f"Couldn't check: your sign-in changed while checking. {KEPT}"
    if kind == ERROR:
        return f"Couldn't check: {detail}. {KEPT}"
    return None


def refresh(state_dir, data_dir, headers_outcome=None, fresh=False):
    """Ask through the sign-in in data_dir and cache the answer. Returns None when another
    check is running. fresh=True skips the cached marketplace token."""
    lock = _lock(state_dir)
    if lock is None:
        return None
    try:
        return _refresh(state_dir, data_dir, headers_outcome, fresh)
    finally:
        try:
            os.unlink(lock)
        except OSError:
            pass


def _refresh(state_dir, data_dir, headers_outcome=None, fresh=False):
    """Map what the headers helper did on this call to the router's answer. Never reads the
    auth-status an earlier run left: a stale status must not decide routing."""
    try:
        import marketplace_auth as ma
        asked_for = _sign_in(data_dir)
        _, outcome = (headers_outcome or ma.headers_outcome)(data_dir, fresh=fresh)
        kind = outcome.kind
        if kind == ma.NOT_SIGNED_IN and _under_codex():
            ma.clear_stale_status(data_dir)
    except Exception as exc:
        return dict(_keep_last_answer(state_dir), outcome=ERROR, detail=repr(exc))
    # Under the lock signing in and out take, so neither can land between this check and
    # the write: an answer for a sign-in that's gone must not undo a sign-out or speak for
    # the next sign-in. A busy or unusable lock still lets the same sign-in's answer through.
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(ma.locked(data_dir, ma.LOCK_WAIT_S))
        except OSError:
            pass
        if _sign_in(data_dir) != asked_for:
            return {"enabled": enabled(state_dir), "ttl": _next_check_in(state_dir), "failed": True,
                    "outcome": ma.SUPERSEDED, "detail": None}
        return _record(state_dir, data_dir, ma, outcome, kind, fresh)


def _next_check_in(state_dir):
    """Seconds until the cached answer, left as it was, is asked again; RETRY_S once it
    has run out."""
    cache = _read_cache(state_dir)
    left = math.ceil(harness.number(cache.get("checked_at")) + harness.number(cache.get("ttl")) - time.time())
    return left if _answer(cache) is not None and left > 0 else RETRY_S


def _sign_in(data_dir):
    """Which sign-in a check asks through. A token refresh keeps it; signing out or in
    again changes it."""
    import marketplace_auth as ma
    auth = ma.read_auth(data_dir)
    return None if auth is None else ("signed in", auth.get("signed_in_at"))


def _record(state_dir, data_dir, ma, outcome, kind, fresh=False):
    now = time.time()
    if kind == ma.BUSY and not fresh:
        # Usually Claude Code's own marketplace fetch, which leaves a fresh token behind. An
        # explicit check never settles for it: it keeps the last answer instead.
        until = ma.cached_until(ma.read_auth(data_dir) or {}, now)
        if until is not None:
            outcome = ma.Outcome(ma.CACHED, valid_until=until)
            kind = ma.CACHED
    if kind in (ma.GRANTED, ma.CACHED):
        # Recheck when the helper stops using this token, so a switch-off lands within its life.
        ttl = max(MIN_TTL_S, math.ceil(outcome.valid_until - ma.CACHE_MARGIN_S - now))
        answer = _write_cache(state_dir, True, ttl)
    elif kind == ma.NOT_ENTITLED:
        answer = _write_cache(state_dir, False, ACCESS_TTL_S)
    elif kind in (ma.NOT_SET_UP, ma.NOT_SIGNED_IN, ma.EXPIRED, ma.REFUSED):
        answer = _write_cache(state_dir, False, RETRY_S)
    else:  # unreachable, busy, superseded: the answer is unknown, not negative
        answer = _keep_last_answer(state_dir)
    return dict(answer, outcome=kind, detail=outcome.detail)


def _under_codex():
    return harness.UNDER_CODEX


def _keep_last_answer(state_dir):
    """A failed check: keep the last answer, but ask again in RETRY_S rather than its TTL.
    With none, the router stays off, marked as never answered: it is not Topogy saying no."""
    cache = _read_cache(state_dir)
    last = _answer(cache)
    unanswered = last is None or (last is False and cache.get("unanswered") is True)
    return dict(_write_cache(state_dir, last is True, RETRY_S, unanswered=unanswered), failed=True)


def _answer(cache):
    """The cached on/off answer if the sign-in wrote it, else None."""
    if cache.get("source") != SOURCE or not isinstance(cache.get("enabled"), bool):
        return None
    return cache["enabled"]


def _read_cache(state_dir):
    try:
        with open(os.path.join(state_dir, CACHE)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(state_dir, is_enabled, ttl, unanswered=False):
    data = {"enabled": is_enabled, "checked_at": int(time.time()), "ttl": ttl, "source": SOURCE}
    if unanswered:
        data["unanswered"] = True
    path = os.path.join(state_dir, CACHE)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)
    return data


def _lock(state_dir):
    path = os.path.join(state_dir, LOCK)
    try:
        if time.time() - os.path.getmtime(path) > LOCK_STALE_S:
            os.unlink(path)
    except OSError:
        pass
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except OSError:
        return None
    return path


if __name__ == "__main__":
    now_cmd = sys.argv[1:2] == ["now"] and len(sys.argv) <= 3
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "refresh":
            refresh(sys.argv[2], sys.argv[3])
        elif now_cmd:
            # Run by hand (the check-access skill): the state dir as the hooks resolve it, and
            # the plugin's data dir as the skill passes it.
            import lib
            try:
                # What SessionStart would say with no library installed, so the two agree.
                no_library = None if lib.has_library() else lib.claude_no_library_notice(
                    os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
            except Exception:
                no_library = None  # fail open: report Topogy's answer as before
            print(report(lib.STATE_DIR, (sys.argv[2:] or [None])[0], no_library=no_library))
    except Exception as exc:
        if now_cmd:
            print(f"Access check failed: {exc!r}")
    sys.exit(0)
