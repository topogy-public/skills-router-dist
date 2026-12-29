"""Shared helpers for the skills-router hooks.

Every hook is a separate process that reads one JSON object on stdin, consults
the moment/skill library + per-session state, and prints at most one JSON object
on stdout. Anything unexpected fails OPEN (exit 0, no output) so the router can
never wedge a session.

Knobs (all env vars, so experiments need no code change):
  SKILLS_ROUTER_ACTOR   which actor's playbook to load (default: the installed
                        library's declared actor, else topogy)
  SKILLS_ROUTER_LIBRARY_DIR  developer override for the content library location
  SKILLS_ROUTER_MODE    enforce | shadow   (shadow never blocks; it only logs)
  SKILLS_ROUTER_DEBUG   1 to append every hook's raw stdin to debug.log
  SKILLS_ROUTER_STATE_DIR  override state/trace location (default:
                        $CLAUDE_CONFIG_DIR/skills-router, else ~/.claude/skills-router;
                        under Codex, $CODEX_HOME/skills-router)
  SKILLS_ROUTER_HARNESS  claude | codex: overrides the detected harness, which picks the tool
                        adapter and how `tool:` matchers read, is reported in traces and turns
                        the judge off under codex; the state dir, tool name and data dir follow
                        the install path
  TOPOGY_ROUTER_TELEMETRY        0 to never send decisions to ASI (telemetry.py has the rest)

Under `claude plugin eval`, which passes a plugin only EVAL_* variables,
EVAL_<knob> stands in for each knob above (see evals/README.md).
"""

import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import PLUGIN_ROOT, UNDER_CODEX, codex_state_dir, harness_override, manifest_version, plugin_data_dir, plugin_version, read_json, write_json  # noqa: E402,F401
import notices  # noqa: E402


def _marker_actor(root):
    """(root, actor) when root's plugin.json carries a `skillsRouterLibrary` marker, else None."""
    try:
        with open(os.path.join(root, ".claude-plugin", "plugin.json")) as fh:
            marker = (json.load(fh) or {}).get("skillsRouterLibrary")
    except (OSError, ValueError, AttributeError):
        return None
    if not marker:
        return None
    return root, (marker.get("actor") if isinstance(marker, dict) else None)


def _synced_library():
    """Under Codex, the library library_sync.py installed into the plugin's data dir, if
    it is for the org of the current sign-in: an earlier sign-in's org may have left it."""
    data_dir = plugin_data_dir()
    if not data_dir:
        return None, None
    try:
        import library_sync  # here: only Codex runs need it, and its imports are heavier
        live = library_sync.installed(data_dir)
    except Exception:
        return None, None
    root = (live or {}).get("dir")
    return (isinstance(root, str) and _marker_actor(root)) or (None, None)


def discover_library(installed_plugins_path=None):
    """Find an installed library plugin: one whose .claude-plugin/plugin.json
    carries an explicit `skillsRouterLibrary` marker, e.g.
        "skillsRouterLibrary": {"actor": "rewardz"}
    Claude Code installs it as a plugin; under Codex library_sync.py installs it.
    Returns (library_dir, actor) or (None, None). Fails open on any error."""
    if UNDER_CODEX and installed_plugins_path is None:
        return _synced_library()
    path = installed_plugins_path or os.path.join(_plugins_dir(), "installed_plugins.json")
    try:
        with open(path) as fh:
            plugins = (json.load(fh) or {}).get("plugins", {}) or {}
    except (OSError, ValueError):
        return None, None
    for entries in plugins.values():
        for entry in entries or []:
            root = (entry or {}).get("installPath")
            found = root and _marker_actor(root)
            if found:
                return found
    return None, None


def _setting(name, default=None):
    """An env knob, or under `claude plugin eval` its EVAL_ form, since an eval
    passes a plugin only EVAL_* variables."""
    return os.environ.get(name) or os.environ.get(f"EVAL_{name}") or default


def _claude_home():
    """Claude Code's config dir: CLAUDE_CONFIG_DIR when set, else ~/.claude."""
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def _plugins_dir():
    """Claude Code's plugins root. CLAUDE_CODE_PLUGIN_CACHE_DIR relocates the whole of it,
    install records and marketplace records included; otherwise it sits under the config dir."""
    return os.environ.get("CLAUDE_CODE_PLUGIN_CACHE_DIR") or os.path.join(_claude_home(), "plugins")


