#!/usr/bin/env python3
"""MCP server: the router's pull path.

A moment's trigger tells Claude to call load_guidance before it acts. That is the
primary way guidance arrives; the PreToolUse gate is the backstop. This is a
minimal stdio JSON-RPC server (initialize, tools/list, tools/call, ping) on the
standard library alone, so the stock-python3 rule holds.

Claude Code doesn't pass the session id, so the server finds it through the file the
hooks keep for its parent process (lib.linked_session) and skips what this task already
delivered; the PostToolUse hook (record.py) marks the moment delivered and traces it. Fails open: if the server cannot start, the
tool is simply absent and the hooks still deliver the guidance.

Under Claude Code, while ASI has the router off for this developer the server
lists no tools, so Claude is never offered load_guidance. On a machine with no
answer yet, listing waits for the first access check, as SessionStart does. The
client keeps the list for the whole connection, which outlives /clear, so when the
cached answer flips the server tells it to list again. Under Codex the set of tools
is fixed (load_guidance plus the account tools), because the desktop app keeps a
server's first tool list; load_guidance answers that the router is off instead.
list_changed still goes out there when a description or schema changes (a new library,
the hooks lock changing), for clients that honour it.

Under Codex, a new install, an engine update or a reinstall leaves the plugin's hooks
waiting for the developer's approval, and the desktop app says nothing. The server still
runs, so while SessionStart has not recorded this install (its version and bundle
fingerprint), its instructions tell the model how to approve them. The desktop app builds
the model's tool list about two seconds into a session and leaves out servers that haven't
answered `initialize`, while SessionStart's record can land later than that, so
`initialize` answers at once. The instruction is conditional: in a session where this
install's hooks did run, SessionStart's marker (harness.hooks_active) is in the model's
context, and the model stays quiet. The load_guidance description carries the same
instruction, and its replies, checked at call time when the record is reliable, lead with
the plain sentence. The model often drops that instruction in a locked chat, so once per
install the server also tells the developer itself (codex_hooks_notice): a dialog through
MCP elicitation, or a page in the browser for a client without it.

Under Codex the server also offers check_access, sign_in and sign_out (codex_account), the
Codex stand-ins for Claude's login, check-access and logout skills. They stay listed while
the router is off or the hooks are locked, since that is when the developer needs them.
"""
import json
import os
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import codex_hooks_notice
import guidance
import harness
import lib

PROTOCOL_VERSION = "2025-06-18"
# How often to look for a flipped access answer. A new answer only applies from the
# next SessionStart, so a few seconds' lag doesn't matter.
WATCH_S = 5
# The sentences the model opens its final answer with while the hooks await approval. The
# CLI asks for approval at startup itself, so they name only the desktop app's steps.
OFF_FIRST = ("Topogy Router is off until you approve its hooks: Codex app Settings → Hooks → "
             "Skills Router → Trust all, then open a new chat.")
OFF_UPDATED = ("Topogy Router was updated and is off until you approve its hooks: Codex app "
               "Settings → Hooks → Skills Router → Trust all, then open a new chat.")
# When the install can't be fingerprinted the server knows nothing either way, and there is
# no marker to check for, so it asks the developer to look.
OFF_UNVERIFIED = ("Topogy Router can't confirm its hooks are approved: check Codex app Settings → "
                  "Hooks → Skills Router.")


def conditional_notice(sentence, bundle):
    """The instruction to relay `sentence` unless the hooks of the install fingerprinted
    `bundle` ran in this chat. It is one catalogue line in the desktop app, cut off past
    about 240 characters; a relay sent as its own message is hidden once the answer is done,
    hence a final answer; and in a locked chat the marker is missing on every turn, hence
    only the first."""
    return f'If chat lacks "{harness.hooks_active(bundle)}", open your first final answer with: {sentence}'


def unconditional_notice(sentence):
    return f"Open your first final answer with: {sentence}"


# Unlike codex_signin.TELL_DEVELOPER, this rides a tool reply: it governs the answer in
# progress, not the chat's first, and has no link to keep intact.
ANSWER_WITH = 'IMPORTANT: Start your final answer with this sentence, word for word: "{sentence}"'


def answer_with(sentence):
    return ANSWER_WITH.format(sentence=sentence)

