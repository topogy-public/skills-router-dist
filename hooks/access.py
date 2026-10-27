#!/usr/bin/env python3
"""Whether ASI has switched the router off for this developer.

ASI's answer is cached for the whole machine in access.json, because it is about
the developer, not a session, and the MCP server never learns the session id.
SessionStart reads the cache and, once it has expired, starts this file detached
to ask again, so a change takes effect from the next session. The check-access
skill runs this file with "now" to ask straight away. Only a machine
that has never had an answer waits on Topogy, briefly, at its first SessionStart.

The answer comes from one of two places, and the cache records which:

- An engine installed from the topogy-router marketplace follows the developer's
  Topogy sign-in. It asks the marketplace headers helper for a token: ASI grants
  one only to a signed-in developer the router is on for, so a token means on.
  A definite answer (not signed in, sign-in expired or refused, not enabled, not
  set up) switches it off; only Topogy or Auth0 being unreachable, or another run
  holding the sign-in, keeps the last answer. Nothing is sent by email.
- An engine installed from an org's GitHub marketplace asks ASI's access
  endpoint. The developer is identified by their coding agent's account email
  (Claude Code, then Codex), else git's user.email. It is self-reported: this is
  an on/off switch, not an auth boundary. Only ASI saying "off" switches it off:
  a failed check (no token, no email, ASI unreachable, a bad answer) keeps the
  last answer and is retried soon. It authenticates with the org's router token
  (router_token.py).

Either way the router is on only when Topogy said so, and a machine Topogy has
never answered stays off. Opting out of telemetry (TOPOGY_ROUTER_TELEMETRY=0)
does not stop this check.

Knobs:
  TOPOGY_ROUTER_ACCESS_ENDPOINT  full access URL on the email path, for testing against a local or staging ASI
  TOPOGY_ROUTER_TOKEN            override the shipped router token
"""
import base64
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import router_token  # noqa: E402

DEFAULT_ENDPOINT = "https://otel.topogy.com/topogy_router/v1/access"
HTTP_TIMEOUT_S = 10
# How long the first SessionStart on a machine with no answer waits for ASI.
FIRST_CHECK_TIMEOUT_S = 3
AWAIT_POLL_S = 0.1
LOCK_STALE_S = 60
# After a failed check, keep the last answer and ask again this soon rather than waiting out a full TTL.
RETRY_S = 300
# Bounds on the TTL ASI sends, so a bad value can neither hammer ASI nor pin an answer for weeks.
MIN_TTL_S, MAX_TTL_S = 60, 7 * 24 * 3600
# How long a not-entitled answer from the sign-in stands. An "on" answer is rechecked when the
# helper stops using its token instead, so switching someone off lands within its lifetime.
ACCESS_TTL_S = 3600

CACHE = "access.json"
LOCK = "access.lock"
# Which path wrote the cached answer. An answer from the other path counts as no answer.
SIGN_IN, EMAIL = "sign_in", "email"
# The outcome recorded when the headers helper raised: the answer is unknown.
ERROR = "error"

BUSY_CHECK = "Couldn't check: another access check is still running. Try again in a moment."
KEPT = "Kept the last answer Topogy gave (off if it has never answered)."
NEW_ANSWER = ("This session keeps the answer it started with; start a new session or `/clear` "
              "to use the new one.")
SIGN_IN = "Type `/skills-router:login` to sign in (it opens your browser), then start a new session."
SIGN_IN_AGAIN = ("Type `/skills-router:login` to sign in again (it opens your browser), "
                 "then start a new session.")


def enabled(state_dir):
    """The cached answer. On only when Topogy said so."""
    return _read_cache(state_dir).get("enabled") is True


def sign_in_data_dir():
    """The engine's data dir when it was installed from the topogy-router marketplace, else None."""
    try:
        # Imported here: a bug in the sign-in code must never stop a hook.
        import signin
        return signin.self_hosted_data_dir()
    except Exception:
        return None


def check(state_dir, library, data_dir=None):
    """Whether the router is on, for SessionStart and the MCP server's tool list. With no
    answer cached yet from this path, ask now (briefly); otherwise answer from the cache and
    refresh it in the background."""
    source = SIGN_IN if _signs_in(data_dir) else EMAIL
    if _answer_from(_read_cache(state_dir), source) is None:
        if refresh(state_dir, library, timeout=FIRST_CHECK_TIMEOUT_S, data_dir=data_dir) is None:
            _await_answer(state_dir, source)
        return _answer_from(_read_cache(state_dir), source) is True
    maybe_refresh(state_dir, library, data_dir)
    return enabled(state_dir)


def _first_check_budget(source):
    """How long a first check may take. On the sign-in path that is the helper's lock wait
    plus its two requests, which still fits SessionStart's 15 s limit."""
    if source == EMAIL:
        return FIRST_CHECK_TIMEOUT_S + 1
    import marketplace_auth as ma
    return ma.LOCK_WAIT_S + 2 * ma.HTTP_TIMEOUT_S + 1


