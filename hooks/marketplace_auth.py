#!/usr/bin/env python3
"""The library marketplace's headersHelper: turns the developer's Topogy sign-in into a
short-lived marketplace token.

Claude Code runs this before fetching the library's catalog or zip and sends whatever
headers it prints. SessionStart copies this file, alone, into the engine's data dir as
`marketplace-auth`, so it uses the stdlib only and finds its state next to itself. It
never prompts and never reads or forwards its environment: helpers run from managed
settings inherit credentials such as ANTHROPIC_API_KEY.

The common path is a file read: a cached marketplace token with time left. Otherwise
it rotates the Auth0 refresh token and exchanges the new access token at ASI. Failures
print nothing and exit 1; ones the developer must act on leave a word in auth-status
for SessionStart to show, and transient ones leave a backoff marker so later runs give
up at once instead of each spending seconds of Claude Code's 10 s limit.
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from typing import Iterator, NamedTuple

AUTH = "auth.json"
STATUS = "auth-status"
BACKOFF = "auth-backoff"
LOCK = "auth.lock"
NOTICES = "notices.json"
# The auth-status a definite "not enabled" answer leaves. A status, not an Outcome kind,
# though it reads the same.
STATUS_NOT_ENTITLED = "not_entitled"

# A cached token needs this much life left: Claude Code reuses the helper's output for 60 s.
CACHE_MARGIN_S = 90
BACKOFF_S = 300
HTTP_TIMEOUT_S = 4
# Lock wait plus both requests stays under Claude Code's 10 s limit on the helper.
LOCK_WAIT_S = 1.5
LOCK_POLL_S = 0.05

EXCHANGE_PATH = "/api/topogy-router/marketplace-token"
# The exchange answer's lists of the workflows and rulesets assigned to the developer.
# guidance.py reads them back from auth.json under the same names.
ASSIGNMENT_KEYS = ("workflow_ids", "ruleset_ids")
# Set on auth.json once Auth0 refuses its refresh token. A sign-in writes a new auth.json
# without it.
REFRESH_EXPIRED = "refresh_token_expired"


class SignInExpired(Exception):
    """Auth0 no longer accepts the refresh token: revoked, expired or rotated away."""


class NotEntitled(Exception):
    """ASI has the router off for this developer."""


class NotSetUp(Exception):
    """The developer's org has no marketplace yet."""


class Refused(Exception):
    """ASI wouldn't accept this developer (deactivated, unknown domain, SSO required...)."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class Unreachable(Exception):
    """A network error, timeout, server error or an answer we can't use."""


# What happened on one headers_outcome call. The access check maps these to the router's
# on/off answer, so it never has to trust an auth-status an earlier run left behind.
GRANTED = "granted"
CACHED = "cached"
NOT_SIGNED_IN = "not_signed_in"
EXPIRED = "expired"
REFUSED = "refused"
NOT_ENTITLED = "not_entitled"
NOT_SET_UP = "not_set_up"
UNREACHABLE = "unreachable"
BUSY = "busy"
# A sign-in or sign-out landed mid-call.
SUPERSEDED = "superseded"


class Outcome(NamedTuple):
    kind: str
    valid_until: float | None = None
    detail: str | None = None


def read_auth(data_dir: str) -> dict | None:
    try:
        with open(os.path.join(data_dir, AUTH)) as fh:
            auth = json.load(fh)
    except (OSError, ValueError):
        return None
    return auth if isinstance(auth, dict) else None