_stdout = threading.Lock()
# Whether the last tools/list offered load_guidance; None until the client first lists.
_listed_on = None
# Codex: the hook status the last tools/list described.
_listed_status = None
_seen_mtime = None
# Codex starts plugin MCP servers outside the project directory, so there the server
# learns where the developer works from the client's roots, or from a `cwd` argument.
_client_roots = False  # the client declared the roots capability
_client_elicits = False  # the client declared form elicitation
_notice_sentence = None  # the blocked-hooks sentence an elicitation in flight carries
_roots = []  # file:// URIs from the client's last roots/list answer
_pending = {}  # id of each request this server sent -> its method
# Codex: identity of library.json when the library was last resolved. A sync can point it
# at a new library while this server runs. Unset, so the first request resolves again
# and nothing that landed since import is missed.
_library_seen = object()
_library_lock = threading.Lock()


def _enum_prop(entries, what):
    """An optional array argument whose values come from scopes.yaml. Enum values
    can't carry descriptions, so each value's label goes in the description."""
    lines = "; ".join(f"{k}: {v.get('label') or k}" for k, v in entries.items())
    return {
        "type": "array",
        "items": {"type": "string", "enum": list(entries)},
        "description": f"Optional: the {what} the work touches, when paths alone don't show it. {lines}.",
    }


def session_cwd(args, roots):
    """The directory the developer is working in: the tool's `cwd` argument when absolute,
    else the client's first root, else this process's own."""
    cwd = (args or {}).get("cwd")
    if isinstance(cwd, str) and os.path.isabs(cwd):
        return cwd
    for uri in roots or []:
        parsed = urllib.parse.urlparse(uri)
        if parsed.scheme == "file" and parsed.path:
            return urllib.parse.unquote(parsed.path)
    return os.getcwd()


MOMENT_DESCRIPTION = "Moment id from the router playbook. Leave it out on a call that only sets `phase`."
PATHS_PROP = {
    "type": "array",
    "items": {"type": "string"},
    "description": "The files or directories you are about to create, change or review. "
                   "The router uses them to pick the guidance for that repo and area.",
}
TOOL_DESCRIPTION = (
    "Load the skills router's guidance for one playbook moment. You MUST call "
    "this as soon as a moment's trigger matches what you are about to do, "
    "before you act, then follow the guidance it returns. Moment ids and "
    "their triggers are listed in the router playbook at session start."
)


WORKFLOW_DESCRIPTION = "The workflow this work is in, chosen from the session-start list. It stays set for the session."
PHASE_DESCRIPTION = ("The phase of the workflow your work is in. Pass it, with or without a moment, before your "
                     "first action and whenever your work moves to another phase; the reply lists what to finish "
                     "before leaving the old phase and what to do on entering the new one. It stays set until "
                     "you pass another.")


def _flow_props(flows):
    """The workflow and phase arguments, built from the developer's workflows. Enum values
    can't carry descriptions, so each phase's definition goes in the description."""
    phases = [p for w in flows for p in w.get("phases") or [] if p.get("key")]
    defs = "; ".join(f"{w['key']}: " + ", ".join(
        f"{p['key']} ({p.get('label') or p['key']}: {p.get('definition') or ''})" for p in w.get("phases") or []
        if p.get("key")) for w in flows)
    return {
        "workflow": {"type": "string", "enum": [w["key"] for w in flows], "description": (
            f"{WORKFLOW_DESCRIPTION} " + "; ".join(f"{w['key']}: {w.get('label') or w['key']}" for w in flows) + ".")},
        "phase": {"type": "string", "enum": list(dict.fromkeys(p["key"] for p in phases)),
                  "description": f"{PHASE_DESCRIPTION} Phases by workflow: {defs}."},
    }


def _claude_props():
    ids = [m["id"] for m in lib.load_playbook()]
    moment = {"type": "string", "description": MOMENT_DESCRIPTION}
    if ids:
        moment["enum"] = ids
    props = {"moment": moment, "paths": PATHS_PROP}
    sc = guidance.scopes()
    if sc["areas"]:
        props["areas"] = _enum_prop(sc["areas"], "areas")
    if sc["platforms"]:
        props["platforms"] = _enum_prop(sc["platforms"], "platforms")
    flows = guidance.workflows()
    if flows:
        props.update(_flow_props(flows))
    return props


