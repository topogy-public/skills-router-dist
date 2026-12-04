"""Codex's sign-in, which SessionStart starts itself.

Codex can't run the login skill: its sandbox blocks the localhost callback. So while there
is no usable sign-in, SessionStart starts an attempt and shows its link. Each attempt
supersedes the last, there are only three callback ports, and the desktop app fires
several SessionStarts per prompt, so a session reuses the attempt in progress and starts
one only when none is live. The browser opens at most once per sign-in need (the first
sign-in, an expiry, a refusal); later sessions show the link only.

Starting an attempt is the only network call, and the caller's timeout bounds it. The MCP
server's sign_in and sign_out tools (codex_account) let the developer start a sign-in or
sign out on request; sign_in shares start_or_reuse with SessionStart.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import Iterator

import harness
import marketplace_auth as ma
import signin
import topogy_login as tl

START_TIMEOUT_S = 4
# start's own auth.lock wait. A helper run can hold that lock for seconds, longer than
# SessionStart can spare, and start goes ahead without it once the wait is up.
AUTH_LOCK_WAIT_S = 0.5
LOCK_POLL_S = 0.05
BROWSER_OPENED = "browser-opened.json"
# Separate from auth.lock, which start takes itself.
START_LOCK = "login-start.lock"

NOT_SIGNED_IN = "Sign in to Topogy to turn on the Topogy Router: {url} — then start a new session."
EXPIRED = ("Your Topogy sign-in has expired, so the Topogy Router is off and your skills library "
           "isn't updating. Sign in again: {url} — then start a new session.")
REFUSED = ("Topogy didn't accept your sign-in ({detail}), so the Topogy Router is off. "
           "Sign in again: {url} — then start a new session.")
NOT_ENTITLED = signin.NOT_ENTITLED
EXPIRED_NOT_ENTITLED = ("Your Topogy sign-in has expired. If an admin has since turned the Topogy "
                        "Router on for you, sign in again: {url} — then start a new session.")
CANT_START = "{reason} Until you're signed in, the Topogy Router is off."
PORTS_BUSY = ("Can't start signing in to Topogy: ports {ports} on this machine are all in use. "
              "Free one of them, then start a new session.")
# The desktop app hides a relay sent as its own message once the answer is done, so the
# notice opens the final answer instead. The instruction leads and the notice is quoted,
# so the model relays only the notice.
TELL_DEVELOPER = ("Start your final answer to the developer's first message with this sentence, "
                  'word for word, with any link exactly as given: "{notice}" '
                  'Do not try to sign in for the developer.')


def for_model(notice: str) -> str:
    return TELL_DEVELOPER.format(notice=notice)


def session_start(data_dir: str, *, now: float, start=tl.start,
                  timeout: float = START_TIMEOUT_S) -> tuple[str, str] | None:
    """The notice as (text for the developer, text for the model), or None. Starts an
    attempt when one is needed and none is live, within `timeout` seconds."""
    deadline = time.monotonic() + timeout
    needed, need, status = needs_sign_in(data_dir)
    # A status describes a sign-in. Signing out by deleting auth.json leaves it behind,
    # and a stale not_entitled would skip sign-in for good.
    if need == "not_signed_in":
        ma.clear_stale_status(data_dir)
    shown = signin.read_notices(data_dir)
    # Shown once while the status lasts; a new status, or a new lapse, shows it again.
    for once in (ma.STATUS_NOT_ENTITLED, "expired_not_entitled"):
        if status != once:
            shown.pop(once, None)
    if not needed:
        if status == ma.STATUS_NOT_ENTITLED:
            _signed_in(data_dir)
            if shown.get(status):
                signin.write_notices(data_dir, shown)
                return None
            shown[status] = True
            signin.write_notices(data_dir, shown)
            return NOT_ENTITLED, for_model(NOT_ENTITLED)
        signin.write_notices(data_dir, shown)
        _signed_in(data_dir)
        return None
    signin.write_notices(data_dir, shown)
    detail = status[len("refused:"):] if need == "refused" else None
    # An expiry while not entitled has no need: the link shows every session, so it is reused
    # or renewed until an admin's grant can land, and the browser never opens for it.
    text = {"refused": REFUSED, "expired": EXPIRED,
            "not_signed_in": NOT_SIGNED_IN}.get(need, EXPIRED_NOT_ENTITLED)

    attempt, problem, reason = start_or_reuse(data_dir, need, now=now, deadline=deadline, start=start)
    if attempt is None:
        if problem is None:
            return None
        user = CANT_START.format(reason=codex_problem(problem))
    else:
        user = text.format(url=attempt["url"], detail=detail)
        if reason:
            user = f"{reason} {user}"
    return user, for_model(user)


def needs_sign_in(data_dir: str) -> tuple[bool, str | None, str]:
    """(whether a new sign-in is needed, the browser-once need it counts under, the status
    judged by: "" without a usable sign-in, since any saved one is stale). An expiry while
    not entitled needs a sign-in but no need."""
    if not ma.usable(ma.read_auth(data_dir)):
        return True, "not_signed_in", ""
    status = ma.get_status(data_dir) or ""
    if status.startswith("refused:"):
        return True, "refused", status
    if status == "expired":
        return True, "expired", status
    if status == "expired_not_entitled":
        return True, None, status
    return False, None, status


def start_or_reuse(data_dir: str, need: str | None, *, now: float, deadline: float, start=tl.start,
                   force_browser: bool = False, open_browser=None) -> tuple[dict | None, str | None, str | None]:
    """(live attempt, why it couldn't start, why the last one failed), under login-start.lock
    so racing callers reuse one attempt. The browser opens once per need, or always with
    `force_browser`, an explicit request, which also takes this need's browser-once."""
    reason = problem = None
    opened = False
    with _start_lock(data_dir, deadline) as got:
        if got:
            reason = _take_result(data_dir)
        attempt = tl.current_attempt(data_dir, now)
        if attempt is None and got:
            open_now = force_browser or (need is not None and (_read_record(data_dir) or {}).get("need") != need)
            remaining = max(deadline - time.monotonic(), 0)
            kwargs = {"fetch_timeout": remaining, "lock_wait": min(AUTH_LOCK_WAIT_S, remaining),
                      "report_spawn_failure": True}
            urls = []

            def opener(url):
                # Detached by default: webbrowser.open can block on a console browser while
                # this holds the start lock, past SessionStart's deadline.
                urls.append(url)
                return (open_browser or open_detached)(url)
            kwargs["open_browser"] = opener if open_now else _no_browser
            try:
                problem = start(data_dir, **kwargs)
            except Exception as exc:
                problem = f"Couldn't start signing in to Topogy ({exc!r})."
            attempt = tl.current_attempt(data_dir, time.time())
            # Only a browser opened for the attempt now live counts as opened.
            opened = attempt is not None and attempt["url"] in urls
        elif attempt is not None and force_browser:
            try:
                (open_browser or open_detached)(attempt["url"])
            except Exception:
                pass
            opened = True
        if opened and got:
            _write_record(data_dir, {"at": now, "need": need})
    return attempt, problem, reason


def _signed_in(data_dir: str) -> None:
    """A usable sign-in ends the need: the next one opens the browser again, and the
    finished attempt is neither reused nor its result shown as a reason."""
    harness.unlink(os.path.join(data_dir, BROWSER_OPENED))
    if os.path.exists(os.path.join(data_dir, tl.RESULT)):
        for name in (tl.RESULT, tl.STARTED):
            harness.unlink(os.path.join(data_dir, name))


def _take_result(data_dir: str) -> str | None:
    """Why the last attempt failed, once, with the slash command taken out. Consuming the
    result also ends that attempt, so a new one starts."""
    try:
        with open(os.path.join(data_dir, tl.RESULT)) as fh:
            message = json.load(fh)["message"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for name in (tl.RESULT, tl.STARTED):
        harness.unlink(os.path.join(data_dir, name))
    # These follow a saved sign-in, which the status and auth.json already describe.
    if not isinstance(message, str) or message.startswith("Signed in") or message == tl.NOT_ENTITLED:
        return None
    return message.replace(tl.TRY_AGAIN, "").strip() or None


def codex_problem(problem: str) -> str:
    """A start problem as Codex shows it: without the slash command Codex can't run."""
    if isinstance(problem, tl.PortsBusy):
        return PORTS_BUSY.format(ports=tl.ports_text())
    return problem.replace(tl.TRY_AGAIN, "").strip()


def _no_browser(url: str) -> bool:
    return False


def open_detached(url: str) -> bool:
    """Open the browser without waiting on it or sharing this process's stdio, which
    carries the hook's output or the MCP server's JSON-RPC: a launcher's output would
    corrupt it and a console browser would read its stdin. Never raises."""
    try:
        subprocess.Popen([sys.executable, "-m", "webbrowser", "-t", url],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        return True
    except Exception:
        return False


def _read_record(data_dir: str) -> dict | None:
    try:
        with open(os.path.join(data_dir, BROWSER_OPENED)) as fh:
            record = json.load(fh)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _write_record(data_dir: str, record: dict) -> None:
    try:
        tl.write_private(os.path.join(data_dir, BROWSER_OPENED), json.dumps(record))
    except OSError:
        pass


@contextmanager
def _start_lock(data_dir: str, deadline: float) -> Iterator[bool]:
    """Holds login-start.lock if it can be had before `deadline` (time.monotonic()), so
    racing sessions check for a live attempt and start one as a single step."""
    os.makedirs(data_dir, exist_ok=True)
    fd = os.open(os.path.join(data_dir, START_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    got = False
                    break
                time.sleep(LOCK_POLL_S)
        yield got
    finally:
        os.close(fd)
