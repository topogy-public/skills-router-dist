"""Scoped guidance: pick a moment's items from guidance.yaml for the work at hand.

A compiled library splits *when* from *what*. moments.yaml holds ~10 standard
moments, each with a trigger. guidance.yaml holds one item per intent and per
skill, each listing the moments it belongs to and a `scope`. Delivery picks the
items whose scope fits the context, and both delivery paths use this module:
load_guidance (pull) and the gate (push).

Context is a list of units. One unit is the session: its repo plus any declared
areas/platforms. Each path about to be touched adds a unit: the repo of the
path's own checkout, the platform from its extension, the areas whose
scopes.yaml location (for that same repo) has a matching glob, and its
repo-relative path for `module`.

Scope rule: an item matches when one unit answers every key its scope sets.
`general: true` always matches. A key no unit can answer means not matched; such
items in this repo are listed as loadable rather than delivered.
"""
import base64
import collections
import hashlib
import json
import os
import re
import subprocess
import time

import lib

PULL_BUDGET = int(lib._setting("SKILLS_ROUTER_PULL_BUDGET", "60000"))
SCOPE_KEYS = ("repo", "platform", "area", "module")
# Item keys naming the workflows (skills) and rulesets (rules) an item sits in; the sign-in
# (auth.json) holds the developer's assigned ids under the same names.
ASSIGNMENT_KEYS = ("workflow_ids", "ruleset_ids")


# --- library ---------------------------------------------------------------

def library():
    """Every guidance.yaml item, rules then skills, in file order: the index
    space for the delivery marker."""
    g = lib._load_yaml("guidance.yaml")
    # A library compiled before Topogy renamed intents to rules lists them under
    # `intents`; it stays installed until its org publishes again.
    rules = (g["rules"] if "rules" in g else g.get("intents")) or []
    items = [dict(it, _skill=False) for it in rules]
    items += [dict(it, _skill=True) for it in g.get("skills") or []]
    return items


def assigned():
    """The developer's assigned workflow and ruleset ids, by key, from the last token
    exchange. None for a key the sign-in holds no list for (no sign-in, or an older ASI):
    that key filters nothing. Read on every call: the guidance server outlives exchanges."""
    return _assigned(_sign_in())


def _sign_in():
    data_dir = lib.plugin_data_dir()
    auth = lib.read_json(os.path.join(data_dir, "auth.json")) if data_dir else None
    return auth if isinstance(auth, dict) else {}


def _assigned(auth):
    return {key: ({str(i).lower() for i in auth[key]} if isinstance(auth.get(key), list) else None)
            for key in ASSIGNMENT_KEYS}


def shipped(sid=None):
    """Trace fields naming who the router serves and what it ships them: `person`, the
    person id in the marketplace token, and the version ids of the snapshots the library
    shipped for the developer's workflows and rulesets; and `workflow_version_id`, the one
    of the workflow session `sid` is filtered by. A field is left out when unknown: no
    sign-in, a library compiled before snapshots carried version ids, or no workflow in effect."""
    auth = _sign_in()
    mine = _assigned(auth)
    g = lib._load_yaml("guidance.yaml")
    fields = {}
    person = _token_subject(auth.get("marketplace_token"))
    if person:
        fields["person"] = person
    for name, table, key in (("workflow_version_ids", "workflows", "workflow_ids"),
                             ("ruleset_version_ids", "rulesets", "ruleset_ids")):
        ids = [e["version_id"] for e in g.get(table) or []
               if isinstance(e, dict) and isinstance(e.get("version_id"), str) and e["version_id"]
               and isinstance(e.get("id"), str)
               and (mine[key] is None or e["id"].lower() in mine[key])]
        if ids:
            fields[name] = ids
    flow, _ = saved_or_only(workflows(), load_flow(sid))
    vid = _version_id(flow)
    if vid:
        fields["workflow_version_id"] = vid
    return fields


def _version_id(flow):
    vid = (flow or {}).get("version_id")
    return vid if isinstance(vid, str) and vid else None


def _token_subject(token):
    """The token's `sub` claim. Not signature-checked: ASI checks the person against the
    org of the token that sends the event."""
    try:
        payload = token.split(".")[1]
        sub = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("sub")
    except Exception:
        return None
    return sub if isinstance(sub, str) and sub else None