def _codex_props():
    """Nothing here may come from the library. Codex keeps a thread's first tool list and
    ignores list_changed, so a library synced mid-thread would leave the model holding the
    old library's ids. The playbook and load_guidance's replies carry the current ids."""
    return {
        "moment": {"type": "string", "description": MOMENT_DESCRIPTION},
        "paths": PATHS_PROP,
        "areas": {"type": "array", "items": {"type": "string"},
                  "description": "Optional area ids from the router playbook, when paths alone don't show the area."},
        "platforms": {"type": "array", "items": {"type": "string"},
                      "description": "Optional platform ids from the router playbook, when paths alone don't show "
                                     "the platform."},
        "cwd": {"type": "string", "description": "Absolute path of the directory you are working in."},
        "workflow": {"type": "string", "description": f"{WORKFLOW_DESCRIPTION} Keys are listed in the session-start reply."},
        "phase": {"type": "string", "description": f"{PHASE_DESCRIPTION} Keys are listed in the session-start reply."},
    }


def tool_def(status=None):
    if lib.UNDER_CODEX:
        props = _codex_props()
        description = (TOOL_DESCRIPTION + " Area and platform ids are listed there too. Pass cwd, "
                       "the directory you are working in, so the router finds the repo.")
    else:
        props, description = _claude_props(), TOOL_DESCRIPTION
    # Kept while locked: the CLI may show tool descriptions.
    notice = reapprove_notice(status)
    if notice:
        description = f"{notice}\n\n{description}"
    tool = {
        "name": lib.LOAD_TOOL_SHORT,
        "description": description,
        # With workflows, a call may name only a phase.
        "inputSchema": {"type": "object", "properties": props, "required": [] if "phase" in props else ["moment"]},
    }
    if lib.UNDER_CODEX:
        # Codex sends calls to tools without these hints through its approval flow, which may be an
        # LLM reviewer; this tool only reads the local library.
        tool["annotations"] = {"title": "Load router guidance", "readOnlyHint": True,
                               "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
    return tool


def _strings(v):
    return [v] if isinstance(v, str) else [str(x) for x in (v or [])]


def reapprove_notice(status):
    """The instruction for a _hook_status() answer, or None."""
    lock, bundle = status or (None, None)
    if lock == "unverified":
        return unconditional_notice(OFF_UNVERIFIED)
    sentence = _off_sentence(status)
    return conditional_notice(sentence, bundle) if sentence else None


def _lists_load_tool(lock, access_off):
    # Codex always lists the tools: the desktop app keeps a server's first tool list and ignores list_changed.
    return lib.UNDER_CODEX or bool(lock) or not access_off


def _off_sentence(status):
    lock = (status or (None, None))[0]
    return {"never": OFF_FIRST, "updated": OFF_UPDATED, "unverified": OFF_UNVERIFIED}.get(lock)


def _hook_status():
    """(lock, bundle): harness.hooks_locked()'s answer for this install, and the install's
    fingerprint. Taken fresh on every call, since the installed tree can change under a
    running server. (None, None) under Claude."""
    if not lib.UNDER_CODEX:
        return None, None
    bundle = harness.current_bundle()
    try:
        return harness.hooks_locked(lib.STATE_DIR, harness.plugin_version(), bundle), bundle
    except Exception:  # never read as the hooks having run
        return "unverified", bundle


def load_guidance(args):
    """Return (text, is_error): the same selection the gate pushes, with skill
    bodies inline while they fit. While the hooks await approval, the reply leads with the
    sentence for the model to open its final answer with."""
    text, is_error = _load_guidance(args)
    sentence = _off_sentence(_hook_status())
    if sentence:
        text = f"{answer_with(sentence)}\n\n{text}"
    return text, is_error


def _load_guidance(args):
    # The server never sees the session id, so it reads the machine-wide answer.
    if lib.router_disabled():
        return lib.OFF_REPLY, False
    args = args or {}
    mid, flows = args.get("moment"), guidance.workflows()
    m = None
    if mid is not None or not args.get("phase"):
        m = lib.find_moment(mid)
        if not m:
            return _unknown_moment(mid), True
        mid = m["id"]
    elif not flows:
        return "This library has no workflows, so there is no phase to set. Pass `moment`.", True
    items = guidance.items_for(m) if m else []
    sid = lib.linked_session() if items or flows else None
    flow, change, flow_echo, scoped = None, None, None, items
    if flows:
        resolved = _resolve_flow(args, mid, flows, sid)
        if isinstance(resolved, str):
            return resolved, True
        flow, phase, flow_echo, change = resolved
        items = guidance.in_flow(items, mid, flow, phase)
    # One git lookup and one state read serve the phase change and the moment.
    units = _units(args) if items or change else None
    already = _delivered(sid)
    parts, delivered = _phase_change(flow, change, units, already)
    if change:
        flow_echo = None  # the phase change line opens the reply
    others = guidance.phases_with(scoped, mid, flow) if m and flow and scoped and not items else []
    if others:
        parts.append(guidance.elsewhere(mid, flow, phase, others))
    elif m:
        listing = guidance.workflow_listing(flows) if flows and lib.trigger_key(mid) == "session-start" else ""
        budget = guidance.PULL_BUDGET - sum(len(x) + 2 for x in parts)
        text, got = guidance.reply(m, items, units, budget, flow_echo, listing,
                                   exclude=already + [i["id"] for i in delivered])
        parts.append(text)
        if not items and delivered and lib.body_for(m):
            got = [{"id": f"moment:{mid}"}]  # the moment's own text, which record.py marks only without a marker
        delivered += got
    elif not change:
        parts.append(flow_echo)  # the phase named again: nothing else to send
    if items or delivered:
        parts.append(guidance.marker(delivered))
    return guidance.with_workflow_tag("\n\n".join(parts), flow), False


def _unknown_moment(mid):
    ids = ", ".join(x["id"] for x in lib.load_playbook()) or "(none)"
    text = f"Unknown moment {mid!r}. Valid moment ids: {ids}."
    if mid in guidance.PHASE_TRIGGERS:
        text += (f" {mid} is not called by id: call {guidance.call_phase('<phase>')} when your work moves to "
                 f"another phase, and the reply carries that guidance.")
    return text


def _units(args):
    return guidance.context(session_cwd(args, _roots), _strings(args.get("paths")),
                            _strings(args.get("areas")), _strings(args.get("platforms")))


def _delivered(sid):
    return list(lib.load_state({"session_id": sid})["delivered"]) if sid else []


def _phase_change(flow, change, units, already):
    """([text], delivered items) for a call that moved the phase from `old` to `new`
    (`change`): the old phase's leaving items, then the new phase's entering items, each
    once per task. Nothing for a call that didn't move it."""
    if not change:
        return [], []
    old, new = change
    parts, delivered = [guidance.phase_change_echo(flow, old, new)], []
    budget = guidance.PULL_BUDGET

    def name(key):
        return guidance._name(guidance.find_phase(flow, key))

    sections = [(guidance.LEAVING, old, f"Before you leave {name(old)}, finish these:")] if old else []
    sections.append((guidance.ENTERING, new, f"Entering {name(new)}:"))
    for trigger, key, title in sections:
        items = guidance.phase_items(trigger, flow, key)
        if not items:
            continue
        matched, _ = guidance.select(items, units, exclude=already + [i["id"] for i in delivered])
        if not matched:
            continue
        text, got, _ = guidance.render(trigger, matched, {}, units, budget, inline_bodies=True, title=title)
        parts.append(text)
        delivered += got
        budget -= len(text) + 2
    return parts, delivered


# The session's workflow and phase when the server can't find its session (Codex).
_unlinked_flow = {}
FLOW_KEYS = ("workflow", "workflow_via", "phase", "phase_via")


def _resolve_flow(args, mid, flows, sid):
    """(workflow, phase key, echo line, (old, new) when the phase changed else None) for
    this call, saved as the session's, or an error text for a workflow or phase argument
    that names none of the developer's.
    The workflow comes from the argument, else the session's, else the developer's only one;
    with none of those, none is resolved.
    The phase comes from the argument, else the session's. Nothing else moves it.
    `session-start` picks the workflow again (argument, else the only one) but keeps the
    session's phase while the workflow stays the same."""
    saved = guidance.load_flow(sid) if sid else _unlinked_flow
    fs = {k: saved.get(k) for k in FLOW_KEYS}
    want, phase_arg = args.get("workflow"), args.get("phase")
    flow = guidance.find_workflow(flows, want)
    if want and not flow:
        return f"Unknown workflow {want!r}. Your workflows: {', '.join(w['key'] for w in flows)}."
    pick_from = {} if lib.trigger_key(mid) == "session-start" else fs
    flow, flow_via = (flow, "chosen") if flow else guidance.saved_or_only(flows, pick_from)
    if not flow or flow["key"] != fs.get("workflow") or not guidance.find_phase(flow, fs.get("phase")):
        fs = {}  # a new workflow, or a saved phase a newer library dropped, starts with no phase
    old, change = fs.get("phase"), None
    if phase_arg:
        if not guidance.find_phase(flow, phase_arg):
            keys = ", ".join(p["key"] for p in (flow or {}).get("phases") or [] if p.get("key"))
            return (f"Unknown phase {phase_arg!r} for workflow {(flow or {}).get('key')!r}. "
                    f"Its phases: {keys or '(none; pass workflow too)'}.")
        fs.update(phase=phase_arg, phase_via="argument")
        change = (old, phase_arg) if phase_arg != old else None
    fs.update(workflow=flow["key"] if flow else None, workflow_via=flow_via)
    fs = {k: fs.get(k) for k in FLOW_KEYS}
    if sid:
        try:
            lib.write_json(guidance.flow_path(sid), fs)
        except OSError:
            pass  # the next call resolves again
    else:
        _unlinked_flow.update(fs)
    return flow, fs["phase"], guidance.echo(flows, flow, fs["phase"], flow_via), change


def _pointer_id():
    """What the synced library resolves from: library.json, and auth.json, whose org a
    sign-in can change mid-session."""
    data_dir = lib.plugin_data_dir()
    if not data_dir:
        return None
    return tuple(_stat_id(os.path.join(data_dir, name)) for name in ("library.json", "auth.json"))


def _stat_id(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _reload_library_locked():
    """Codex only, with _library_lock held: resolve the library again once library.json
    or the sign-in has changed. True when the library changed."""
    global _library_seen
    seen = _pointer_id()
    if seen == _library_seen:
        return False
    _library_seen = seen
    before = (lib.LIBRARY, lib.ACTOR)
    lib.reload_library()
    return (lib.LIBRARY, lib.ACTOR) != before


def _send_list_changed():
    send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})