def _eval_git_dir():
    """The .git dir of the workspace an eval run works in, or None outside an eval.
    An eval run is marked by the EVAL_ form of the library knob alone."""
    if os.environ.get("SKILLS_ROUTER_LIBRARY_DIR") or not os.environ.get("EVAL_SKILLS_ROUTER_LIBRARY_DIR"):
        return None
    git_dir = os.path.join(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd(), ".git")
    return git_dir if os.path.isdir(git_dir) else None


def _workspace_copy(library, git_dir):
    """An eval run can't read outside its workspace, but inject-pointer tells the
    session to Read the library's skill files. Copy the library into the
    workspace's .git/ once, out of the way of searches and git status, and use the
    copy. Fails open to the original library."""
    copy = os.path.join(git_dir, "router-library")
    if not os.path.isdir(copy):
        tmp = f"{copy}.{os.getpid()}"
        try:
            shutil.copytree(library, tmp)
            os.rename(tmp, copy)  # atomic; a concurrent hook that got there first wins
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
    return copy if os.path.isdir(copy) else library


# Under an eval, the library and the state/trace live in the workspace, where the
# session can read the library and graders can read the trace.
_EVAL_GIT_DIR = _eval_git_dir()


# Where LIBRARY points when no library was found. The engine ships no content, so this
# names an empty location: every read from it comes back empty, and has_library() is False.
NO_LIBRARY = os.path.join(PLUGIN_ROOT, "library")


def _resolve_library():
    """(library dir, actor). The content library (moments + skill bodies) is separate
    from this engine so a customer can host their own. Resolution order:
    SKILLS_ROUTER_LIBRARY_DIR (dev override), then an installed library carrying the
    `skillsRouterLibrary` marker; with neither, NO_LIBRARY."""
    discovered, discovered_actor = discover_library()
    library = _setting("SKILLS_ROUTER_LIBRARY_DIR") or discovered or NO_LIBRARY
    if _EVAL_GIT_DIR:
        library = _workspace_copy(library, _EVAL_GIT_DIR)
    actor = (_setting("SKILLS_ROUTER_ACTOR")
             or (discovered_actor if library == discovered else None)
             or "topogy")
    return library, actor


LIBRARY, ACTOR = _resolve_library()
STATE_DIR = _setting(
    "SKILLS_ROUTER_STATE_DIR",
    os.path.join(_EVAL_GIT_DIR, "router-state") if _EVAL_GIT_DIR
    else codex_state_dir() if UNDER_CODEX else os.path.join(_claude_home(), "skills-router"),
)
TRACE_FILE = os.path.join(STATE_DIR, "trace.jsonl")
SHADOW = _setting("SKILLS_ROUTER_MODE", "enforce").lower() == "shadow"
# Evals must leave no trace at ASI, and a judge's inner model call is not a developer session:
# neither sends telemetry nor asks ASI whether the router is on.
TELEMETRY = not _EVAL_GIT_DIR and not os.environ.get("SKILLS_ROUTER_JUDGE")
# The MCP tool Claude calls to pull a moment's guidance itself when its trigger
# matches: the primary path, with the hooks as backstop. Claude Code namespaces
# plugin MCP tools as mcp__plugin_<plugin>_<server>__<tool>; Codex as mcp__<server>__<tool>.
LOAD_TOOL_SHORT = "load_guidance"
LOAD_TOOL = (f"mcp__router__{LOAD_TOOL_SHORT}" if UNDER_CODEX
             else f"mcp__plugin_skills-router_router__{LOAD_TOOL_SHORT}")
# Claude Code moves hook additionalContext over ~10,000 chars to a file and shows
# the model only a 2KB preview, so guidance injected on one tool call stays under this.
INJECT_BUDGET = int(_setting("SKILLS_ROUTER_INJECT_BUDGET", "9000"))

os.makedirs(STATE_DIR, exist_ok=True)

try:
    import yaml
except ImportError:
    # Fall back to the pure-Python PyYAML vendored beside the hooks, so the router
    # runs against a stock python3 with no `pip install` (see _vendor/README.md).
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "_vendor"))
    try:
        import yaml
    except ImportError:  # fail open: no YAML at all, router disabled for this call
        sys.stderr.write("skills-router: PyYAML unavailable; hooks disabled\n")
        sys.exit(0)


# --- stdin -----------------------------------------------------------------

def read_input():
    raw = sys.stdin.read()
    if os.environ.get("SKILLS_ROUTER_DEBUG") == "1":
        with open(os.path.join(STATE_DIR, "debug.log"), "a") as fh:
            fh.write(f"--- {time.strftime('%FT%T')} {os.path.basename(sys.argv[0])}\n{raw}\n")
    try:
        return normalize(json.loads(raw) if raw.strip() else {})
    except json.JSONDecodeError:
        return normalize({})


