#!/usr/bin/env python3
"""/skills-router:login and /skills-router:logout: sign this machine in to Topogy, or out.

Sign-in is Auth0's authorization code flow with PKCE and a one-shot listener on
127.0.0.1. Which Auth0 tenant and client to use comes from ASI at each `start`, so a
build carries only the ASI URL; the last answer is kept for when ASI can't be reached. It runs as two skill commands because the Bash tool shows output only when
a command ends and stops it after 120 s: `start` prints the authorize URL and hands
the listener to a detached `complete` process; `wait` polls for that process's result.
`complete` trades the code for Auth0 tokens, exchanges the access token at ASI, and
saves the sign-in to auth.json for the marketplace headers helper.

Each `start` is an attempt with its own ID and authorize URL in STARTED. A newer
`start` or a logout replaces or removes it, and an older `complete` that finds its ID
gone saves nothing and leaves no result. Under Codex, SessionStart starts the attempts
(see codex_signin).
"""
from __future__ import annotations

import base64
import functools
import hashlib
import html
import http.server
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser

import harness
import marketplace_auth as ma

DEFAULT_ASI_URL = "https://app.topogy.com"
SIGN_IN_CONFIG_PATH = "/api/topogy-router/sign-in-config"
SIGN_IN_CONFIG = "sign-in-config.json"
SIGN_IN_CONFIG_KEYS = ("auth0_domain", "client_id", "audience")
# Each one is registered as a callback URL on the Auth0 app, so they can't change
# without an Auth0 change in every environment.
CALLBACK_PORTS = (47821, 47822, 47823)

LOGIN_TIMEOUT_S = 300
# Under the Bash tool's 120 s default timeout.
WAIT_S = 100
WAIT_POLL_S = 0.2
SCOPES = "openid profile email offline_access"
RESULT = "login-result.json"
PENDING = "login-pending.json"
# The current attempt: when it started, its ID and its authorize URL.
STARTED = "login-started"
# How long after `start` a missing result means `complete` died: its own timeout, plus
# the token requests and the lock wait that follow the callback.
RESULT_MARGIN_S = 60
# The helper holds the lock for at most its own 10 s limit.
SAVE_LOCK_WAIT_S = 15
# A browser that connects and never sends a request mustn't stall the listener.
REQUEST_TIMEOUT_S = 10

NOT_CONFIGURED = "Topogy sign-in isn't configured in this engine build."
NO_DATA_DIR = ("Claude Code didn't give the plugin a data directory, so there's nowhere to keep "
               "a Topogy sign-in.")
STILL_WAITING = "Still waiting for you to finish signing in in the browser."
TRY_AGAIN = "Run `/skills-router:login` to try again."
SIGNED_IN = ("Signed in to Topogy{as_email}. Start a new session to turn on the Topogy Router and "
             "get your skills library.")
NOT_ENTITLED = ("The Topogy Router isn't enabled for you yet. "
                "Your library will arrive when an admin turns it on.")
NOT_SET_UP = "Your organization isn't set up for the self-hosted marketplace yet."
CANT_REACH = "Can't reach Topogy to start signing in. Try again later."
SPAWN_FAILED = "Couldn't start listening for the sign-in ({!r}). " + TRY_AGAIN
PORTS_BUSY = ("Can't start signing in: ports {} on this machine are all in use. "
              "Free one of them and run `/skills-router:login` again.")
NO_RESULT = f"Sign-in stopped before it finished. {TRY_AGAIN}"
NOT_STARTED = "No sign-in is in progress. Run `/skills-router:login` to sign in."
UNREACHABLE = ("Signed in, but Topogy couldn't be reached. Your library will arrive once Topogy is "
               "reachable; start a new session then.")

# What the browser shows once the sign-in has finished. It never asks for a command; the
# terminal says what to do next.
PAGE_SIGNED_IN = ("Signed in to Topogy{as_email}. Return to Claude Code and start a new session "
                  "to turn on the Topogy Router and get your skills library.")
PAGE_NOT_ENTITLED = ("Signed in{as_email}, but the Topogy Router isn't enabled for you yet. "
                     "Your library will arrive when an admin turns it on.")
PAGE_NOT_SET_UP = "Your organization isn't set up for the Topogy Router yet."
PAGE_UNREACHABLE = ("Signed in, but Topogy couldn't be reached. "
                    "Your library will arrive once Topogy is back.")