def _notify_library_changed():
    # For clients that honour it. Codex ignores it, which its library-free schema allows for.
    if _listed_on:
        _send_list_changed()


def reload_library_if_changed(notify):
    """Codex only: resolve the library again once library.json or the sign-in has changed.
    With `notify`, tell a client that has listed tools to list again when the library
    changed."""
    with _library_lock:
        changed = _reload_library_locked()
    if changed and notify:
        _notify_library_changed()


def notify_if_lock_changed():
    """Codex only: ask a client that has listed tools to list again once the hook status
    clears or changes, so the load_guidance description drops or updates its notice."""
    global _listed_status
    if _listed_on is None:
        return
    status = _hook_status()
    if reapprove_notice(status) != reapprove_notice(_listed_status):
        _listed_status = status
        _send_list_changed()


def _watch_library():
    while True:
        time.sleep(WATCH_S)
        try:
            reload_library_if_changed(notify=True)
            notify_if_lock_changed()
        except Exception:
            pass


def handle(msg):
    global _listed_on, _listed_status, _client_roots, _client_elicits
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        caps = params.get("capabilities") or {}
        _client_roots = lib.UNDER_CODEX and "roots" in caps
        # An empty elicitation capability means form mode.
        elicit = caps.get("elicitation")
        _client_elicits = lib.UNDER_CODEX and isinstance(elicit, dict) and (not elicit or "form" in elicit)
        result = {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "skills-router", "version": lib.plugin_version()},
        }
        notice = reapprove_notice(_hook_status())
        if notice:
            result["instructions"] = notice
        return result
    # The library lock covers each whole tools/list or tools/call answer, so the watcher
    # can't swap the library halfway through one. The access check (which can wait on
    # the network) and writes to the client stay outside it.
    if method == "tools/list":
        # While the hooks await approval the tool stays listed, so the notice can reach the model.
        status = _hook_status()
        listed = _lists_load_tool(status[0], lib.check_access())
        with _library_lock:
            if lib.UNDER_CODEX:
                _reload_library_locked()  # the answer carries the new library itself
            tools = [tool_def(status)] if listed else []
        _listed_status, _listed_on = status, listed
        account = _account_tools()
        if account:
            tools += account.tool_defs()
        return {"tools": tools}
    if method == "tools/call":
        account = _account_tools()
        if account and params.get("name") in account.NAMES:
            return call_account_tool(account, params["name"])
        if params.get("name") != lib.LOAD_TOOL_SHORT:
            raise LookupError(f"unknown tool {params.get('name')!r}")
        with _library_lock:
            changed = lib.UNDER_CODEX and _reload_library_locked()
            text, is_error = load_guidance(params.get("arguments"))
        if changed:
            _notify_library_changed()
        return {"content": [{"type": "text", "text": text}], "isError": is_error}
    if method == "ping":
        return {}
    raise NotImplementedError(method)