# --- harness normalization -------------------------------------------------
# Claude Code and Codex use near-identical hook contracts: both send snake_case,
# Claude-shaped input with a tool_use_id. Claude's tools are Write/Edit/Bash; Codex's
# are apply_patch (patch text in tool_input.command) and Bash. Codex is detected by
# the plugin's install path, with camelCase keys accepted as a fallback. We
# normalize both into one canonical view plus a logical `action`
# (create | write | shell | other) so moments can match either harness.

ACTIONS = ("create", "write", "shell", "other")

# Claude tool names read as actions when a library names tools under another harness.
_CLAUDE_TOOL_ACTIONS = {"write": "create", "edit": "write", "multiedit": "write",
                        "notebookedit": "write", "bash": "shell"}
# Only unprefixed header lines count: added content (`+*** Add File: x`) is not a header.
_PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+)$", re.MULTILINE)


def detect_harness(raw):
    h = harness_override()
    if h:
        return h
    if UNDER_CODEX or any(k in raw for k in ("toolName", "hookEventName", "sessionId", "transcriptPath")):
        return "codex"
    return "claude"


def _shell_command(ti):
    cmd = ti.get("command") or ti.get("cmd") or ""
    if isinstance(cmd, list):
        cmd = " ".join(map(str, cmd))
    return str(cmd)


def _adapt_claude_tools(tn, ti):
    """Claude's tools, or None when the name isn't one."""
    if tn in ("write", "edit", "multiedit", "notebookedit"):
        fp = ti.get("file_path") or ti.get("notebook_path") or ti.get("path") or ""
        return ("create" if tn == "write" else "write"), "", fp
    if tn == "bash":
        return "shell", _shell_command(ti), ""
    return None


def _adapt_codex_tools(tn, ti):
    """Codex's tools, or None when the name isn't one. They can't collide with Claude's."""
    if tn in ("apply_patch", "apply-patch", "write_file"):
        patch = str(ti.get("input") or ti.get("patch") or ti.get("content") or ti.get("command") or "")
        files = _PATCH_FILE.findall(patch)
        fp = ti.get("file_path") or ti.get("path") or (files[0][1].strip() if files else "")
        return ("create" if any(k == "Add" for k, _ in files) else "write"), "", fp
    if tn in ("shell", "exec", "local_shell"):
        return "shell", _shell_command(ti), ""
    return None


def _adapt_other(ti):
    return "other", str(ti.get("command") or ""), str(ti.get("file_path") or ti.get("path") or "")


def _adapt_claude(tn, ti):
    # Falls through to Codex names so a Codex payload that detection missed is still caught.
    return _adapt_claude_tools(tn, ti) or _adapt_codex_tools(tn, ti) or _adapt_other(ti)


def _adapt_codex(tn, ti):
    return _adapt_codex_tools(tn, ti) or _adapt_claude_tools(tn, ti) or _adapt_other(ti)