def is_assigned(item, mine):
    """Whether an item sits in one of the developer's workflows or rulesets. An item that
    names none (a library published before items carried ids) always is."""
    carried = [key for key in ASSIGNMENT_KEYS if key in item]
    return not carried or any(
        mine[key] is None or {v.lower() for v in _values(item[key])} & mine[key] for key in carried)


def scopes():
    s = lib._load_yaml("scopes.yaml")
    return {"areas": s.get("areas") or {}, "platforms": s.get("platforms") or {}}


def items_for(moment):
    """The items a moment delivers, or [] when the library has none for it (the
    moment then runs on its own runs/context, as before guidance.yaml existed). Only
    the developer's own workflows and rulesets count (assigned()).
    A moment's own runs/context ride along as one general item."""
    key = lib.trigger_key(moment["id"])
    mine = assigned()
    items = [it for it in library() if any(lib.trigger_key(t) == key for t in it.get("moments") or [])
             and is_assigned(it, mine) and _placed(it, key, mine) != {}]
    if items:
        legacy = lib.body_for(moment)
        if legacy:
            items.insert(0, {"id": f"moment:{moment['id']}", "scope": {"general": True},
                             "category": "", "text": legacy, "_skill": False})
    return items


# --- workflows and phases --------------------------------------------------
# Delivered on a phase change, never called by id: the old phase's leaving items, then the
# new phase's entering items.
ENTERING, LEAVING = "entering-phase", "leaving-phase"
PHASE_TRIGGERS = (ENTERING, LEAVING)


def workflows():
    """The developer's workflows from guidance.yaml's `workflows` table, in file order. [] for
    a library without one: nothing then filters by workflow or phase, or echoes them."""
    mine = assigned()
    flows = lib._load_yaml("guidance.yaml").get("workflows") or []
    return [w for w in flows if isinstance(w, dict) and w.get("key")
            and is_assigned({"workflow_ids": [w["id"]]} if w.get("id") else {}, mine)]


def find_workflow(flows, key):
    return next((w for w in flows if key and w["key"] == key), None)


def find_phase(flow, key):
    return next((p for p in (flow or {}).get("phases") or [] if key and p.get("key") == key), None)


def next_phase(flow, key):
    """The phase after `key` in the workflow's order, else None."""
    phases = [p for p in (flow or {}).get("phases") or [] if p.get("key")]
    after = [n for p, n in zip(phases, phases[1:]) if p["key"] == key]
    return after[0] if after else None


# A trigger's value in a skill's `placements` when the skill fires at it in every phase, and
# before any phase is set.
ANY_PHASE = "any"


def _placed(item, trigger, mine=None):
    """Where a skill fires at `trigger`: {workflow id: ANY_PHASE or its phase keys}, only the
    developer's workflows when `mine` (assigned()) is given. None for an item without
    `placements` (a rule, or a skill of an older library), which fires at every one of its
    triggers in any phase."""
    placements = item.get("placements")
    if not isinstance(placements, dict):
        return None
    ids = mine["workflow_ids"] if mine else None
    key, out = lib.trigger_key(trigger), {}
    for wid, triggers in placements.items():
        wid = str(wid).lower()
        if (ids is not None and wid not in ids) or not isinstance(triggers, dict):
            continue
        for t, phases in triggers.items():
            if lib.trigger_key(t) == key:
                out[wid] = ANY_PHASE if phases == ANY_PHASE else _values(phases)
    return out


def in_flow(items, trigger, flow, phase):
    """Drop skills not placed on `trigger` in this workflow, and those placed on it only in
    phases other than `phase`. With no phase set only skills placed on it in any phase stay.
    Rules carry no phase and apply throughout. With no workflow resolved, a skill stays when
    one of the developer's workflows places it on `trigger` in any phase."""
    wid = str((flow or {}).get("id") or "").lower()
    mine = None if wid else assigned()
    out = []
    for it in items:
        if wid and "workflow_ids" in it and wid not in {v.lower() for v in _values(it["workflow_ids"])}:
            continue
        placed = _placed(it, trigger, mine)
        if placed is None:
            out.append(it)
        elif wid:
            phases = placed.get(wid, ())
            if phases == ANY_PHASE or phase in phases:
                out.append(it)
        elif ANY_PHASE in placed.values():
            out.append(it)
    return out


