"""Which agent harness the engine is running under, and the paths that follow from it.

Kept free of any `lib` import so SessionStart can use it before `lib` has resolved
the library. Codex runs this plugin from its own plugin cache, so an install path
under CODEX_HOME marks a Codex run. Codex starts the MCP server with a cleared
environment, without CODEX_HOME, so the Codex-only MCP config sets CODEX_MCP_MARKER
instead. SKILLS_ROUTER_HARNESS overrides the reported harness.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat

PLUGIN_ROOT = os.environ.get(
    "CLAUDE_PLUGIN_ROOT",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
)


CODEX_MCP_MARKER = "SKILLS_ROUTER_CODEX_MCP"
_MARKED = os.environ.get(CODEX_MCP_MARKER) == "1"


def _home_above_cache() -> str | None:
    """The Codex home above <home>/plugins/cache/<marketplace>/<plugin>/<version>."""
    parts = os.path.realpath(PLUGIN_ROOT).split(os.sep)
    if len(parts) > 5 and parts[-5:-3] == ["plugins", "cache"]:
        return os.sep.join(parts[:-5])
    return None


def codex_home() -> str:
    """Codex's config dir: CODEX_HOME when set; for the marked MCP server, the home its
    install path sits under; else ~/.codex. Only the marker may derive the home, since
    Claude's plugin cache has the same layout."""
    return (os.environ.get("CODEX_HOME") or (_MARKED and _home_above_cache())
            or os.path.expanduser("~/.codex"))


def _under(path: str, parent: str) -> bool:
    path, parent = os.path.realpath(path), os.path.realpath(parent)
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


UNDER_CODEX = _MARKED or _under(PLUGIN_ROOT, codex_home())


def harness_override() -> str | None:
    """The harness named by SKILLS_ROUTER_HARNESS, lower-cased, or None."""
    return (os.environ.get("SKILLS_ROUTER_HARNESS") or "").lower() or None


def _install_parts() -> list[str]:
    """[marketplace, plugin, version] when the plugin runs from Codex's plugin cache."""
    cache = os.path.join(os.path.realpath(codex_home()), "plugins", "cache")
    if not UNDER_CODEX or not _under(PLUGIN_ROOT, cache):
        return []
    parts = os.path.relpath(os.path.realpath(PLUGIN_ROOT), cache).split(os.sep)
    return parts if len(parts) >= 3 else []


def plugin_data_dir() -> str | None:
    """Where the sign-in lives. Claude Code sets CLAUDE_PLUGIN_DATA for every plugin hook
    and MCP server. Codex sets it for hooks only, so the MCP server derives the dir Codex
    uses for the plugin from where it is installed."""
    data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if data:
        return data
    parts = _install_parts()
    if not parts:
        return None
    return os.path.join(codex_home(), "plugins", "data", f"{parts[1]}-{parts[0]}")


def plugin_version() -> str:
    try:
        with open(os.path.join(PLUGIN_ROOT, ".claude-plugin", "plugin.json")) as fh:
            return json.load(fh).get("version", "0")
    except (OSError, ValueError):
        return "0"


def manifest_version(root: str) -> str:
    """The `version` in a plugin's manifest under `root`, or "" when it names none."""
    data = read_json(os.path.join(root, ".claude-plugin", "plugin.json"))
    return str(data.get("version") or "") if isinstance(data, dict) else ""


# Small file helpers shared by the hooks, here because this module imports nothing local.
def unlink(path: str) -> None:
    """Remove a file if it is there."""
    try:
        os.unlink(path)
    except OSError:
        pass


def read_json(path: str):
    """`path` parsed as JSON, or None when it's missing or not JSON."""
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def write_json(path: str, obj) -> None:
    """Replace `path` with `obj` as JSON in one step, so no reader sees half a file."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def number(value) -> float:
    """A JSON number as a float; anything else, a bool included, as 0."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def codex_state_dir() -> str:
    """Where Codex-run hooks and the MCP server keep state. The single definition: lib's
    STATE_DIR uses it too, and SessionStart and the sign-in need it without importing lib."""
    return (os.environ.get("SKILLS_ROUTER_STATE_DIR") or os.environ.get("EVAL_SKILLS_ROUTER_STATE_DIR")
            or os.path.join(codex_home(), "skills-router"))


def codex_config(key: str) -> str | None:
    """A string setting from the Codex state dir's config.json, or None when the file,
    the key or a usable value is missing. Codex hooks get none of the developer's shell
    env, so this file stands in for it (testing against another ASI only)."""
    try:
        with open(os.path.join(codex_state_dir(), "config.json")) as fh:
            value = json.load(fh).get(key)
    except (OSError, ValueError, AttributeError):
        return None
    return (value.strip() or None) if isinstance(value, str) else None