def adapt(harness, tool_name, tool_input):
    """Return (action, command, file_path) for a harness's tool call. The action is
    one of ACTIONS; `write` is any file change and `create` the subset that makes a new file."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    tn = (tool_name or "").lower()
    return (_adapt_codex if harness == "codex" else _adapt_claude)(tn, ti)


def normalize(raw):
    """Canonicalize a raw hook payload from either harness."""
    if not isinstance(raw, dict):
        raw = {}
    harness = detect_harness(raw)

    def g(*keys):
        for k in keys:
            if raw.get(k) is not None:
                return raw[k]
        return None

    tool_name = g("tool_name", "toolName") or ""
    tool_input = g("tool_input", "toolInput") or {}
    cwd = g("cwd") or ""
    action, command, file_path = adapt(harness, tool_name, tool_input)
    # Codex apply_patch paths are repo-relative; make them absolute so predicates
    # (e.g. the worktree check) resolve against the right repo.
    if file_path and not os.path.isabs(file_path) and cwd:
        file_path = os.path.join(cwd, file_path)
    return {
        "harness": harness,
        "session_id": g("session_id", "sessionId") or "unknown",
        "hook_event_name": g("hook_event_name", "hookEventName") or "",
        "source": g("source") or "",
        "cwd": g("cwd") or "",
        "transcript_path": g("transcript_path", "transcriptPath") or "",
        "prompt": g("prompt") or "",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "action": action,
        "command": command or "",
        "file_path": file_path or "",
        "raw": raw,
    }


def already_handled(inp, hook_name):
    """True when this hook already ran for this tool call. Codex can deliver the same
    PreToolUse/PostToolUse call to a hook twice (a plugin's hooks both listed and
    discovered); the second run must stay silent. A marker file per call, created
    exclusively, so parallel hooks can't lose each other's update as they would in
    the session JSON. Claude, and any payload without a tool_use_id, never dedups."""
    if not UNDER_CODEX:
        return False
    use_id = (inp.get("raw") or {}).get("tool_use_id")
    if not use_id:
        return False
    sid = re.sub(r"[^\w.-]", "_", str(inp.get("session_id") or "unknown"))
    name = re.sub(r"[^\w.-]", "_", f"{hook_name}-{use_id}")
    path = os.path.join(STATE_DIR, "handled", sid, name)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return True
    except OSError:
        return False  # fail open: run the hook
    return False


# --- config ----------------------------------------------------------------

_YAML_MEMO = {}


def _load_yaml(name):
    """Parse a library file. A compiled guidance.yaml runs to hundreds of KB and
    the vendored pure-Python parser takes ~0.2s on it, on every hook call, so
    parses are cached as JSON keyed by path, mtime and size."""
    path = os.path.join(LIBRARY, name)
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = f"{path}|{st.st_mtime_ns}|{st.st_size}"
    if key in _YAML_MEMO:
        return _YAML_MEMO[key]
    cache = os.path.join(STATE_DIR, "cache", hashlib.sha1(key.encode()).hexdigest()[:20] + ".json")
    try:
        with open(cache) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        with open(path) as fh:
            data = yaml.safe_load(fh) or {}
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            tmp = f"{cache}.{os.getpid()}"
            with open(tmp, "w") as fh:
                json.dump(data, fh)
            os.replace(tmp, cache)
        except (OSError, TypeError, ValueError):
            pass  # not JSON-safe or not writable: just don't cache
    _YAML_MEMO[key] = data
    return data


def has_library():
    """Whether a library was found. Without one the router has nothing to serve, so
    SessionStart turns it off for the session."""
    return LIBRARY != NO_LIBRARY


# Claude Code's managed settings file, by platform.
_MANAGED_SETTINGS = {
    "darwin": "/Library/Application Support/ClaudeCode/managed-settings.json",
    "linux": "/etc/claude-code/managed-settings.json",
    "win32": r"C:\Program Files\ClaudeCode\managed-settings.json",
}
ENGINE_MARKETPLACE = "topogy-router"
ROUTER_PLUGIN = "skills-router"  # the engine, which an org's marketplace may also list


def _settings_paths(cwd=None):
    """The Claude Code settings files that can turn a plugin on or list a marketplace:
    user, server-managed and managed settings, then the project's when cwd is given."""
    paths = [os.path.join(_claude_home(), "settings.json"),
             # Claude Code's local copy of the org's server-managed settings.
             os.path.join(_claude_home(), "remote-settings.json"),
             _MANAGED_SETTINGS.get(sys.platform)]
    if cwd:
        paths += [os.path.join(cwd, ".claude", "settings.json"),
                  os.path.join(cwd, ".claude", "settings.local.json")]
    return [p for p in paths if p]


def _settings_key(cwd, key):
    """Each settings file's `key` that is a dict, in _settings_paths order."""
    out = []
    for path in _settings_paths(cwd):
        data = read_json(path)
        value = data.get(key) if isinstance(data, dict) else None
        if isinstance(value, dict):
            out.append(value)
    return out


def _org_marketplace(name):
    """Whether a marketplace name is an org's Topogy marketplace, not the engine's."""
    return name.startswith("topogy-") and name != ENGINE_MARKETPLACE


def _enabled_library_marketplaces(cwd=None):
    """The org marketplaces some settings file turns a plugin on from, the engine aside."""
    found = set()
    for plugins in _settings_key(cwd, "enabledPlugins"):
        for key, enabled in plugins.items():
            plugin, _, marketplace = str(key).partition("@")
            if enabled and _org_marketplace(marketplace) and plugin != ROUTER_PLUGIN:
                found.add(marketplace)
    return found


def _offered_plugin(marketplace):
    """The first plugin other than the engine in Claude Code's cached copy of a marketplace
    (a JSON file, or a directory holding .claude-plugin/marketplace.json), or None when
    Claude Code hasn't fetched it or the copy can't be read."""
    known = read_json(os.path.join(_plugins_dir(), "known_marketplaces.json"))
    entry = known.get(marketplace) if isinstance(known, dict) else None
    location = entry.get("installLocation") if isinstance(entry, dict) else None
    if not isinstance(location, str) or not location:
        return None
    if os.path.isdir(location):
        location = os.path.join(location, ".claude-plugin", "marketplace.json")
    manifest = read_json(location)
    plugins = manifest.get("plugins") if isinstance(manifest, dict) else None
    for plugin in plugins if isinstance(plugins, list) else []:
        name = plugin.get("name") if isinstance(plugin, dict) else None
        if isinstance(name, str) and name and name != ROUTER_PLUGIN:
            return name
    return None