def phase_items(trigger, flow, phase):
    """The developer's items on a phase trigger (ENTERING or LEAVING) for `phase` of `flow`."""
    wid = str(flow.get("id") or "").lower()
    mine = assigned()
    out = []
    for it in library():
        phases = (_placed(it, trigger, mine) or {}).get(wid, ())
        if phases != ANY_PHASE and phase in phases and is_assigned(it, mine):
            out.append(it)
    return out


def phases_with(items, trigger, flow):
    """The phases of `flow`, in order, in which in_flow keeps some of `items`."""
    return [p for p in flow.get("phases") or [] if p.get("key") and in_flow(items, trigger, flow, p["key"])]


# The session's workflow and phase sit in their own file, which only the guidance server
# writes: the hooks rewrite the session's state file whole and would undo a phase move.

def flow_path(sid):
    return os.path.join(lib.STATE_DIR, f"{sid}.flow.json")


def load_flow(sid):
    data = lib.read_json(flow_path(sid)) if sid else None
    return data if isinstance(data, dict) else {}


def saved_or_only(flows, saved):
    """(workflow, how it was resolved) for a call that names none: the session's saved
    workflow, else the developer's only one, else (None, None). A workflow saved as the
    only one counts only while it still is."""
    if saved.get("workflow_via") != "only":
        flow = find_workflow(flows, saved.get("workflow"))
        if flow:
            return flow, "chosen"
    return (flows[0], "only") if len(flows) == 1 else (None, None)


def in_session_flow(items, trigger, sid):
    """in_flow for the workflow and phase the server saved for a session (the push path)."""
    flows = workflows()
    if not flows:
        return items  # a library without workflows: nothing filters by workflow or phase
    saved = load_flow(sid)
    flow, _ = saved_or_only(flows, saved)
    phase = find_phase(flow, saved.get("phase")) if flow and flow["key"] == saved.get("workflow") else None
    return in_flow(items, trigger, flow, phase["key"] if phase else None)


def _label(entry):
    return f"{entry.get('label') or entry['key']} (`{entry['key']}`)"


def _name(entry):
    return entry.get("label") or entry["key"]


def echo(flows, flow, phase, flow_via=None, correctable=True):
    """The reply's line naming the resolved workflow and phase, which the model can correct
    unless `correctable` is off (a subagent, which never calls load_guidance)."""
    if not flow:
        return f"Workflow: none chosen. Pass `workflow` set to one of: {', '.join(w['key'] for w in flows)}."
    p = find_phase(flow, phase)
    how = f"{_label(p)}, as you set it" if p else "not set, so only whole-workflow guidance applies"
    only = " (your only workflow)" if flow_via == "only" else ""
    line = f"Workflow: {_label(flow)}{only}. Phase: {how}."
    return f"{line} Pass workflow or phase if either is wrong." if correctable else line


def phase_change_echo(flow, old, new):
    """The reply's line for a call that moved the session's phase."""
    was = find_phase(flow, old)
    return f"Phase: {_name(find_phase(flow, new))} (was {_name(was) if was else 'not set'})."


def call_phase(key):
    return f'{lib.LOAD_TOOL}(phase="{key}")'


ELSEWHERE = "SKILLS_ROUTER — nothing for '"


def elsewhere(moment_id, flow, phase, phases):
    """The reply for a trigger with nothing in the current phase that `phases` of the
    workflow have items for. It delivers nothing and leaves the phase where it is."""
    p = find_phase(flow, phase)
    where = f"in {_name(p)}" if p else "with no phase set"
    names = ", ".join(_label(x) for x in phases)
    has = "has" if len(phases) == 1 else "have"
    calls = " or ".join(call_phase(x["key"]) for x in phases)
    return (f"{ELSEWHERE}{moment_id}' {where}. {names} {has} guidance for it: if your "
            f"work has moved there, call {calls} first, then call '{moment_id}' again.")


def exit_line(flow, phase):
    """What the agent is about to do when `phase` is over, with the call that moves on, or
    "" when the workflow doesn't say or no phase follows. A concrete action is what gets a
    phase left: told only to call when its work moves on, the model rarely notices."""
    ends_when, after = phase.get("ends_when"), next_phase(flow, phase["key"])
    if not (after and isinstance(ends_when, str) and ends_when.strip()):
        return ""
    return (f"**Leave {_name(phase)} when** {ends_when.strip().rstrip('.')}: call "
            f"{call_phase(after['key'])} before that action, not after.")


