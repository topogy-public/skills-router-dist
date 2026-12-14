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
import collections
import hashlib
import os
import re
import subprocess
import time

import lib

PULL_BUDGET = int(lib._setting("SKILLS_ROUTER_PULL_BUDGET", "60000"))
SCOPE_KEYS = ("repo", "platform", "area", "module")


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


def scopes():
    s = lib._load_yaml("scopes.yaml")
    return {"areas": s.get("areas") or {}, "platforms": s.get("platforms") or {}}


def items_for(moment):
    """The items a moment delivers, or [] when the library has none for it (the
    moment then runs on its own runs/context, as before guidance.yaml existed).
    A moment's own runs/context ride along as one general item."""
    items = [it for it in library() if moment["id"] in (it.get("moments") or [])]
    if items:
        legacy = lib.body_for(moment)
        if legacy:
            items.insert(0, {"id": f"moment:{moment['id']}", "scope": {"general": True},
                             "category": "", "text": legacy, "_skill": False})
    return items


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
    unmatched items in this context's repos by the key that would unlock them."""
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


def render(moment_id, matched, hints, units, budget, inline_bodies):
    """Render matched items into at most `budget` chars, specific tier first,
    grouped by category. Returns (text, delivered items, overflow items)."""
    lines = [f"SKILLS_ROUTER — guidance for '{moment_id}' ({describe(units)}). Follow it for this work.", ""]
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


# --- delivery marker -------------------------------------------------------
# The MCP server can't see the session, so it appends the indices of the items
# it delivered and the PostToolUse hook records them. Indices keep it short; the
# generation, a hash of the item ids in order, makes the hook decode them only
# against the library they were counted in, since a sync or an update can land
# in between. A marker without one decodes to nothing: only the moment is recorded.

def _generation(items):
    return hashlib.sha256("\n".join(str(it.get("id")) for it in items).encode()).hexdigest()[:12]


def marker(delivered):
    items = library()
    index = {it["id"]: n for n, it in enumerate(items)}
    nums = sorted(index[i["id"]] for i in delivered if i["id"] in index)
    return f"[router-delivered g={_generation(items)}: {','.join(map(str, nums))}]"


def parse_marker(text):
    m = re.search(r"\[router-delivered g=([0-9a-f]+): ([\d,]*)\]", text or "")
    items = library()
    if not m or m.group(1) != _generation(items):
        return []
    return [items[int(n)]["id"] for n in m.group(2).split(",") if n and int(n) < len(items)]