def _listed_library_marketplaces(cwd=None):
    """The org marketplaces some settings file lists in extraKnownMarketplaces."""
    listed = set()
    for marketplaces in _settings_key(cwd, "extraKnownMarketplaces"):
        listed.update(name for name in marketplaces if isinstance(name, str) and _org_marketplace(name))
    return listed


def offered_library(cwd=None):
    """Under Claude Code, an org's Topogy marketplace that a settings file lists in
    extraKnownMarketplaces but no settings file turns a plugin on from: Claude Code
    fetches it but never installs its library. Returns (library name or None, marketplace)
    for the first such marketplace by name, or None when there is none."""
    waiting = sorted(_listed_library_marketplaces(cwd) - _enabled_library_marketplaces(cwd))
    if not waiting:
        return None
    return _offered_plugin(waiting[0]), waiting[0]


def claude_no_library_notice(cwd=None):
    """What to tell a Claude Code developer the router is off for want of a library. A listed
    marketplace whose library is turned on is still downloading, whatever else is listed;
    failing that, a listed marketplace with nothing turned on gets the command that fixes
    it, ahead of a leftover entry from an earlier org's marketplace that is no longer listed."""
    enabled = _enabled_library_marketplaces(cwd)
    if enabled & _listed_library_marketplaces(cwd):
        return notices.CLAUDE_LIBRARY_NOT_FETCHED
    offered = offered_library(cwd)
    if offered:
        library, marketplace = offered
        if library:
            return notices.CLAUDE_LIBRARY_NOT_ENABLED.format(library=library, marketplace=marketplace)
        return notices.CLAUDE_LIBRARY_NOT_ENABLED_UNNAMED.format(marketplace=marketplace)
    if enabled:
        return notices.CLAUDE_LIBRARY_NOT_FETCHED
    return notices.CLAUDE_LIBRARY_NOT_SET_UP


def reload_library():
    """Resolve the library again. Codex's MCP server outlives the syncs that point
    library.json at a new library, so it calls this when the pointer changes."""
    global LIBRARY, ACTOR
    LIBRARY, ACTOR = _resolve_library()
    _YAML_MEMO.clear()


# Moment ids libraries used before the current trigger set, each to the trigger that
# replaces it. reviewing and investigating kept their ids. before-code and planning have
# no replacement: a library that still lists them serves them as its own moments until
# it is republished.
TRIGGER_ALIASES = {
    "session-opens": "session-start",
    "editing-code": "creating",
    "before-commit": "recording",
    "about-to-push": "sharing",
    "releasing": "going-live",
    "scope-grew": "scope-changing",
}


def trigger_key(moment_id):
    """The id a moment id is matched on: an old id and the trigger that replaces it share
    one, so a library and the ids the model or a guidance item names can be on either
    side of the rename until every library is rebuilt."""
    return TRIGGER_ALIASES.get(moment_id, moment_id)


def _library_id(moment_id, moments):
    """moment_id as moments.yaml names it, or None."""
    if moment_id in moments:
        return moment_id
    key = trigger_key(moment_id)
    return next((mid for mid in moments if trigger_key(mid) == key), None)


def load_playbook(actor=None):
    """Resolve one actor's playbook: the moments it takes, each with its skill
    objects and any inline-context text already attached."""
    actor = actor or ACTOR
    moments = _load_yaml("moments.yaml").get("moments", {}) or {}
    skills = _load_yaml("skills.yaml").get("skills", {}) or {}
    contexts = _load_yaml("contexts.yaml").get("contexts", {}) or {}
    actor_cfg = _load_yaml(os.path.join("actors", f"{actor}.yaml")) or {}
    taken = actor_cfg.get("takes", []) or []

    resolved, seen = [], set()
    for taken_id in taken:
        mid = _library_id(taken_id, moments)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        m = moments[mid]
        if not m:
            continue
        m = dict(m)
        m["id"] = mid
        skill_objs = []
        for sid in (m.get("runs", []) or []):
            obj = {"id": sid, **(skills.get(sid, {"state": "unwritten"}))}
            body_file = obj.get("body")
            if body_file:
                obj["body_text"] = _read_library_file(body_file)
            skill_objs.append(obj)
        m["skill_objs"] = skill_objs
        if m.get("context"):
            m["context_text"] = contexts.get(m["context"], "")
        resolved.append(m)
    return resolved