def _phase_line(flow, phase, exits):
    says = " ".join(x for x in (phase.get("definition"), exits and exit_line(flow, phase)) if x)
    return f"  - {_label(phase)}" + (f": {says}" if says else "")


def workflow_listing(flows, intro=None):
    """The developer's workflows and their phases, with definitions and when to leave each, for
    the session-start reply. `intro` replaces the lines telling the model to pick one and set
    the phase, and drops the ones on leaving a phase (calls a subagent must not make); ""
    leaves those out with nothing in their place."""
    exits = intro is None
    if intro is None:
        pick = (f"This is your only workflow, so the router uses it by default; pass `workflow` on a "
                f"{lib.LOAD_TOOL} call if it is wrong." if len(flows) == 1 else
                f"Pick the workflow that fits this task and pass it as `workflow` on your next {lib.LOAD_TOOL} "
                f"call. It stays set for the session; pass another when the task changes.")
        intro = (f"{pick} Before your first action, and whenever your work moves to another phase, call "
                 f"{call_phase('<phase>')} and finish what it returns before acting in the new phase. "
                 f"With no phase set, only guidance for the whole workflow applies.")
    lines = ["## Your workflows"] + ([intro] if intro else [])
    for w in flows:
        lines.append(f"- {_label(w)}")
        lines += [_phase_line(w, p, exits) for p in w.get("phases") or [] if p.get("key")]
    return "\n".join(lines)


# --- context ---------------------------------------------------------------

_CHECKOUTS = {}


def normalize_remote(url):
    """git remote URL -> lowercase owner/name, the form scope.repo uses."""
    url = re.sub(r"\.git/?$", "", (url or "").strip())
    url = re.sub(r"^[a-z][a-z0-9+.-]*://", "", url)
    url = re.sub(r"^[^@/]+@", "", url)
    m = re.match(r"^[^/:]+[:/](?:\d+/)?(.+)$", url)
    parts = [p for p in (m.group(1) if m else url).split("/") if p]
    return "/".join(parts[-2:]).lower() if len(parts) >= 2 else None


GIT_TIMEOUT_S = 5


class _OutOfTime(Exception):
    pass


def _git(cwd, *args, deadline=None):
    timeout = GIT_TIMEOUT_S
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise _OutOfTime
    try:
        res = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        if deadline is not None and time.monotonic() >= deadline:
            raise _OutOfTime
        raise
    return res.stdout.strip() if res.returncode == 0 else ""


def checkout(path, deadline=None):
    """(toplevel, repo) of the git checkout holding path, else (None, None).
    The path may not exist yet (a file about to be created). `deadline`
    (time.monotonic()) bounds the git calls; past it the answer is (None, None)."""
    d = path if os.path.isdir(path) else os.path.dirname(path)
    while d and not os.path.isdir(d) and os.path.dirname(d) != d:
        d = os.path.dirname(d)
    if d not in _CHECKOUTS:
        top, repo = None, None
        try:
            top = _git(d, "rev-parse", "--show-toplevel", deadline=deadline) or None
            if top:
                url = _git(top, "config", "--get", "remote.origin.url", deadline=deadline)
                if not url:
                    first = (_git(top, "remote", deadline=deadline).splitlines() or [""])[0]
                    url = (_git(top, "config", "--get", f"remote.{first}.url", deadline=deadline)
                           if first else "")
                repo = normalize_remote(url)
        except _OutOfTime:
            # Cut short by the caller's deadline, not an answer: a later call asks again.
            return None, None
        except (OSError, subprocess.SubprocessError):
            pass
        _CHECKOUTS[d] = (top, repo)
    return _CHECKOUTS[d]


def _pattern(glob):
    """scopes/module glob -> regex. ** spans directories, * stays in one, and a
    <name> or {name} placeholder is exactly one path segment."""
    out = []
    for tok in re.split(r"(\*\*|\*|<[^>/]+>|\{[^}/]+\})", glob):
        if tok == "**":
            out.append(".*")
        elif tok == "*":
            out.append("[^/]*")
        elif re.fullmatch(r"<[^>/]+>|\{[^}/]+\}", tok):
            out.append("[^/]+")
        else:
            out.append(re.escape(tok))
    return "".join(out)


def glob_match(glob, rel):
    return bool(re.fullmatch(_pattern(glob), rel)) or (glob.endswith("/**") and rel == glob[:-3])


def module_match(module, rel):
    return bool(re.match(_pattern(module.strip("/")) + r"(/|$)", rel))