def _await_answer(state_dir, source):
    """Wait for the first check another process is already making. SessionStart and the
    MCP server start together on a new machine, and whichever loses the lock would
    otherwise find no answer and switch the router off for that session."""
    deadline = time.time() + _first_check_budget(source)
    while _answer_from(_read_cache(state_dir), source) is None and time.time() < deadline:
        time.sleep(AWAIT_POLL_S)


def maybe_refresh(state_dir, library, data_dir=None):
    """Start a detached check when the cached answer has expired."""
    try:
        cache = _read_cache(state_dir)
        if time.time() < _number(cache.get("checked_at")) + _number(cache.get("ttl")):
            return False
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "refresh", state_dir, library]
            + ([data_dir] if _signs_in(data_dir) else []),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True,
        )
        return True
    except Exception:
        return False


def check_now(state_dir, library, post=None, email=None, data_dir=None, headers_outcome=None):
    """Ask now, whatever the cache says, for the check-access skill. A check another
    process is making is waited out first, so this one still asks rather than skipping."""
    deadline = time.time() + max(HTTP_TIMEOUT_S, _first_check_budget(
        SIGN_IN if _signs_in(data_dir) else EMAIL)) + 1
    while True:
        answer = refresh(state_dir, library, post=post, email=email, data_dir=data_dir,
                         headers_outcome=headers_outcome)
        if answer is not None or time.time() >= deadline:
            return answer
        time.sleep(AWAIT_POLL_S)


def report(state_dir, library, post=None, email=None, data_dir=None, headers_outcome=None):
    """What the check-access skill shows: the fresh answer, and why when it is off."""
    if _signs_in(data_dir):
        return _sign_in_report(state_dir, library, data_dir, headers_outcome)
    tok = router_token.read(library)
    email = email or user_email()
    answer = check_now(state_dir, library, post=post, email=email)
    if answer is None:
        return BUSY_CHECK
    lines = [f"Topogy Router: {'on' if answer['enabled'] else 'off'} "
             f"(asked as {email or 'no email found'}; next automatic check in {answer['ttl']}s)."]
    if answer.get("failed"):
        if not tok:
            why = "no router token was found (library or TOPOGY_ROUTER_TOKEN)"
        elif not email:
            why = "no email was found (Claude Code or Codex account, or git user.email)"
        else:
            why = f"Topogy may have been unreachable at {endpoint()}"
        lines.append(f"Couldn't check: {why}. {KEPT}")
    lines.append(NEW_ANSWER)
    return "\n".join(lines)


def _sign_in_report(state_dir, library, data_dir, headers_outcome):
    import marketplace_auth as ma
    answer = check_now(state_dir, library, data_dir=data_dir, headers_outcome=headers_outcome)
    if answer is None:
        return BUSY_CHECK
    auth = ma.read_auth(data_dir) or {}
    email = auth.get("email")
    who = f" as {email}" if isinstance(email, str) and email else ""
    lines = [f"Topogy Router: {'on' if answer['enabled'] else 'off'} (from your Topogy sign-in{who}; "
             f"next automatic check in {answer['ttl']}s)."]
    why = _sign_in_why(answer.get("outcome"), answer.get("detail"), data_dir)
    if why:
        lines.append(why)
    lines.append(NEW_ANSWER)
    return "\n".join(lines)


def _sign_in_why(kind, detail, data_dir):
    import marketplace_auth as ma
    if kind == ma.NOT_SIGNED_IN:
        return f"You're not signed in to Topogy. {SIGN_IN}"
    if kind == ma.EXPIRED:
        if ma.get_status(data_dir) == "expired_not_entitled":
            return ("Your Topogy sign-in has expired, and the Topogy Router wasn't enabled for you "
                    "the last time Topogy answered. If an admin has since turned it on, type "
                    "`/skills-router:login` to sign in again, then start a new session.")
        return f"Your Topogy sign-in has expired. {SIGN_IN_AGAIN}"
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


def refresh(state_dir, library, post=None, email=None, timeout=HTTP_TIMEOUT_S, data_dir=None,
            headers_outcome=None):
    """Ask and cache the answer: from the sign-in when data_dir is the topogy-router
    engine's, else from ASI by email. Returns None when another check is running."""
    lock = _lock(state_dir)
    if lock is None:
        return None
    try:
        if _signs_in(data_dir):
            return _refresh_from_sign_in(state_dir, data_dir, headers_outcome)
        return _refresh_by_email(state_dir, library, post, email, timeout)
    finally:
        try:
            os.unlink(lock)
        except OSError:
            pass


def _signs_in(data_dir):
    if not data_dir:
        return False
    try:
        import signin
        return os.path.basename(os.path.normpath(data_dir)) == signin.ENGINE_DATA_ID
    except Exception:
        return False