LIBRARY_FORMAT = 1  # highest skillsRouterLibrary.format this engine reads
DEV_VERSION = "0.0.0-dev"  # plugin.json's version in the source repo; releases replace it


def _plugin_json(root):
    try:
        with open(os.path.join(root, ".claude-plugin", "plugin.json")) as fh:
            return json.load(fh) or {}
    except (OSError, ValueError):
        return {}


def _version(text):
    return tuple(int(n) for n in re.findall(r"\d+", text or "")[:3])


def compat_mismatch():
    """Why this engine can't fully serve the active library, or None: {"kind": "engine",
    "need", "have"} or {"kind": "format", "format", "have"}. A library plugin declares
    what it needs in its marker, e.g.
        "skillsRouterLibrary": {"actor": "acme", "format": 1, "engine": ">=0.5.1"}
    Without this check a too-old engine shows the triggers but delivers nothing."""
    marker = _plugin_json(LIBRARY).get("skillsRouterLibrary")
    if not isinstance(marker, dict):
        return None
    have = _plugin_json(PLUGIN_ROOT).get("version", "0")
    need = str(marker.get("engine") or "").strip()
    # A source checkout carries DEV_VERSION; release.sh writes the real version
    # into the built copy, so a dev engine has no version to compare.
    if need and have != DEV_VERSION and _version(have) < _version(need):
        return {"kind": "engine", "need": need, "have": have}
    fmt = marker.get("format")
    if isinstance(fmt, int) and fmt > LIBRARY_FORMAT:
        return {"kind": "format", "format": fmt, "have": have}
    return None


def compat_warning(mismatch=None):
    """compat_mismatch() as the clause the router's status line carries, or None."""
    m = mismatch or compat_mismatch()
    if not m:
        return None
    if m["kind"] == "engine":
        return f"this skills pack needs skills-router {m['need']}, installed {m['have']}; update the router plugin"
    return (f"this skills pack uses library format {m['format']}, router {m['have']} reads up to "
            f"{LIBRARY_FORMAT}; update the router plugin")


def trigger_for(moment):
    """The text that tells Claude when a moment applies. `description` is the
    legacy name for `trigger`, kept so older libraries still load. Libraries
    write {LOAD_GUIDANCE} where the tool name goes, so they never hard-code it."""
    text = moment.get("trigger") or moment.get("description") or moment["id"]
    return text.replace("{LOAD_GUIDANCE}", LOAD_TOOL)


def find_moment(moment_id, actor=None):
    """The playbook moment for moment_id, or for its old or new id when the library
    names it the other way."""
    if not isinstance(moment_id, str):
        return None
    playbook = {m["id"]: m for m in load_playbook(actor)}
    return playbook.get(_library_id(moment_id, playbook))


def actor_display_name(actor=None):
    """Human-readable name of the customer whose skills pack is loaded. Prefers the
    `name` field in actors/<actor>.yaml; falls back to the actor id, title-cased
    (kebab segments become words)."""
    actor = actor or ACTOR
    cfg = _load_yaml(os.path.join("actors", f"{actor}.yaml")) or {}
    name = (cfg.get("name") or "").strip()
    if name:
        return name
    return (actor or "").replace("-", " ").title()


def _read_library_file(relpath):
    path = os.path.join(LIBRARY, relpath)
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def body_for(moment):
    """The full text a moment injects: each skill's body (falling back to its
    description), plus any inline context. Empty when there is nothing to inject."""
    parts = []
    for s in moment.get("skill_objs", []) or []:
        text = s.get("body_text") or s.get("description")
        if text:
            parts.append(f"### {s['id']}\n{text}")
    if moment.get("context_text"):
        parts.append(moment["context_text"])
    return "\n\n".join(parts)


def skill_body_path(skill):
    return os.path.join(LIBRARY, skill["body"])


def pointer_body_for(moment):
    """A compact stand-in for body_for when the full text won't fit this call's
    injection budget: the inline context stays, each skill body becomes a path
    to Read."""
    parts = []
    for s in moment.get("skill_objs", []) or []:
        if s.get("body"):
            parts.append(f"### {s['id']}\nFull guidance (Read it): {skill_body_path(s)}")
        elif s.get("description"):
            parts.append(f"### {s['id']}\n{s['description']}")
    if moment.get("context_text"):
        parts.append(moment["context_text"])
    return "\n\n".join(parts)