PAGE_REFUSED = "Topogy didn't accept this sign-in ({detail}). Return to Claude Code for details."
PAGE_AUTH0_FAILED = "Sign-in didn't finish ({reason}). Return to Claude Code to try again."
PAGE_AUTH0_ERROR = "Sign-in didn't finish: {reason}. Return to Claude Code to try again."
PAGE_DIDNT_FINISH = "Sign-in didn't finish. Return to Claude Code to try again."
PAGE_STATE_MISMATCH = "This sign-in link didn't match. Return to Claude Code and try again."
PAGE_SUPERSEDED = "A newer sign-in replaced this one. Return to Claude Code."

SUCCESS, ATTENTION, ERROR = "success", "attention", "error"
_STATUS_LABELS = {SUCCESS: "Signed in", ATTENTION: "Needs attention", ERROR: "Sign-in failed"}
LOGO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "topogy_logo.svg")

# Self-contained, so it renders when Topogy can't be reached: no fonts, scripts or images
# from the network. Colours follow the Mosaic design system.
_PAGE = """<!doctype html>
<html lang=en>
<meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=color-scheme content="light dark">
<title>Topogy sign-in</title>
<style>
:root{{--bg-base:#FAFAFA;--bg-surface:#FFFFFF;--border:rgba(0,0,0,.08);
--text-primary:#171717;--text-secondary:#525252;--text-tertiary:#737373;
--success:#22C55E;--attention:#FACC15;--error:#EF4444}}
@media (prefers-color-scheme:dark){{:root{{--bg-base:#0E0E0E;--bg-surface:#161616;
--border:rgba(255,255,255,.08);--text-primary:#F5F5F5;--text-secondary:#A3A3A3;
--text-tertiary:#737373;--success:#4ADE80;--attention:#FACC15;--error:#F87171}}}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:16px;
background:var(--bg-base);color:var(--text-primary);
font:400 13px/18px system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}}
.card{{width:100%;max-width:400px;background:var(--bg-surface);border:1px solid var(--border);
border-radius:4px}}
.brand{{display:flex;align-items:center;gap:4px;padding:12px 16px;
border-bottom:1px solid var(--border);font-weight:600}}
.brand svg{{width:16px;height:16px}}
.body{{padding:16px}}
.status{{display:flex;align-items:center;gap:4px;margin:0 0 8px;font-weight:600}}
.mark{{width:8px;height:8px;border-radius:1px;border:1px solid var(--border);flex:none;
background:var(--{status})}}
.copy{{margin:0 0 16px;color:var(--text-secondary);overflow-wrap:anywhere}}
.foot{{margin:0;font-size:12px;line-height:16px;color:var(--text-tertiary)}}
</style>
<main class=card>
<div class=brand>{logo}<span>Topogy</span></div>
<div class=body>
<p class=status><span class=mark></span>{label}</p>
<p class=copy>{text}</p>
<p class=foot>You can close this tab and return to {app}.</p>
</div>
</main>
"""


def asi_url() -> str:
    """TOPOGY_ASI_URL, else under Codex config.json's asi_url (testing against another
    ASI only), else production."""
    env = (os.environ.get("TOPOGY_ASI_URL") or "").strip()
    if env:
        return env
    if harness.UNDER_CODEX:
        return harness.codex_config("asi_url") or DEFAULT_ASI_URL
    return DEFAULT_ASI_URL


def _get_json(url: str) -> tuple[int, dict]:
    return ma._send(urllib.request.Request(
        url, method="GET", headers={"Accept": "application/json", "User-Agent": "topogy-router"}))


def sign_in_config(data_dir: str, asi: str, get_json=_get_json) -> dict | str:
    """The Auth0 domain, client ID and audience to sign in with, or the text to show
    instead. A fresh answer from ASI is saved; when ASI can't be reached or gives an
    unusable answer, the saved one stands in."""
    path = os.path.join(data_dir, SIGN_IN_CONFIG)
    try:
        status, body = get_json(asi.rstrip("/") + SIGN_IN_CONFIG_PATH)
    except Exception:
        status, body = None, {}
    if status == 503 and body.get("detail") == "not_set_up":
        return NOT_SET_UP
    cfg = {key: body.get(key) for key in SIGN_IN_CONFIG_KEYS}
    if status == 200 and all(_text(v) for v in cfg.values()):
        write_private(path, json.dumps(dict(cfg, asi_url=asi)))
        return cfg
    try:
        with open(path) as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        return CANT_REACH
    # Saved from another ASI (a TOPOGY_ASI_URL override) would sign in to the wrong tenant.
    if not isinstance(saved, dict) or saved.get("asi_url") != asi \
            or not all(_text(saved.get(key)) for key in SIGN_IN_CONFIG_KEYS):
        return CANT_REACH
    return {key: saved[key] for key in SIGN_IN_CONFIG_KEYS}


