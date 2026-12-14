"""The Codex-only account tools on the router's MCP server: check_access, sign_in, sign_out.

Under Claude Code these are the login, check-access and logout skills, which run
topogy_login.py through the model's shell. Codex can't run them: its command sandbox
blocks the sign-in's 127.0.0.1 callback listener and it doesn't expand the plugin path.
The MCP server runs as Codex's own child process, outside that sandbox, so it offers them
as tools. Each reuses the existing sign-in, logout and access code, returns one plain
sentence for the model to relay, and never raises.
"""
from __future__ import annotations

import os
import time

import access
import codex_signin as cs
import harness
import marketplace_auth as ma
import topogy_login as tl

# The tool waits about this long for Topogy's answer; a slower check finishes in the
# background and lands for a later session.
CHECK_TIMEOUT_S = 10
SIGN_IN_TIMEOUT_S = 10

ON = "Topogy Router is on for you{who}."
ON_NOW = "Topogy Router is now on for you{who}. Start a new chat to use it."
NEW_CHAT = "Start a new chat for the change to take effect."
NOT_SIGNED_IN_OFF = "Topogy Router is off because you're not signed in to Topogy. Ask me to sign you in."
EXPIRED_OFF = "Topogy Router is off because your Topogy sign-in has expired. Ask me to sign you in again."
REFUSED_OFF = ("Topogy Router is off because Topogy didn't accept your sign-in ({detail}). "
               "Ask me to sign you in again.")
REFUSED_NO_DETAIL_OFF = "Topogy Router is off because Topogy didn't accept your sign-in. Ask me to sign you in again."
NOT_ENTITLED_OFF = ("Topogy Router is off because your organization hasn't turned it on for you. "
                    "Ask a Topogy admin to turn it on.")
NOT_SET_UP_OFF = "Topogy Router is off because your organization isn't serving a skills library from Topogy yet."
UNREACHABLE = "Couldn't reach Topogy, so the Topogy Router stays {state}, as Topogy last answered. Try again in a moment."
NOT_CHECKED = ("Couldn't check your Topogy access right now, so the Topogy Router stays {state}, "
               "as Topogy last answered. Try again in a moment.")
NO_DATA_DIR = "Couldn't check: the Topogy Router has no data directory on this machine, so there's no sign-in to check."

SIGNED_OUT = "Signed out of Topogy, so the Topogy Router is off. Your next chat will offer sign-in again."
WERE_NOT_SIGNED_IN = "You weren't signed in to Topogy. Your next chat will offer sign-in."

ALREADY_SIGNED_IN = ("You're already signed in to Topogy{as_email}. To switch accounts, ask me to "
                     "sign you out first.")
OPENED = ("Opened your browser to sign in to Topogy. If it didn't open, go to: {url} — finish "
          "in your browser, then start a new chat.")
START_BUSY = "Another sign-in to Topogy is starting. Try again in a moment."
NO_SIGN_IN_DIR = "Can't sign in: the Topogy Router has no data directory on this machine."

_ONLY_ON_REQUEST = ("Call this only when the developer asks, for example \"{example}\"; never call "
                    "it on your own. Relay the reply to the developer as given.")
# "router: off" / "router: on" read like signing out or in, but the prompt hook handles
# them without touching the sign-in.
_NOT_ROUTER_ON_OFF = ("Not for \"router: off\" or \"router: on\": those only pause or resume the "
                      "router's gates for this chat, and the router handles them itself.")

_DESCRIPTIONS = {
    "check_access": ("Re-check with Topogy now whether the Topogy Router is on for the developer, "
                     "instead of using the cached answer. " +
                     _ONLY_ON_REQUEST.format(example="Re-check my Topogy access")),
    "sign_in": ("Sign the developer in to Topogy, which turns on the Topogy Router: opens their "
                "browser and returns a sign-in link to relay with the link exactly as given. " +
                _ONLY_ON_REQUEST.format(example="Sign me in to Topogy") + " " + _NOT_ROUTER_ON_OFF),
    "sign_out": ("Sign the developer out of Topogy on this machine, for example to switch accounts. "
                 "This turns the Topogy Router off. " +
                 _ONLY_ON_REQUEST.format(example="Sign me out of Topogy") + " " + _NOT_ROUTER_ON_OFF),
}
NAMES = tuple(_DESCRIPTIONS)


def tool_defs() -> list[dict]:
    return [{"name": name, "description": text, "inputSchema": {"type": "object", "properties": {}}}
            for name, text in _DESCRIPTIONS.items()]


# Seams for tests: the listener's process and the browser.
_start = tl.start
_open_browser = cs.open_detached