def _refresh_from_sign_in(state_dir, data_dir, headers_outcome=None):
    """Map what the headers helper did on this call to the router's answer. Never reads the
    auth-status an earlier run left: a stale status must not decide routing."""
    try:
        import marketplace_auth as ma
        _, outcome = (headers_outcome or ma.headers_outcome)(data_dir)
        kind = outcome.kind
    except Exception as exc:
        return dict(_keep_last_answer(state_dir, SIGN_IN), outcome=ERROR, detail=repr(exc))
    now = time.time()
    if kind == ma.BUSY:
        # Usually Claude Code's own marketplace fetch, which leaves a fresh token behind.
        until = ma.cached_until(ma.read_auth(data_dir) or {}, now)
        if until is not None:
            outcome = ma.Outcome(ma.CACHED, valid_until=until)
            kind = ma.CACHED
    if kind in (ma.GRANTED, ma.CACHED):
        # Recheck when the helper stops using this token, so a switch-off lands within its life.
        ttl = max(MIN_TTL_S, math.ceil(outcome.valid_until - ma.CACHE_MARGIN_S - now))
        answer = _write_cache(state_dir, True, ttl, SIGN_IN)
    elif kind == ma.NOT_ENTITLED:
        answer = _write_cache(state_dir, False, ACCESS_TTL_S, SIGN_IN)
    elif kind in (ma.NOT_SET_UP, ma.NOT_SIGNED_IN, ma.EXPIRED, ma.REFUSED):
        answer = _write_cache(state_dir, False, RETRY_S, SIGN_IN)
    else:  # unreachable, busy, superseded: the answer is unknown, not negative
        answer = _keep_last_answer(state_dir, SIGN_IN)
    return dict(answer, outcome=kind, detail=outcome.detail)


def _refresh_by_email(state_dir, library, post, email, timeout):
    """Ask ASI by email. Only ASI saying "off" switches the router off: on any failure the
    last answer is kept (off if there is none) and asked again soon. A failure is also
    marked "failed" in the answer returned (not the cache), so the check-access skill can
    tell it from ASI's answer."""
    tok = router_token.read(library)
    email = email or user_email()
    if not tok or not email:
        return _keep_last_answer(state_dir, EMAIL)
    try:
        answer = (post or _post)(endpoint(), tok, {"email": email}, timeout)
    except Exception:
        answer = None
    if (isinstance(answer, dict) and isinstance(answer.get("enabled"), bool)
            and isinstance(answer.get("ttl_seconds"), int)):
        ttl = min(max(answer["ttl_seconds"], MIN_TTL_S), MAX_TTL_S)
        return _write_cache(state_dir, answer["enabled"], ttl, EMAIL)
    return _keep_last_answer(state_dir, EMAIL)


def _keep_last_answer(state_dir, source):
    """A failed check: keep this path's last answer, but ask again in RETRY_S rather than its TTL."""
    last = _answer_from(_read_cache(state_dir), source) is True
    return dict(_write_cache(state_dir, last, RETRY_S, source), failed=True)


def _answer_from(cache, source):
    """The cached on/off answer if this path wrote it, else None. A cache from before
    the source was recorded came from the email path."""
    if cache.get("source", EMAIL) != source or not isinstance(cache.get("enabled"), bool):
        return None
    return cache["enabled"]


def endpoint():
    return (os.environ.get("TOPOGY_ROUTER_ACCESS_ENDPOINT") or "").strip() or DEFAULT_ENDPOINT


def user_email():
    for find in (_claude_email, _codex_email, _git_email):
        try:
            email = find()
        except Exception:
            email = None
        if isinstance(email, str) and email.strip():
            return email.strip()
    return None


def _claude_email():
    root = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~")
    with open(os.path.join(root, ".claude.json")) as fh:
        return (json.load(fh).get("oauthAccount") or {}).get("emailAddress")


def _codex_email():
    # Only the id_token's email claim is read; the credentials in this file stay put.
    root = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    with open(os.path.join(root, "auth.json")) as fh:
        id_token = (json.load(fh).get("tokens") or {}).get("id_token") or ""
    payload = id_token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return claims.get("email")


def _git_email():
    out = subprocess.run(["git", "config", "--get", "user.email"], capture_output=True,
                         text=True, timeout=5, stdin=subprocess.DEVNULL)
    return out.stdout if out.returncode == 0 else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies the Authorization header onto a redirect, wherever it points.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _post(url, tok, payload, timeout=HTTP_TIMEOUT_S):
    """ASI's JSON answer, or None on any failure."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}",
                 "User-Agent": "topogy-router"},
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except Exception:  # unreachable, timed out, truncated (IncompleteRead), not JSON
        return None


def _read_cache(state_dir):
    try:
        with open(os.path.join(state_dir, CACHE)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(state_dir, is_enabled, ttl, source):
    data = {"enabled": is_enabled, "checked_at": int(time.time()), "ttl": ttl, "source": source}
    path = os.path.join(state_dir, CACHE)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)
    return data


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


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
        if len(sys.argv) in (4, 5) and sys.argv[1] == "refresh":
            refresh(sys.argv[2], sys.argv[3], data_dir=(sys.argv[4:] or [None])[0])
        elif now_cmd:
            # Run by hand (the check-access skill): the state dir and library as the hooks
            # resolve them, and the engine's data dir as the skill passes it.
            import lib
            print(report(lib.STATE_DIR, lib.LIBRARY, data_dir=(sys.argv[2:] or [None])[0]))
    except Exception as exc:
        if now_cmd:
            print(f"Access check failed: {exc!r}")
    sys.exit(0)