def platforms_for(path, sc):
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    return {k for k, p in sc["platforms"].items() if ext and ext in (p.get("extensions") or [])}


def areas_for(repo, rel, sc):
    if not (repo and rel):
        return set()
    found = set()
    for key, area in sc["areas"].items():
        for loc in area.get("locations") or []:
            if (loc.get("repo") or "").lower() == repo and any(glob_match(g, rel) for g in loc.get("paths") or []):
                found.add(key)
    return found


def context(cwd, paths=(), areas=(), platforms=(), deadline=None):
    sc = scopes()
    areas, platforms = set(areas or ()), set(platforms or ())
    cwd = cwd or os.getcwd()
    units = [{"repo": checkout(cwd, deadline)[1], "areas": set(areas), "platforms": set(platforms), "rel": None}]
    for p in paths or ():
        ap = os.path.normpath(p if os.path.isabs(p) else os.path.join(cwd, p))
        top, repo = checkout(ap, deadline)
        rel = os.path.relpath(ap, top) if top else None
        units.append({
            "repo": repo,
            "areas": areas_for(repo, rel, sc) | areas,
            "platforms": platforms_for(ap, sc) | platforms,
            "rel": rel,
        })
    return units


# --- matching --------------------------------------------------------------

def _values(v):
    return [str(x) for x in ([v] if isinstance(v, str) else (v or []))]


def _repo_ok(scope, unit):
    return "repo" not in scope or (unit["repo"] or "") in {r.lower() for r in _values(scope["repo"])}


def unit_matches(scope, unit):
    if not _repo_ok(scope, unit):
        return False
    if "platform" in scope and not set(_values(scope["platform"])) & unit["platforms"]:
        return False
    if "area" in scope and not set(_values(scope["area"])) & unit["areas"]:
        return False
    if "module" in scope and not (unit["rel"] and any(module_match(m, unit["rel"]) for m in _values(scope["module"]))):
        return False
    return True


def specificity(item):
    scope = item.get("scope") or {}
    return 0 if scope.get("general") else sum(k in scope for k in SCOPE_KEYS)


def select(items, units, exclude=()):
    """(matched items, most specific first; hints) where hints counts the
    unmatched items in this context's repos by the key that would unlock them.
    Items in `exclude` (delivered this task) are skipped."""
    exclude = set(exclude)
    matched, hints = [], collections.Counter()
    for it in items:
        if it["id"] in exclude:
            continue
        scope = it.get("scope") or {}
        if scope.get("general") or any(unit_matches(scope, u) for u in units):
            matched.append(it)
        else:
            in_repo = [u for u in units if _repo_ok(scope, u)]
            for key in ("area", "platform", "module"):  # name the key that failed
                if key in scope and in_repo and not any(unit_matches({key: scope[key]}, u) for u in in_repo):
                    hints[(key, ", ".join(_values(scope[key])))] += 1
                    break
    matched.sort(key=lambda it: -specificity(it))  # stable: file order within a tier
    return matched, hints


# --- rendering -------------------------------------------------------------

def describe(units):
    repos = sorted({u["repo"] for u in units if u["repo"]})
    areas = sorted(set().union(*(u["areas"] for u in units)))
    plats = sorted(set().union(*(u["platforms"] for u in units)))
    parts = [f"repo {', '.join(repos) or '(none)'}"]
    if areas:
        parts.append(f"areas {', '.join(areas)}")
    if plats:
        parts.append(f"platforms {', '.join(plats)}")
    return "; ".join(parts)


# A Markdown link's destination, bare or in <>, and its optional title.
_LINK = re.compile(r"""(\]\(\s*)(<[^<>\n]*>|[^\s()<>]+)(\s+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?(\s*\))""")
# A destination that is not relative: a URL, an absolute path or an anchor.
_NOT_RELATIVE = re.compile(r"[a-z][a-z0-9+.-]*:|/|#", re.I)
_PLUGIN_ROOT_VAR = re.compile(r"\$\{CLAUDE_PLUGIN_ROOT\}|\$CLAUDE_PLUGIN_ROOT\b")


def _library_dir(rel):
    """The absolute path of a library-relative directory, or None when it is unset,
    missing, or resolves outside the library."""
    if not rel:
        return None
    root = os.path.realpath(lib.LIBRARY)
    path = os.path.realpath(os.path.join(root, rel))
    return path if path.startswith(root + os.sep) and os.path.isdir(path) else None