def summary_for(moment):
    """A concise directive for a blocked tool call — prefers each skill's short
    `summary`, falling back to its body then description. Kept short so a gate reads
    as a clear instruction to act on, not a wall of text shown as an error."""
    skills = moment.get("skill_objs", []) or []
    multi = len(skills) > 1
    parts = []
    for s in skills:
        text = s.get("summary") or s.get("body_text") or s.get("description")
        if text:
            parts.append(f"### {s['id']}\n{text}" if multi else text)
    if moment.get("context_text"):
        parts.append(moment["context_text"])
    return "\n\n".join(parts)


# --- per-session state -----------------------------------------------------

def _state_path(inp):
    sid = inp.get("session_id") or "unknown"
    return os.path.join(STATE_DIR, f"{sid}.json")


def load_state(inp):
    # injected: moments whose guidance reached Claude (pushed by a hook or pulled
    # via load_guidance) in this task. delivered: the same, per guidance.yaml item id.
    # loaded: moments injected in an earlier task of this session.
    # leave_caught: "<workflow>/<phase>" whose leave_catch fired in this task.
    state = {"invoked": [], "bypass": False, "skipped": [], "injected": [],
             "delivered": [], "loaded": [], "leave_caught": []}
    path = _state_path(inp)
    if os.path.exists(path):
        try:
            with open(path) as fh:
                state.update(json.load(fh))
        except (json.JSONDecodeError, OSError):
            pass
    return state


def save_state(inp, state):
    write_json(_state_path(inp), state)  # in one step: the guidance server reads it concurrently


def new_task(state):
    """Start the next task: every moment and item can be delivered again. A task ends at
    the user's next prompt, or when compaction drops what was delivered. What this task
    injected stays in `loaded` for the rest of the session, so skipping it later reads as a
    repeat."""
    state["loaded"] = list(dict.fromkeys(state["loaded"] + state["injected"]))
    state["injected"], state["delivered"], state["leave_caught"] = [], [], []


# The guidance server outlives /clear and Claude Code doesn't tell it the session, so the
# SessionStart and UserPromptSubmit hooks record the current session under the Claude Code
# process id: hooks read it from CLAUDE_PID, and the server is that process's child.

def _session_link_path(pid):
    return os.path.join(STATE_DIR, f"proc-{pid}.json")


def link_session(inp):
    pid, sid = os.environ.get("CLAUDE_PID"), inp.get("session_id")
    if not (pid and sid):
        return  # Codex sets no CLAUDE_PID: its server reads no session
    try:
        write_json(_session_link_path(pid), {"session_id": sid})
    except OSError:
        pass  # the server then sends every match, as before tasks were tracked


def linked_session():
    """The session id of the Claude Code process that started this guidance server, or None."""
    data = read_json(_session_link_path(os.getppid()))
    sid = data.get("session_id") if isinstance(data, dict) else None
    return sid if isinstance(sid, str) and sid else None


def mark_invoked(inp, skill_id):
    st = load_state(inp)
    if skill_id not in st["invoked"]:
        st["invoked"].append(skill_id)
    save_state(inp, st)


# --- matching --------------------------------------------------------------

def _top_level_alternatives(regex):
    """Split on `|` outside any parentheses or brackets. An escaped character (`\\|`,
    `\\(`) is literal and stays in its alternative, so that alternative never matches."""
    parts, depth, cur, escaped = [], 0, "", False
    for ch in regex:
        if escaped or ch == "\\":
            cur += ch
            escaped = not escaped
            continue
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(depth - 1, 0)
        if ch == "|" and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return parts + [cur]


def _alias_actions(tool_re):
    """Actions a `tool` matcher names when it lists Claude tools. Only plain top-level
    `A|B` alternatives translate; one with regex syntax in it names no tool and never matches."""
    acts = set()
    for alt in _top_level_alternatives(tool_re):
        act = _CLAUDE_TOOL_ACTIONS.get(alt.strip().lower())
        if act:
            acts.add(act)
    return acts


def _wanted(actions):
    """The actions a matcher accepts: `write` takes in `create`, the subset of file changes
    that makes a new file."""
    wanted = set(actions)
    if "write" in wanted:
        wanted.add("create")
    return wanted


MATCH_KEYS = ("action", "tool", "command", "file_path")