_HOOKS_RAN = "hooks-ran.json"
# Codex leaves these out of a plugin's fingerprint: Python writes them as the hooks run.
_UNHASHED_NAMES = ("__pycache__", ".venv")
_UNHASHED_SUFFIXES = (".pyc", ".egg-info")


def bundle_fingerprint(root: str = PLUGIN_ROOT) -> str:
    """The installed bundle's fingerprint, computed as Codex computes the one it trusts
    hooks by, so any change that sends the hooks back for approval changes it, a
    same-version reinstall's `.git` included. Raises OSError for a tree that can't be read
    whole: an unsupported entry (a symlink among them) or a file changing mid-read."""
    digest = hashlib.sha256(b"codex-plugin-bundle-v1")
    pending = [root]
    while pending:
        path = pending.pop()
        rel = os.path.relpath(path, root)
        rel = "" if rel == os.curdir else rel
        name = os.path.basename(rel)
        if name in _UNHASHED_NAMES or name.endswith(_UNHASHED_SUFFIXES):
            continue
        encoded = os.fsencode(rel)
        digest.update(len(encoded).to_bytes(8, "little"))
        digest.update(encoded)
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            digest.update(b"directory")
            pending.extend(os.path.join(path, entry) for entry in sorted(os.listdir(path), reverse=True))
        elif stat.S_ISREG(info.st_mode):
            digest.update(b"file")
            digest.update(info.st_size.to_bytes(8, "little"))
            read = 0
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(min(65536, info.st_size + 1 - read))
                    if not chunk:
                        break
                    read += len(chunk)
                    digest.update(chunk)
            if read != info.st_size:
                raise OSError(f"plugin file changed while fingerprinting: {path}")
        else:
            raise OSError(f"unsupported plugin entry: {path}")
    return f"sha256:{digest.hexdigest()}"


def current_bundle() -> str | None:
    """This install's fingerprint, or None when the tree can't be fingerprinted."""
    try:
        return bundle_fingerprint()
    except OSError:
        return None


# The desktop app shows no hook systemMessage, and hides a relay sent as its own message
# once the answer is done, so notices open the final answer instead. The instruction leads
# and the notices are quoted, so the model relays only the notices.
_RELAY_FIRST = "Start your final answer to the developer's first message with "
# A resumed chat's first message is long past; the notice may still be new.
_RELAY_NEXT = "Start your next final answer to the developer with "
_NO_SIGN_IN = " Do not try to sign in for the developer."


def relay(notices: list, *, sign_in: bool = False, resume: bool = False) -> str:
    """Codex: one instruction telling the model to open its answer with `notices`, in order."""
    what = "this sentence" if len(notices) == 1 else "these sentences, in this order"
    quoted = " ".join(f'"{n}"' for n in notices)
    return (f"{_RELAY_NEXT if resume else _RELAY_FIRST}{what}, word for word, with any link "
            f"exactly as given: {quoted}{_NO_SIGN_IN if sign_in else ''}")


def hooks_active(bundle: str | None) -> str:
    """The note Codex SessionStart puts first in the model's context. The MCP server can't
    know in time whether the hooks ran, so its instruction asks the model to check for this
    note. It names the install, so a chat resumed after an update or reinstall, which still
    holds the previous install's note, doesn't pass for the new hooks having run."""
    short = bundle.split(":", 1)[-1][:12] if bundle else "unverified"
    return f"Topogy Router hooks active: {short}."


def record_hooks_ran(state_dir: str, version: str, bundle: str | None) -> None:
    """Note that this install's hooks ran. Codex runs none of a changed plugin's hooks until
    the developer trusts them again, so this record going stale is how the MCP server knows
    they are waiting. Never raises."""
    try:
        os.makedirs(state_dir, exist_ok=True)
        write_json(os.path.join(state_dir, _HOOKS_RAN), {"version": version, "bundle_sha256": bundle})
    except OSError:
        pass


def hooks_locked(state_dir: str, version: str, bundle: str | None) -> str | None:
    """Whether this install's hooks look to be waiting for approval: "unverified" when the
    install can't be fingerprinted, "never" when no hooks have ever run, "updated" when the
    last to run were another install's, None when this install's have run. The record proves
    SessionStart ran for this bundle, not that every hook is trusted now."""
    if not bundle:
        return "unverified"
    try:
        with open(os.path.join(state_dir, _HOOKS_RAN)) as fh:
            ran = json.load(fh)
    except (OSError, ValueError):
        return "never"
    if not isinstance(ran, dict):
        return "never"
    return None if ran.get("version") == version and ran.get("bundle_sha256") == bundle else "updated"