class PortsBusy(str):
    """start's answer when every callback port is taken: PORTS_BUSY's text, typed so the
    Codex sign-in can word it for itself without matching the text."""


def _listen() -> socket.socket | None:
    """A socket listening on the first free callback port, or None if all are taken."""
    for port in CALLBACK_PORTS:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # A previous sign-in's closed connection leaves the port in TIME_WAIT for a while.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            sock.listen(8)
            return sock
        except OSError:
            sock.close()
    return None


def ports_text() -> str:
    ports = [str(p) for p in CALLBACK_PORTS]
    return ", ".join(ports[:-1]) + " and " + ports[-1]


def check_data_dir(data_dir: str) -> str | None:
    """The skills pass ${CLAUDE_PLUGIN_DATA}, which is empty if Claude Code didn't set it."""
    return None if data_dir else NO_DATA_DIR


def _spawn_complete(argv: list[str], fd: int) -> None:
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), *argv],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True, pass_fds=(fd,),
    )


class NoAnswer(TimeoutError):
    """A bounded call gave no answer in time."""


def bounded(fn, timeout: float):
    """`fn`, made to give up after `timeout` seconds by raising NoAnswer; its own errors pass
    through. A server that trickles its answer never trips the socket timeout, so only a
    wall-clock bound holds; the abandoned call runs on in a daemon thread."""
    def call(*args, **kwargs):
        box: dict = {}

        def run():
            try:
                box["answer"] = fn(*args, **kwargs)
            except BaseException as exc:
                box["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(max(timeout, 0))
        if "answer" in box:
            return box["answer"]
        raise box.get("error") or NoAnswer(f"no answer in {timeout:.1f} s")
    return call


def start(data_dir: str, *, open_browser=webbrowser.open, spawn=_spawn_complete,
          get_json=_get_json, fetch_timeout: float | None = None,
          lock_wait: float = SAVE_LOCK_WAIT_S, report_spawn_failure: bool = False) -> str:
    """Starts an attempt and opens the browser. SessionStart, which has a hard time limit,
    bounds the config fetch with `fetch_timeout` and the auth.lock wait with `lock_wait`.
    With `report_spawn_failure`, a listener that can't be spawned rolls the attempt back
    and comes back as the problem, so no link without a listener is left to reuse."""
    asi = asi_url()
    if not asi:
        return NOT_CONFIGURED
    os.makedirs(data_dir, exist_ok=True)
    if fetch_timeout is not None:
        get_json = bounded(get_json, fetch_timeout)
    cfg = sign_in_config(data_dir, asi, get_json)
    if isinstance(cfg, str):
        return cfg
    cfg["asi_url"] = asi
    # Listening before the browser opens: a callback that arrives before `complete` is
    # running waits in the socket's backlog.
    sock = _listen()
    if sock is None:
        return PortsBusy(PORTS_BUSY.format(ports_text()))
    attempt = secrets.token_urlsafe(16)
    try:
        port = sock.getsockname()[1]
        redirect_uri = f"http://127.0.0.1:{port}/callback"
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        url = f"https://{cfg['auth0_domain']}/authorize?" + urllib.parse.urlencode({
            "response_type": "code",
            "client_id": cfg["client_id"],
            "redirect_uri": redirect_uri,
            "audience": cfg["audience"],
            "scope": SCOPES,
            "state": state,
            "code_challenge": _challenge(verifier),
            "code_challenge_method": "S256",
        })
        # Under the lock, so an older attempt's `complete` can't publish its result after
        # this one has cleared the last.
        with ma.locked(data_dir, lock_wait):
            harness.unlink(os.path.join(data_dir, RESULT))
            write_private(os.path.join(data_dir, STARTED),
                           json.dumps({"at": time.time(), "attempt": attempt, "url": url}))
        write_private(os.path.join(data_dir, PENDING), json.dumps(
            dict(cfg, state=state, verifier=verifier, redirect_uri=redirect_uri, attempt=attempt)))
        try:
            spawn(["complete", data_dir, str(port), str(sock.fileno())], sock.fileno())
        except Exception as exc:
            if not report_spawn_failure:
                raise
            _roll_back(data_dir, attempt, lock_wait)
            return SPAWN_FAILED.format(exc)
    finally:
        sock.close()
    try:
        open_browser(url)
    except Exception:
        pass
    return f"Opening your browser to sign in to Topogy. If it didn't open, go to:\n\n{url}"


def _roll_back(data_dir: str, attempt: str, lock_wait: float) -> None:
    """Remove `attempt`'s markers, leaving any newer attempt's in place. Under the lock
    start writes them under."""
    with ma.locked(data_dir, lock_wait):
        for name in (STARTED, PENDING):
            path = os.path.join(data_dir, name)
            try:
                with open(path) as fh:
                    owner = json.load(fh).get("attempt")
            except (OSError, ValueError, AttributeError):
                continue
            if owner == attempt:
                harness.unlink(path)


def current_attempt(data_dir: str, now: float) -> dict | None:
    """The attempt still waiting on the browser, as {"at", "attempt", "url"}, or None once
    it has left a result or its listener has timed out."""
    started = _read_started(os.path.join(data_dir, STARTED))
    if (started is None or not _text(started.get("url")) or not _text(started.get("attempt"))
            or os.path.exists(os.path.join(data_dir, RESULT))
            or now - started["at"] >= LOGIN_TIMEOUT_S):
        return None
    return {key: started[key] for key in ("at", "attempt", "url")}


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def complete(data_dir: str, port: int, *, sock: socket.socket | None = None, post_form=ma._post_form,
             post_json=ma._post_json, now=time.time) -> None:
    """Runs detached: waits for the browser's callback, saves the sign-in, and leaves the
    text to show the developer in RESULT, unless a newer attempt or a logout replaced it."""
    path = os.path.join(data_dir, PENDING)
    try:
        # The verifier stays on disk no longer than it takes this process to read it.
        try:
            with open(path) as fh:
                pending = json.load(fh)
        finally:
            harness.unlink(path)
    except Exception as exc:
        write_private(os.path.join(data_dir, RESULT),
                       json.dumps({"message": f"Sign-in failed: {exc!r}. {TRY_AGAIN}"}))
        return
    attempt = pending.get("attempt")
    try:
        message = _complete(data_dir, port, sock, pending, post_form, post_json, now)
    except _Superseded:
        return
    except Exception as exc:
        message = f"Sign-in failed: {exc!r}. {TRY_AGAIN}"
    with ma.locked(data_dir, SAVE_LOCK_WAIT_S):
        if _current(data_dir, attempt):
            write_private(os.path.join(data_dir, RESULT), json.dumps({"message": message}))


class _Superseded(Exception):
    """A newer attempt or a logout replaced this attempt."""


def _current(data_dir: str, attempt) -> bool:
    started = _read_started(os.path.join(data_dir, STARTED))
    return started is not None and started.get("attempt") == attempt


def _complete(data_dir, port, sock, pending, post_form, post_json, now) -> str:
    deadline = now() + LOGIN_TIMEOUT_S
    return _await_callback(sock, port, pending["state"], deadline, now, lambda code: _finish(
        data_dir, pending, code, post_form, post_json, now))


def _finish(data_dir, pending, code, post_form, post_json, now) -> tuple[str, str, str]:
    """Trades the code for the sign-in and saves it. Returns the terminal text, and the
    status and text of the browser's page."""
    attempt = pending.get("attempt")
    try:
        status, body = post_form(f"https://{pending['auth0_domain']}/oauth/token", {
            "grant_type": "authorization_code",
            "client_id": pending["client_id"],
            "code": code,
            "code_verifier": pending["verifier"],
            "redirect_uri": pending["redirect_uri"],
        })
    except Exception:
        return (f"Couldn't reach Auth0 to finish signing in. {TRY_AGAIN}",
                ERROR, PAGE_AUTH0_FAILED.format(reason="couldn't reach Auth0"))
    access_token, refresh_token = body.get("access_token"), body.get("refresh_token")
    if status != 200 or not _text(access_token) or not _text(refresh_token):
        reason = body.get("error_description") or body.get("error") or f"HTTP {status}"
        return (f"Auth0 didn't complete the sign-in ({reason}). {TRY_AGAIN}",
                ERROR, PAGE_AUTH0_FAILED.format(reason=reason))

    auth = {
        "refresh_token": refresh_token,
        "signed_in_at": now(),
        "auth0_domain": pending["auth0_domain"],
        "client_id": pending["client_id"],
        "audience": pending["audience"],
        "asi_url": pending["asi_url"],
    }
    email = _id_token_email(body.get("id_token"))
    as_email = f" as {email}" if email else ""
    if email:
        auth["email"] = email
    try:
        granted = ma.exchange(pending["asi_url"], access_token, post_json)
    except ma.NotEntitled:
        _save(data_dir, attempt, auth, "not_entitled")
        return NOT_ENTITLED, ATTENTION, PAGE_NOT_ENTITLED.format(as_email=as_email)
    except ma.NotSetUp:
        return NOT_SET_UP, ATTENTION, PAGE_NOT_SET_UP
    except ma.Refused as exc:
        return (f"Topogy didn't accept your sign-in ({exc.detail}).",
                ERROR, PAGE_REFUSED.format(detail=exc.detail))
    except ma.Unreachable:
        # Auth0 succeeded, so the helper can finish the job once Topogy is back.
        _save(data_dir, attempt, auth, None)
        return UNREACHABLE, ATTENTION, PAGE_UNREACHABLE
    auth.update(ma.org_fields(granted))
    ma.save_assignments(auth, granted)
    auth["marketplace_token"] = granted["token"]
    # From the local receipt time, never the token's exp: the laptop's clock may be off.
    auth["marketplace_token_valid_until"] = now() + granted["expires_in"]
    _save(data_dir, attempt, auth, None)
    return SIGNED_IN.format(as_email=as_email), SUCCESS, PAGE_SIGNED_IN.format(as_email=as_email)


def _id_token_email(id_token) -> str | None:
    """The email claim, for display only. Not signature-checked: the token came straight from
    Auth0's token endpoint over TLS."""
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        email = claims.get("email")
    except Exception:
        return None
    return email if _text(email) else None


def _page(status: str, text: str) -> bytes:
    app = "Claude Code"
    if harness.UNDER_CODEX:
        app = "Codex"
        text = text.replace("Claude Code", app)
    return _PAGE.format(status=status, label=_STATUS_LABELS[status], text=html.escape(text),
                        logo=_logo(), app=app).encode()


@functools.cache
def _logo() -> str:
    """The Topogy mark as inline SVG, or nothing: a missing logo mustn't stop the page."""
    try:
        with open(LOGO) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _await_callback(sock, port, state, deadline, now, finish) -> str:
    """The text to show the developer, from the one callback this listener accepts. A
    callback with a code runs `finish` before the browser gets its reply, so the page
    shows the sign-in's real outcome. Other paths (a browser's favicon request) get a 404
    and don't count."""
    outcome: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_S

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self._send(404, "text/plain; charset=utf-8", b"Not found.")
                return
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            if "error" in query or "error_description" in query:
                reason = query.get("error_description") or query.get("error")
                outcome["message"] = f"Sign-in didn't finish: {reason}. {TRY_AGAIN}"
                self._reply(200, ERROR, PAGE_AUTH0_ERROR.format(reason=reason))
            elif not secrets.compare_digest(query.get("state", ""), state):
                outcome["message"] = f"The sign-in response didn't match this sign-in. {TRY_AGAIN}"
                self._reply(400, ERROR, PAGE_STATE_MISMATCH)
            elif not query.get("code"):
                outcome["message"] = f"Auth0 sent no authorization code. {TRY_AGAIN}"
                self._reply(200, ERROR, PAGE_DIDNT_FINISH)
            else:
                # The outcome is recorded before replying, so a browser that has gone away
                # doesn't lose the result.
                try:
                    outcome["message"], status, text = finish(query["code"])
                except _Superseded as exc:
                    outcome["raise"] = exc
                    status, text = ATTENTION, PAGE_SUPERSEDED
                except Exception as exc:
                    outcome["raise"] = exc
                    status, text = ERROR, PAGE_DIDNT_FINISH
                self._reply(200, status, text)

        def _reply(self, code, status, text):
            self._send(code, "text/html; charset=utf-8", _page(status, text))

        def _send(self, code, content_type, body):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), Handler, bind_and_activate=sock is None)
    if sock is not None:
        server.socket.close()
        server.socket = sock
    try:
        while not outcome:
            remaining = deadline - now()
            if remaining <= 0:
                return f"Sign-in timed out before the browser step finished. {TRY_AGAIN}"
            server.timeout = remaining
            server.handle_request()
    finally:
        server.server_close()
    if "raise" in outcome:
        raise outcome["raise"]
    return outcome["message"]


