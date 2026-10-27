"""SessionStart's sign-in block for the engine installed from the topogy-router marketplace.

It copies the headers helper into the engine's data dir and picks at most one sign-in
notice to show. It reads local files only and never touches the network.
"""
from __future__ import annotations

import json
import math
import os
import time

import marketplace_auth as ma

SIGN_IN_LIFETIME_S = 30 * 86400
WARN_WINDOW_S = 3 * 86400

NOT_SIGNED_IN = ("You're not signed in to Topogy, so your skills library isn't installed and the "
                 "Topogy Router is off. Type `/skills-router:login` to sign in (it opens your "
                 "browser), then start a new session.")
EXPIRED = ("Your Topogy sign-in has expired, so the Topogy Router is off and your skills library "
           "isn't updating. Type `/skills-router:login` to sign in again (it opens your browser), "
           "then start a new session.")
NOT_ENTITLED = ("The Topogy Router isn't enabled for you yet. "
                "Your library will arrive when an admin turns it on.")
EXPIRED_NOT_ENTITLED = ("Your Topogy sign-in has expired. If an admin has since turned the "
                        "Topogy Router on for you, run `/skills-router:login`.")
WARNING = "Your Topogy sign-in expires in {n} days. Run `/skills-router:login` to renew."
REFUSED = ("Topogy didn't accept your sign-in ({detail}), so the Topogy Router is off. "
           "Type `/skills-router:login` to sign in again, then start a new session.")
# The login skill has disable-model-invocation, so Claude can only relay the command.
TELL_DEVELOPER = ("The developer has to type `/skills-router:login` themselves; you can't run it. "
                  "In your first reply, before anything else, tell them in one sentence to type "
                  "`/skills-router:login`, finish signing in in the browser, and then start a new "
                  "session. Then carry on with their request.")

# How many sessions each status remembers having shown its notice in.
SESSIONS_KEPT = 20

HELPER_NAME = "marketplace-auth"
ENGINE_DATA_ID = "skills-router-topogy-router"


def self_hosted_data_dir() -> str | None:
    data_dir = os.environ.get("CLAUDE_PLUGIN_DATA")
    if data_dir and os.path.basename(os.path.normpath(data_dir)) == ENGINE_DATA_ID:
        return data_dir
    return None


def install_helper(plugin_root: str, data_dir: str) -> None:
    """Copies the helper on every session so it follows engine updates. The rename keeps a
    concurrent helper run from executing a half-written file."""
    tmp = os.path.join(data_dir, f"{HELPER_NAME}.{os.getpid()}.tmp")
    try:
        os.makedirs(data_dir, exist_ok=True)
        with open(os.path.join(plugin_root, "hooks", "marketplace_auth.py"), "rb") as src:
            content = src.read()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
        with os.fdopen(fd, "wb") as dst:
            dst.write(content)
        os.chmod(tmp, 0o755)
        os.replace(tmp, os.path.join(data_dir, HELPER_NAME))
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def notice(data_dir: str, *, now: float, session_id: str,
           source: str | None) -> tuple[str, str] | None:
    """The notice as (text for the developer, text for Claude's context), or None."""
    shown = _read_notices(data_dir)
    status = ma.get_status(data_dir)
    # Shown once while the status lasts; a new status, or a new lapse, shows it again.
    for once in ("not_entitled", "expired_not_entitled"):
        if status != once:
            shown.pop(once, None)
    today = time.strftime("%Y-%m-%d", time.localtime(now))

    # /clear gets a new session ID, so the ID alone would repeat these notices.
    continuing = source in ("clear", "compact")

    text = None
    tell_claude = False
    if status and status.startswith("refused:"):
        # A status owns the session: once shown, no lower-precedence notice stands in for it.
        if not continuing and _first_in_session(shown, "refused_sessions", session_id):
            text = REFUSED.format(detail=status[len("refused:"):])
            tell_claude = True
    elif status == "expired":
        if not continuing and _first_in_session(shown, "expired_sessions", session_id):
            text = EXPIRED
            tell_claude = True
    elif status == "expired_not_entitled" and not shown.get("expired_not_entitled"):
        shown["expired_not_entitled"] = True
        text = EXPIRED_NOT_ENTITLED
    elif status == "not_entitled" and not shown.get("not_entitled"):
        shown["not_entitled"] = True
        text = NOT_ENTITLED
    elif status not in ("not_entitled", "expired_not_entitled"):
        auth = ma.read_auth(data_dir)
        if not ma._usable(auth):
            if not continuing and _first_in_session(shown, "not_signed_in_sessions", session_id):
                text = NOT_SIGNED_IN
                tell_claude = True
        else:
            remaining = _remaining(auth, now)
            # Past the lifetime the helper's expired status drives the notice, not a warning.
            if (remaining is not None and 0 < remaining <= WARN_WINDOW_S
                    and shown.get("warned_day") != today):
                shown["warned_day"] = today
                text = WARNING.format(n=math.ceil(remaining / 86400))
    _write_notices(data_dir, shown)
    if text is None:
        return None
    return text, (f"{text} {TELL_DEVELOPER}" if tell_claude else text)


def _first_in_session(shown: dict, key: str, session_id: str) -> bool:
    """Whether this status's notice is new to the session, recording it if so. Each
    status keeps a list, so resuming an earlier session doesn't show it again."""
    sessions = shown.get(key)
    if not isinstance(sessions, list):
        sessions = []
    if session_id in sessions:
        return False
    shown[key] = (sessions + [session_id])[-SESSIONS_KEPT:]
    return True


def _remaining(auth: dict, now: float) -> float | None:
    signed_in_at = auth.get("signed_in_at")
    if isinstance(signed_in_at, bool) or not isinstance(signed_in_at, (int, float)):
        return None
    return signed_in_at + SIGN_IN_LIFETIME_S - now


def _read_notices(data_dir: str) -> dict:
    try:
        with open(os.path.join(data_dir, ma.NOTICES)) as fh:
            shown = json.load(fh)
    except (OSError, ValueError):
        return {}
    return shown if isinstance(shown, dict) else {}


def _write_notices(data_dir: str, shown: dict) -> None:
    path = os.path.join(data_dir, ma.NOTICES)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(data_dir, exist_ok=True)
        with open(tmp, "w") as fh:
            json.dump(shown, fh)
        os.replace(tmp, path)
    except OSError:
        pass