def _anchor_links(body, base):
    """Point a delivered body's relative links at the files they name, resolved from the
    skill's base directory. Only links to files that exist inside the library change.
    Claude passes the path straight to Read, so it is written out, not percent-encoded,
    in the <...> form whenever it holds a space or a parenthesis."""
    root = os.path.realpath(lib.LIBRARY) + os.sep

    def absolute(m):
        dest = m.group(2)
        bracketed = dest.startswith("<")
        dest = dest[1:-1] if bracketed else dest
        if not dest or _NOT_RELATIVE.match(dest):
            return m.group(0)
        target, _, anchor = dest.partition("#")
        path = os.path.realpath(os.path.join(base, target))
        if not path.startswith(root) or not os.path.isfile(path) or any(c in path for c in "<>\n"):
            return m.group(0)
        new = path + (f"#{anchor}" if anchor else "")
        if bracketed or any(c in new for c in " \t()"):
            new = f"<{new}>"
        return f"{m.group(1)}{new}{m.group(3) or ''}{m.group(4)}"
    return _LINK.sub(absolute, body)


def _skill_paths(it):
    """A skill that ships files says where its relative paths resolve (`dir`) and, inside
    a plugin, what ${CLAUDE_PLUGIN_ROOT} means (`plugin_root`), both library-relative.
    Returns the lines that tell Claude so, and the body with those paths made absolute.
    Scripts read CLAUDE_PLUGIN_ROOT at run time too, so Claude is told to export it."""
    base, plugin_root = _library_dir(it.get("dir")), _library_dir(it.get("plugin_root"))
    notes = []
    if base:
        notes.append(f"Base directory for this skill: {base}")
    if plugin_root:
        notes.append(f"${{CLAUDE_PLUGIN_ROOT}} for this skill is {plugin_root}; run its scripts "
                     f"with CLAUDE_PLUGIN_ROOT={plugin_root} exported.")

    def resolve(body):
        if plugin_root:
            body = _PLUGIN_ROOT_VAR.sub(lambda _: plugin_root, body)
        return _anchor_links(body, base) if base else body
    return notes, resolve


def _chunk(it, inline_body):
    if not it["_skill"]:
        practice = it.get("practice")
        return f"- {f'({practice}) ' if practice else ''}{(it.get('text') or '').strip()}"
    trigger = (it.get("trigger") or it["id"]).strip()
    path = os.path.join(lib.LIBRARY, it["body"]) if it.get("body") else None
    notes, resolve = _skill_paths(it)
    if inline_body and path:
        body = lib._read_library_file(it["body"])
        if body:
            return "\n".join([f"#### {it['id']}", trigger, *notes, "", resolve(body)])
    line = f"- {it['id']}: {trigger}" + (f" Full guidance (Read it): {path}" if path else "")
    return " ".join([line, *notes])


def render(moment_id, matched, hints, units, budget, inline_bodies, flow_echo=None, title=None):
    """Render matched items into at most `budget` chars, specific tier first,
    grouped by category, under `title` or the moment's heading.
    Returns (text, delivered items, overflow items)."""
    head = title or f"SKILLS_ROUTER — guidance for '{moment_id}' ({describe(units)}). Follow it for this work."
    lines = [head, *([flow_echo] if flow_echo else []), ""]
    used = sum(len(x) + 1 for x in lines)
    delivered, overflow = [], []
    def grouped(tier):  # categories in order of first (most specific) appearance
        order = {}
        for it in tier:
            order.setdefault(it.get("category", ""), len(order))
        return sorted(tier, key=lambda it: order[it.get("category", "")])

    tiers = [("Specific to this context", grouped([i for i in matched if specificity(i)])),
             ("General", grouped([i for i in matched if not specificity(i)]))]
    for title, tier in tiers:
        heading_done, category = False, None
        for it in tier:
            heads = [] if heading_done else [f"## {title}"]
            if it.get("category", "") != category and it.get("category"):
                heads.append(f"### {it['category']}")
            text = None
            for inline in ([True, False] if (inline_bodies and it["_skill"]) else [False]):
                cand = "\n".join(heads + [_chunk(it, inline)])
                if used + len(cand) + 1 <= budget:
                    text = cand
                    break
            if text is None:
                overflow.append(it)
                continue
            lines.append(text)
            used += len(text) + 1
            heading_done, category = True, it.get("category", category)
            delivered.append(it)
    if not matched:
        lines.append(f"No guidance for '{moment_id}' applies in this context; carry on.")
    if overflow:
        lines += ["", f"{len(overflow)} more matching items didn't fit: "
                  + ", ".join(i["id"] for i in overflow[:30]) + (" …" if len(overflow) > 30 else "")]
    if hints:
        top = ", ".join(f"{n} for {k} {v}" for (k, v), n in hints.most_common(8))
        lines += ["", f"Not loaded (this context doesn't reach their scope): {top}. To load them, "
                  f"call {lib.LOAD_TOOL} again with the paths you'll touch there, or with areas/platforms."]
    return "\n".join(lines), delivered, overflow