def _save(data_dir: str, attempt, auth: dict, status: str | None) -> None:
    # Under the helper's lock, so a helper run that's mid-refresh sees the new sign-in
    # and leaves it be. A fresh sign-in wins even if the lock can't be had.
    with ma.locked(data_dir, SAVE_LOCK_WAIT_S):
        if not _current(data_dir, attempt):
            raise _Superseded()
        ma.write_auth(data_dir, auth)
        ma.set_status(data_dir, status)
        harness.unlink(os.path.join(data_dir, ma.BACKOFF))
    _reset_access()


def wait(data_dir: str, *, timeout: float = WAIT_S, now=time.time) -> str:
    path = os.path.join(data_dir, RESULT)
    started_path = os.path.join(data_dir, STARTED)
    deadline = time.monotonic() + timeout
    while True:
        try:
            with open(path) as fh:
                message = json.load(fh)["message"]
        except (OSError, ValueError, KeyError, TypeError):
            message = None
        if message is not None:
            harness.unlink(path)
            harness.unlink(started_path)
            return message
        started = _read_started(started_path)
        if started is None:
            return NOT_STARTED
        # `complete` always leaves a result unless it died, so don't wait on it forever.
        if now() - started["at"] > LOGIN_TIMEOUT_S + RESULT_MARGIN_S:
            harness.unlink(started_path)
            return NO_RESULT
        if time.monotonic() >= deadline:
            return STILL_WAITING
        time.sleep(WAIT_POLL_S)


