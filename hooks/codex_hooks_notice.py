"""Codex: tell the developer, once per install, that the router's hooks await approval.

The model drops the MCP server's re-approval instruction in a chat whose hooks are blocked,
so the server also tells the developer directly: an MCP elicitation the Codex app shows as
a dialog, or, from a client without elicitation, a page opened in the browser.
"""
import html
import os
import pathlib
import re

CLAIM_PREFIX = "hooks-notice-"
PAGE = "hooks-approval.html"
CLOSE = " Choose any option to close this."

# Codex writes these forms; a trailing comment or a literal ('…') string reads the same.
_SECTION = re.compile(r"""^\[\s*hooks\.state\.(["'])skills-router@[^"']*:session_start:[^"']*\1\s*\]\s*(#.*)?$""")
_CONTENT_HASH = re.compile(r"""^trusted_content_hash\s*=\s*(["'])([^"']*)\1\s*(#.*)?$""")


def trusted(codex_home: str, bundle: str) -> bool:
    """Whether Codex's config holds a trust for this install's SessionStart hook. A trust
    lands as soon as the developer approves, before any hook of the install has run."""
    try:
        with open(os.path.join(codex_home, "config.toml")) as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    inside = False
    for line in lines:
        line = line.strip()
        if line.startswith("["):
            inside = bool(_SECTION.match(line))
            continue
        m = _CONTENT_HASH.match(line) if inside else None
        if m and m.group(2) == bundle:
            return True
    return False


def claim(state_dir: str, bundle: str) -> bool:
    """True for exactly one caller per install, however many servers start together.
    Claims of other installs are removed."""
    short = bundle.split(":", 1)[-1][:12]
    name = f"{CLAIM_PREFIX}{short}"
    try:
        os.makedirs(state_dir, exist_ok=True)
        fd = os.open(os.path.join(state_dir, name), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd)
    except OSError:
        return False
    try:
        for other in os.listdir(state_dir):
            if other.startswith(CLAIM_PREFIX) and other != name:
                os.remove(os.path.join(state_dir, other))
    except OSError:
        pass
    return True


def elicitation(sentence: str) -> dict:
    """The elicitation/create params: a form with nothing to fill in, so any answer closes it."""
    return {"mode": "form", "message": sentence + CLOSE,
            "requestedSchema": {"type": "object", "properties": {}}}


def write_page(state_dir: str, sentence: str) -> str:
    text = html.escape(sentence)
    page = ("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<title>Topogy Router</title></head>\n"
            "<body style=\"font-family: system-ui, sans-serif; max-width: 40rem; margin: 4rem auto; "
            "line-height: 1.5\">\n<h1>Topogy Router</h1>\n"
            f"<p>{text}</p>\n</body></html>\n")
    path = os.path.join(state_dir, PAGE)
    with open(path, "w") as fh:
        fh.write(page)
    return path


def open_page(state_dir: str, sentence: str) -> bool:
    """Write the page and open it in the browser. Never raises."""
    try:
        import codex_signin  # lazily: its imports don't load everywhere the server runs

        path = write_page(state_dir, sentence)
        return codex_signin.open_detached(pathlib.Path(path).as_uri())
    except Exception:
        return False