def tool_call_matches(match, inp):
    """True when a deterministic/hybrid moment's matchers all hold for this tool
    call. `inp` is the normalized payload. `action` (create | write | shell | other,
    `write` also matching `create`) is harness-neutral. `tool` is a regex on the raw
    tool name under Claude; under any other harness it names Claude tools, read as
    the matching actions. `command`/`file_path` match the normalized extracted
    values. Empty = don't care."""
    match = match or {}
    action = inp.get("action")
    act = match.get("action")
    if act:
        if action not in _wanted(a.strip() for a in act.split("|")):
            return False
    tool_re = match.get("tool")
    if tool_re:
        if inp.get("harness", "claude") == "claude":
            if not re.fullmatch(tool_re, inp.get("tool_name", "") or "", re.I):
                return False
        else:
            if action not in _wanted(_alias_actions(tool_re)):
                return False
    for field in ("command", "file_path"):
        pat = match.get(field)
        if pat and not re.search(pat, inp.get(field, "") or "", re.I):
            return False
    return True


# --- trace + emit ----------------------------------------------------------

def trace(inp, event, decision, moment=None, **detail):
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "id": str(uuid.uuid4()),
        "session": inp.get("session_id", "unknown"),
        "actor": ACTOR,
        "harness": inp.get("harness"),
        "event": event,
        "moment": moment,
        "decision": decision,
        "mode": "shadow" if SHADOW else "enforce",
        # Read now, not at upload: an engine or library update can land while the line waits to send.
        "engine_version": manifest_version(PLUGIN_ROOT),
        "library_version": manifest_version(LIBRARY),
    }
    try:
        # Imported here: guidance imports this module, and a bug in it must never lose the line.
        import guidance
        rec.update(guidance.shipped(inp.get("session_id")))
    except Exception as exc:
        _debug_note(f"trace fields unavailable: {exc!r}")
    rec.update(detail)
    try:
        with open(TRACE_FILE, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        return
    start_sender()


def start_sender(force=False):
    """Start the background telemetry sender, unless telemetry is off for this run."""
    if not TELEMETRY:
        return
    try:
        # Imported here, not at the top: a bug in the sender must never stop a hook loading.
        import telemetry
    except Exception as exc:
        _debug_note(f"telemetry unavailable: {exc!r}")
        return
    telemetry.maybe_spawn(STATE_DIR, PLUGIN_ROOT, LIBRARY, force=force)


def _access():
    try:
        # Imported here for the same reason as the sender: a bug in it must never stop a hook.
        import access
    except Exception as exc:
        _debug_note(f"access check unavailable: {exc!r}")
        return None
    return access


# What load_guidance answers instead of guidance while the router is off.
OFF_REPLY = "The Topogy Router is turned off for this developer; carry on without it."


def router_disabled():
    """True unless ASI's cached answer has the router on for this developer. Evals and a
    judge's inner model call never ask ASI, and keep the router on."""
    if not TELEMETRY:
        return False
    access = _access()
    try:
        return access is None or not access.enabled(STATE_DIR)
    except Exception:
        return True


def check_access(deadline=None):
    """router_disabled() for SessionStart and the MCP server's tool list, which also ask
    Topogy through the developer's sign-in: now when this machine has no answer yet, in the
    background once the cached one has expired. `deadline` (time.monotonic()) caps the wait."""
    return access_verdict(deadline)[0]


def access_verdict(deadline=None):
    """check_access(), with why the router is off when Topogy's answer is missing:
    (disabled, "no_answer" | "error" | None). None when on, or off because Topogy said so."""
    if not TELEMETRY:
        return False, None
    access = _access()
    if access is None:
        return True, "error"
    try:
        if access.check(STATE_DIR, data_dir=access.sign_in_data_dir(), deadline=deadline):
            return False, None
        return True, ("no_answer" if access.answer(STATE_DIR) is None else None)
    except Exception:
        return True, "error"


def _debug_note(text):
    try:
        with open(os.path.join(STATE_DIR, "debug.log"), "a") as fh:
            fh.write(f"--- {time.strftime('%FT%T')} {os.path.basename(sys.argv[0])}\n{text}\n")
    except OSError:
        pass


def emit_context(event, text, system_message=None):
    """Emit a single hook JSON object: `additionalContext` reaches the model, and
    the optional top-level `system_message` is the one line the user sees in the
    terminal. Stdout must stay this one object, so the banner rides here, not a
    separate print."""
    out = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
    if system_message:
        out["systemMessage"] = system_message
    print(json.dumps(out))


def emit_notice(text):
    """A user-visible line only; nothing reaches the model."""
    print(json.dumps({"systemMessage": text}))


def emit_ask(reason):
    # A softer stop: renders as a permission prompt (not a red "hook error"), and
    # the reason text is shown verbatim with no "hook error" prefix. The user
    # approves or declines; declining lets the agent do the workflow instead.
    # An ask's reason is shown to the person, not to Claude, so when they approve,
    # the guidance would never reach Claude. The same text goes in additionalContext.
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": reason,
            "additionalContext": reason,
        }
    }))