def write_auth(data_dir: str, auth: dict) -> None:
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, AUTH)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(auth, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def set_status(data_dir: str, status: str | None) -> None:
    path = os.path.join(data_dir, STATUS)
    if status is None:
        _unlink(path)
        return
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        fh.write(status)
    os.replace(tmp, path)


def get_status(data_dir: str) -> str | None:
    try:
        with open(os.path.join(data_dir, STATUS)) as fh:
            return fh.read().strip() or None
    except OSError:
        return None


@contextmanager
def locked(data_dir: str, wait: float) -> Iterator[bool]:
    """Holds auth.lock while the body runs, if it can be had within `wait` seconds. The
    kernel drops a flock when its holder dies, so a crashed run never leaves it stuck."""
    os.makedirs(data_dir, exist_ok=True)
    fd = os.open(os.path.join(data_dir, LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies the Authorization header onto a redirect, wherever it points.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _send(req: urllib.request.Request) -> tuple[int, dict]:
    """The status and JSON body. A body that isn't a JSON object reads as {}; network
    failures raise."""
    try:
        with _OPENER.open(req, timeout=HTTP_TIMEOUT_S) as resp:
            return resp.status, _json_object(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, _json_object(exc.read())
        finally:
            exc.close()


def _json_object(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _post_form(url: str, form: dict) -> tuple[int, dict]:
    return _send(urllib.request.Request(
        url, data=urllib.parse.urlencode(form).encode(), method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json",
                 "User-Agent": "topogy-router"},
    ))


def _post_json(url: str, bearer: str) -> tuple[int, dict]:
    return _send(urllib.request.Request(
        url, data=b"", method="POST",
        headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json",
                 "User-Agent": "topogy-router"},
    ))


def refresh(auth: dict, post_form=_post_form) -> dict:
    """Rotates the refresh token at Auth0. Returns the new access and refresh tokens."""
    try:
        status, body = post_form(f"https://{auth['auth0_domain']}/oauth/token", {
            "grant_type": "refresh_token",
            "client_id": auth["client_id"],
            "refresh_token": auth["refresh_token"],
        })
    except Exception as exc:
        raise Unreachable(repr(exc)) from exc
    # Auth0 answers a revoked, expired or rotated-away refresh token with 403, not 400. Any
    # other 4xx but a rate limit (a deleted client, a disabled connection) won't clear up by
    # retrying either.
    if 400 <= status < 500 and status != 429:
        raise SignInExpired()
    access_token = body.get("access_token")
    if status != 200 or not _text(access_token):
        raise Unreachable(f"auth0 {status}")
    # Without rotation Auth0 sends no new refresh token, and the one used stays valid.
    refresh_token = body.get("refresh_token")
    return {"access_token": access_token,
            "refresh_token": refresh_token if _text(refresh_token) else auth["refresh_token"]}


def exchange(asi_url: str, access_token: str, post_json=_post_json) -> dict:
    """Trades an Auth0 access token for a marketplace token at ASI."""
    try:
        status, body = post_json(asi_url.rstrip("/") + EXCHANGE_PATH, access_token)
    except Exception as exc:
        raise Unreachable(repr(exc)) from exc
    detail = body.get("detail")
    if status == 200:
        expires_in = body.get("expires_in")
        if (_text(body.get("token")) and isinstance(expires_in, (int, float))
                and not isinstance(expires_in, bool) and expires_in > 0):
            return body
        raise Unreachable("unusable exchange answer")
    if status == 403 and detail == "router_not_enabled":
        raise NotEntitled()
    if status == 404 and detail == "not_set_up":
        raise NotSetUp()
    if status in (401, 403, 409):
        raise Refused(detail if _text(detail) else f"HTTP {status}")
    raise Unreachable(f"asi {status}")


def headers(data_dir: str, *, now=time.time, post_form=_post_form, post_json=_post_json) -> dict | None:
    """The headers for Claude Code's request, or None when there are none to give."""
    return headers_outcome(data_dir, now=now, post_form=post_form, post_json=post_json)[0]


def headers_outcome(data_dir: str, *, now=time.time, post_form=_post_form,
                    post_json=_post_json, fresh: bool = False) -> tuple[dict | None, Outcome]:
    """headers(), and what happened on this call. fresh=True is an explicit check: it skips
    the cached marketplace token and the backoff and exchanges again."""
    auth = read_auth(data_dir)
    if not usable(auth):
        return None, Outcome(NOT_SIGNED_IN)
    until = None if fresh else cached_until(auth, now())
    if until is not None:
        return _bearer(auth["marketplace_token"]), Outcome(CACHED, valid_until=until)
    # Auth0 won't take this refresh token again; only a new sign-in helps.
    # A fresh check falls through to the locked branch, which also drops the cached token.
    if auth.get(REFRESH_EXPIRED) and not fresh:
        return None, Outcome(EXPIRED)
    # The backoff shields Auth0 and ASI from the headers helper's per-request retries; one
    # developer-initiated check is rare, so it tries once anyway (a failure renews the backoff).
    if not fresh and _backing_off(data_dir, now()):
        return None, Outcome(UNREACHABLE)
    with locked(data_dir, LOCK_WAIT_S) as got:
        if not got:
            return None, Outcome(BUSY)
        # Another run may have refreshed while this one waited.
        auth = read_auth(data_dir)
        if not usable(auth):
            return None, Outcome(NOT_SIGNED_IN)
        until = None if fresh else cached_until(auth, now())
        if until is not None:
            return _bearer(auth["marketplace_token"]), Outcome(CACHED, valid_until=until)
        if auth.get(REFRESH_EXPIRED):
            _drop_token_if_fresh(data_dir, auth, fresh)
            return None, Outcome(EXPIRED)
        # A run that held the lock may have just failed and started a backoff.
        if not fresh and _backing_off(data_dir, now()):
            return None, Outcome(UNREACHABLE)
        used = auth["refresh_token"]
        try:
            tokens = refresh(auth, post_form)
            # A sign-in that landed while this run refreshed wins.
            auth = _still_signed_in_as(data_dir, used)
            if auth is None:
                return None, Outcome(SUPERSEDED)
            auth["refresh_token"] = tokens["refresh_token"]
            write_auth(data_dir, auth)
            granted = exchange(auth["asi_url"], tokens["access_token"], post_json)
            # A sign-out or sign-in during the exchange wins: writing back would undo it.
            auth = _still_signed_in_as(data_dir, tokens["refresh_token"])
            if auth is None:
                return None, Outcome(SUPERSEDED)
            auth.update(org_fields(granted))
            save_assignments(auth, granted)
            auth["marketplace_token"] = granted["token"]
            # From the local receipt time, never the token's exp: the laptop's clock may be off.
            auth["marketplace_token_valid_until"] = now() + granted["expires_in"]
            write_auth(data_dir, auth)
            set_status(data_dir, None)
            _unlink(os.path.join(data_dir, BACKOFF))
            return _bearer(granted["token"]), Outcome(GRANTED, valid_until=auth["marketplace_token_valid_until"])
        except SignInExpired:
            auth = _still_signed_in_as(data_dir, used)
            if auth is None:
                return None, Outcome(SUPERSEDED)
            auth[REFRESH_EXPIRED] = True
            if fresh:
                _forget_marketplace_token(auth)
            write_auth(data_dir, auth)
            # Off for this developer when it lapsed, so the notice says why a sign-in may help.
            lapsed_while_off = get_status(data_dir) in (STATUS_NOT_ENTITLED, "expired_not_entitled")
            set_status(data_dir, "expired_not_entitled" if lapsed_while_off else "expired")
            return None, Outcome(EXPIRED)
        except NotEntitled:
            auth = _still_signed_in_as(data_dir, tokens["refresh_token"])
            if auth is None:
                return None, Outcome(SUPERSEDED)
            _drop_token_if_fresh(data_dir, auth, fresh)
            set_status(data_dir, STATUS_NOT_ENTITLED)
            return None, Outcome(NOT_ENTITLED)
        except Refused as exc:
            auth = _still_signed_in_as(data_dir, tokens["refresh_token"])
            if auth is None:
                return None, Outcome(SUPERSEDED)
            _drop_token_if_fresh(data_dir, auth, fresh)
            set_status(data_dir, f"refused:{exc.detail}")
            return None, Outcome(REFUSED, detail=exc.detail)
        except NotSetUp:
            _touch_backoff(data_dir, now())
            auth = _still_signed_in_as(data_dir, tokens["refresh_token"])
            if auth is None:
                return None, Outcome(SUPERSEDED)
            _drop_token_if_fresh(data_dir, auth, fresh)
            set_status(data_dir, "not_set_up")
            return None, Outcome(NOT_SET_UP)
        except Unreachable:
            _touch_backoff(data_dir, now())
            return None, Outcome(UNREACHABLE)


def _forget_marketplace_token(auth: dict) -> None:
    auth.pop("marketplace_token", None)
    auth.pop("marketplace_token_valid_until", None)


def _drop_token_if_fresh(data_dir: str, auth: dict, fresh: bool) -> None:
    """A definite failure on an explicit check must not leave a valid cached token for a
    routine refresh to trust and switch access back on."""
    if fresh:
        _forget_marketplace_token(auth)
        write_auth(data_dir, auth)


def clear_stale_status(data_dir: str) -> None:
    """A status describes a sign-in. Once auth.json is gone (signing out by deleting it) the
    status is stale and would stop SessionStart offering a new sign-in. Under the lock and
    re-checked, so a sign-in saving its auth and status meanwhile keeps both. Called on the
    Codex paths only: Claude Code's notice still reads the status."""
    if get_status(data_dir) is None:
        return
    try:
        with locked(data_dir, 0) as got:
            if got and not usable(read_auth(data_dir)):
                set_status(data_dir, None)
    except OSError:
        pass


def org_fields(granted: dict) -> dict:
    """The org's marketplace slug and URL from an exchange answer, for the Codex library
    sync. Saved from every grant: a developer who signed in before the router was on for
    them has neither until a later grant."""
    return {key: granted[key] for key in ("slug", "marketplace_url") if _text(granted.get(key))}


def save_assignments(auth: dict, granted: dict) -> None:
    """Copy the developer's workflow and ruleset ids from an exchange answer onto auth.
    [] means nothing is assigned. A list the answer lacks (an older ASI) is dropped, not
    kept from an earlier grant: no list means no filter."""
    for key in ASSIGNMENT_KEYS:
        ids = granted.get(key)
        if isinstance(ids, list) and all(_text(i) for i in ids):
            auth[key] = ids
        else:
            auth.pop(key, None)


def usable(auth: dict | None) -> bool:
    return isinstance(auth, dict) and all(
        _text(auth.get(key)) for key in ("refresh_token", "auth0_domain", "client_id", "asi_url"))


def cached_until(auth: dict, at: float) -> float | None:
    """When the cached marketplace token expires, if it still has enough life to use."""
    token, valid_until = auth.get("marketplace_token"), auth.get("marketplace_token_valid_until")
    if (_text(token) and isinstance(valid_until, (int, float)) and not isinstance(valid_until, bool)
            and valid_until > at + CACHE_MARGIN_S):
        return valid_until
    return None


def _still_signed_in_as(data_dir: str, refresh_token: str) -> dict | None:
    auth = read_auth(data_dir)
    return auth if usable(auth) and auth["refresh_token"] == refresh_token else None


def _backing_off(data_dir: str, at: float) -> bool:
    try:
        return at - os.path.getmtime(os.path.join(data_dir, BACKOFF)) < BACKOFF_S
    except OSError:
        return False


def _touch_backoff(data_dir: str, at: float) -> None:
    path = os.path.join(data_dir, BACKOFF)
    with open(path, "w"):
        pass
    os.utime(path, (at, at))


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _text(value) -> bool:
    return isinstance(value, str) and bool(value)


# A copy of harness.unlink: this file is copied out as the headers helper, so it imports nothing local.
def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def main() -> int:
    data_dir = os.path.dirname(os.path.abspath(__file__))
    try:
        result = headers(data_dir)
    except Exception:
        return 1
    if result is None:
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