def _read_started(path: str) -> dict | None:
    try:
        with open(path) as fh:
            started = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(started, dict) or isinstance(started.get("at"), bool) \
            or not isinstance(started.get("at"), (int, float)):
        return None
    return started


def logout(data_dir: str) -> str:
    """Forgets the sign-in. Claude Code's settings files are the admin's, so they stay."""
    was_signed_in = os.path.exists(os.path.join(data_dir, ma.AUTH))
    # Under the helper's lock so a helper run can't write the sign-in back; signing out
    # goes ahead without it rather than leave the developer signed in. Removing STARTED
    # cancels a sign-in still waiting on the browser.
    with ma.locked(data_dir, SAVE_LOCK_WAIT_S):
        for name in (ma.AUTH, ma.STATUS, ma.BACKOFF, ma.NOTICES, RESULT, STARTED):
            harness.unlink(os.path.join(data_dir, name))
    _reset_access()
    if not was_signed_in:
        return "You weren't signed in to Topogy."
    return ("Signed out of Topogy. Your skills library stops updating until you run "
            "`/skills-router:login` again.")


def _reset_access() -> None:
    """The router's cached on/off answer belongs to the previous sign-in, so the next
    session asks again. It lives in the router state dir, not the engine's data dir."""
    try:
        import access
        import lib
        harness.unlink(os.path.join(lib.STATE_DIR, access.CACHE))
    except Exception:
        pass


def write_private(path: str, text: str) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        harness.unlink(tmp)
        raise


def _text(value) -> bool:
    return isinstance(value, str) and bool(value)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: topogy_login.py start|wait|logout <data_dir>")
        return 0
    command, data_dir = argv[0], argv[1]
    problem = check_data_dir(data_dir)
    if command == "complete":
        if problem is None and len(argv) == 4:
            complete(data_dir, int(argv[2]), sock=socket.socket(fileno=int(argv[3])))
        return 0
    if problem is not None:
        print(problem)
        return 0
    try:
        run = {"start": start, "wait": wait, "logout": logout}[command]
        print(run(data_dir))
    except Exception as exc:
        print(f"Sign-in command failed: {exc!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