def reply(moment, items, units, budget, flow_echo=None, listing="", exclude=(), retry_hints=True):
    """(text, delivered items): what load_guidance returns for `moment`, given its items
    already filtered by workflow and phase. Without items, the moment's own text.
    `retry_hints` False leaves out the note to call load_guidance again for items out of
    scope, for a reader who must not call it."""
    mid = moment["id"]
    tail = f"\n\n{listing}" if listing else ""
    if items:
        matched, hints = select(items, units, exclude=exclude)
        if not retry_hints:
            hints = type(hints)()
        text, delivered, _ = render(mid, matched, hints, units, budget, inline_bodies=True, flow_echo=flow_echo)
        return text + tail, delivered
    body = lib.body_for(moment)
    head = f"\n{flow_echo}" if flow_echo else ""
    if not body:
        return f"Moment '{mid}' has no guidance text yet; carry on.{head}{tail}", []
    return f"SKILLS_ROUTER — guidance for '{mid}' (follow it for this work):{head}\n\n{body}{tail}", []


# --- delivery marker -------------------------------------------------------
# The MCP server doesn't record its own deliveries (it may not know the session), so it appends the indices of the items
# it delivered and the PostToolUse hook records them. Indices keep it short; the
# generation, a hash of the item ids in order, makes the hook decode them only
# against the library they were counted in, since a sync or an update can land
# in between. A marker without one decodes to nothing. The moment's own runs/context
# item, which is not in the library, is named after the indices only when it rendered:
# when the budget defers it, a later pull must still deliver it.

def _generation(items):
    return hashlib.sha256("\n".join(str(it.get("id")) for it in items).encode()).hexdigest()[:12]


def marker(delivered):
    items = library()
    index = {it["id"]: n for n, it in enumerate(items)}
    nums = sorted(index[i["id"]] for i in delivered if i["id"] in index)
    own = next((f"; {i['id']}" for i in delivered if str(i["id"]).startswith("moment:")), "")
    return f"[router-delivered g={_generation(items)}: {','.join(map(str, nums))}{own}]"


def parse_marker(text):
    m = re.search(r"\[router-delivered g=([0-9a-f]+): ([\d,]*)(?:; (moment:[^\]\s]+))?\]", text or "")
    items = library()
    if not m:
        return []
    own = [m.group(3)] if m.group(3) else []
    if m.group(1) != _generation(items):
        return own
    return [items[int(n)]["id"] for n in m.group(2).split(",") if n and int(n) < len(items)] + own


# The reply also ends with the snapshot of the workflow it was filtered by: under Codex only
# the server knows which one the model picked. A tag of its own, so that hooks of another
# engine version than the running server still read the delivery marker. Only a tag that ends
# the reply counts, since guidance text can quote one.

def with_workflow_tag(text, flow):
    vid = _version_id(flow)
    if vid:
        return f"{text}\n\n[router-workflow {vid}]"
    # Guidance that itself ends in a quoted tag: an empty one after it, which names nothing.
    return f"{text}\n\n[router-workflow]" if parse_workflow_tag(text) else text


def parse_workflow_tag(response):
    """The trace field in the tag ending a load_guidance reply, or {} without one. `response`
    is the hook's tool_response: the reply text, or the content blocks or result holding it."""
    if isinstance(response, (dict, list)):
        for value in response.values() if isinstance(response, dict) else response:
            found = parse_workflow_tag(value)
            if found:
                return found
        return {}
    m = re.search(r"\[router-workflow ([^\]\s]+)\]\s*\Z", response) if isinstance(response, str) else None
    return {"workflow_version_id": m.group(1)} if m else {}