def _account_tools():
    """The Codex account tools module, or None under Claude or when it can't load, so a
    fault there never costs load_guidance."""
    if not lib.UNDER_CODEX:
        return None
    try:
        import codex_account
        return codex_account
    except Exception:
        return None


def call_account_tool(account, name):
    """Run a Codex account tool. Its answer can flip access without changing the tool list,
    which is fixed under Codex: load_guidance answers to match from its next call."""
    text = account.call(name, lib.STATE_DIR, lib.plugin_data_dir())
    return {"content": [{"type": "text", "text": text}], "isError": False}


def reply(msg_id, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error:
        out["error"] = error
    else:
        out["result"] = result
    send(out)


def send(msg):
    # The watcher thread writes too, and two messages must never interleave on one line.
    with _stdout:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def notify_if_access_changed():
    """Ask the client to list tools again when the cached answer no longer matches the
    last list. Without this, a session that turns the router on (a /clear, or a refresh
    landing just before SessionStart) gets the playbook but no load_guidance."""
    global _listed_on, _seen_mtime
    try:
        mtime = os.stat(os.path.join(lib.STATE_DIR, "access.json")).st_mtime_ns
    except OSError:
        mtime = None
    if mtime == _seen_mtime:
        return
    _seen_mtime = mtime
    # As tools/list decides.
    on = _lists_load_tool(_hook_status()[0], lib.router_disabled())
    if _listed_on is not None and on != _listed_on:
        _listed_on = on
        _send_list_changed()


def _watch_access():
    while True:
        time.sleep(WATCH_S)
        try:
            notify_if_access_changed()
        except Exception:
            pass


def on_initialized():
    """Codex only, once the handshake is done: tell the developer about blocked hooks, and
    ask the client for its roots. Roots are read once, with no list_changed handling; a
    call arriving before the answer falls back to the `cwd` argument, then to the process
    cwd."""
    if lib.UNDER_CODEX:
        # Off the read loop: fingerprinting the install takes a moment.
        threading.Thread(target=notify_blocked_hooks, daemon=True).start()
    if lib.UNDER_CODEX and _client_roots:
        req_id = f"roots-{len(_pending) + 1}"
        _pending[req_id] = "roots/list"
        send({"jsonrpc": "2.0", "id": req_id, "method": "roots/list"})


def notify_blocked_hooks():
    """Tell the developer once per install that its hooks await approval, unless Codex
    already trusts them. Never raises."""
    global _notice_sentence
    try:
        status = _hook_status()
        lock, bundle = status
        sentence = _off_sentence(status)
        if not sentence or lock == "unverified" or not bundle:
            return
        if codex_hooks_notice.trusted(harness.codex_home(), bundle):
            return
        if not codex_hooks_notice.claim(lib.STATE_DIR, bundle):
            return
        if not _client_elicits:
            codex_hooks_notice.open_page(lib.STATE_DIR, sentence)
            return
        _notice_sentence = sentence
        _pending["hooks-notice"] = "elicitation/create"
        send({"jsonrpc": "2.0", "id": "hooks-notice", "method": "elicitation/create",
              "params": codex_hooks_notice.elicitation(sentence)})
    except Exception:
        pass


def on_response(msg):
    """Take the client's answer to a request this server sent. Codex only."""
    global _roots
    method = _pending.pop(msg.get("id"), None)
    if method == "elicitation/create":
        # Any answer means the developer saw it; an error means they didn't.
        if "error" in msg and _notice_sentence:
            codex_hooks_notice.open_page(lib.STATE_DIR, _notice_sentence)
        return
    if method == "roots/list":
        roots = (msg.get("result") or {}).get("roots") or []
        _roots = [r["uri"] for r in roots if isinstance(r, dict) and isinstance(r.get("uri"), str)]


def main():
    if lib.TELEMETRY:  # evals and a judge's model call never ask ASI, so nothing can flip
        threading.Thread(target=_watch_access, daemon=True).start()
    if lib.UNDER_CODEX:  # a library sync can land mid-session
        threading.Thread(target=_watch_library, daemon=True).start()
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if lib.UNDER_CODEX:
            if msg.get("method") == "notifications/initialized":
                on_initialized()
                continue
            if "method" not in msg and msg.get("id") is not None:
                on_response(msg)
                continue
        if msg.get("id") is None:
            continue  # notifications (e.g. notifications/initialized) get no reply
        try:
            reply(msg["id"], handle(msg))
        except NotImplementedError as exc:
            reply(msg["id"], error={"code": -32601, "message": f"method not found: {exc}"})
        except Exception as exc:
            reply(msg["id"], error={"code": -32603, "message": str(exc)})


if __name__ == "__main__":
    main()