def call(name: str, state_dir: str, data_dir: str | None) -> str:
    if name == "check_access":
        return check_access(state_dir, data_dir)
    if name == "sign_out":
        return sign_out(state_dir, data_dir)
    return sign_in(data_dir, start=_start, open_browser=_open_browser)


def check_access(state_dir: str, data_dir: str | None) -> str:
    """Ask Topogy now, whatever the cache says, and describe the answer. Only a definite
    answer replaces the cached one: Topogy being unreachable keeps the last."""
    try:
        before = access.enabled(state_dir)
        if not data_dir:
            return NO_DATA_DIR
        try:
            answer = tl.bounded(access.check_now, CHECK_TIMEOUT_S)(state_dir, data_dir)
        except tl.NoAnswer:
            answer = None
        if answer is None:
            return NOT_CHECKED.format(state=_word(access.enabled(state_dir)))
        return _describe(answer, before, data_dir)
    except Exception as exc:
        return f"Couldn't check your Topogy access ({exc!r})."


def _word(on: bool) -> str:
    return "on" if on else "off"


def _describe(answer: dict, before: bool, data_dir: str) -> str:
    kind, on = answer.get("outcome"), answer["enabled"]
    if kind in (ma.GRANTED, ma.CACHED):
        who = _as_email(data_dir)
        return ON.format(who=who) if before else ON_NOW.format(who=who)
    if answer.get("failed") or kind in (ma.BUSY, ma.SUPERSEDED, access.ERROR):
        text = UNREACHABLE if kind == ma.UNREACHABLE else NOT_CHECKED
        return text.format(state=_word(on))
    text = {
        ma.NOT_SIGNED_IN: NOT_SIGNED_IN_OFF,
        ma.EXPIRED: EXPIRED_OFF,
        ma.REFUSED: (REFUSED_OFF.format(detail=answer["detail"]) if answer.get("detail")
                     else REFUSED_NO_DETAIL_OFF),
        ma.NOT_ENTITLED: NOT_ENTITLED_OFF,
        ma.NOT_SET_UP: NOT_SET_UP_OFF,
    }.get(kind, NOT_CHECKED.format(state=_word(on)))
    # The hooks read the cache at SessionStart, so a session that started on keeps going.
    return f"{text} {NEW_CHAT}" if before else text


def _as_email(data_dir: str) -> str:
    email = (ma.read_auth(data_dir) or {}).get("email")
    return f" as {email}" if isinstance(email, str) and email else ""


def sign_out(state_dir: str, data_dir: str | None) -> str:
    """topogy_login.logout, plus Codex's browser-once record so the next sign-in opens the
    browser again. The synced library stays: the access answer is what turns the router off."""
    try:
        if not data_dir:
            harness.unlink(os.path.join(state_dir, access.CACHE))
            return WERE_NOT_SIGNED_IN
        was_signed_in = os.path.exists(os.path.join(data_dir, ma.AUTH))
        tl.logout(data_dir)
        for path in (os.path.join(state_dir, access.CACHE), os.path.join(data_dir, cs.BROWSER_OPENED)):
            harness.unlink(path)
        return SIGNED_OUT if was_signed_in else WERE_NOT_SIGNED_IN
    except Exception as exc:
        return f"Couldn't sign out of Topogy ({exc!r})."


def sign_in(data_dir: str | None, *, start=tl.start, open_browser=cs.open_detached) -> str:
    """Say who is signed in, or start a sign-in (or reuse the live one) and open the browser,
    since the developer asked, whatever browser-once has already done for this need."""
    try:
        if not data_dir:
            return NO_SIGN_IN_DIR
        needed, need, status = cs.needs_sign_in(data_dir)
        if need == "not_signed_in":
            ma.clear_stale_status(data_dir)  # left by a sign-in whose auth.json was deleted
        if not needed:
            text = ALREADY_SIGNED_IN.format(as_email=_as_email(data_dir))
            if status == ma.STATUS_NOT_ENTITLED:
                text = f"{text} {cs.NOT_ENTITLED}"
            return text
        attempt, problem, reason = cs.start_or_reuse(
            data_dir, need, now=time.time(), deadline=time.monotonic() + SIGN_IN_TIMEOUT_S,
            start=start, force_browser=True, open_browser=open_browser)
        if attempt is None:
            return cs.codex_problem(problem) if problem else START_BUSY
        text = OPENED.format(url=attempt["url"])
        return f"{reason} {text}" if reason else text
    except Exception as exc:
        return f"Couldn't start signing in to Topogy ({exc!r})."
