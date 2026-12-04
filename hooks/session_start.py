#!/usr/bin/env python3
"""SessionStart: inject the router "brain" plus the resolved playbook.

Fires on startup|resume|clear|compact, so the router survives /clear and every
compaction (which is the only way injected context comes back verbatim). The
brain makes Claude a cooperative participant; the hooks remain the enforcement.
"""
import json
import os
import sys
import time

_STARTED = time.monotonic()
# Codex kills SessionStart at 15 s. Its waits share this budget, with margin to inject.
CODEX_BUDGET_S = 13

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness

# lib resolves the library when imported, so under Codex main() imports it only after
# syncing the library; under Claude Code the plugin installer has already put it in place.
if not harness.UNDER_CODEX:
    import guidance
    import lib


# Under Codex, the sign-in notice to show, as (developer text, model text).
_codex_sign_in = None
# Under Codex, how the first sync went when there was no library, as
# (library_sync status, the failed attempt's outcome). None when library_sync had one
# installed: if lib still finds none, that library can't be used.
_codex_first_sync = None

# What the developer sees when the router is off because there is no library.
CODEX_LIBRARY_UNREACHABLE = ("Topogy Router is off: your skills library couldn't be downloaded. "
                             "Check your network connection; the router will try again next session.")
CODEX_LIBRARY_NOT_INSTALLED = ("Topogy Router is off: your skills library couldn't be installed. "
                               "The router will try again next session.")
CODEX_LIBRARY_DOWNLOADING = ("Topogy Router is off for this session: your skills library is still "
                             "downloading and will be ready next session.")
CLAUDE_LIBRARY_NOT_SET_UP = ("Topogy Router is off: no skills library is installed. "
                             "Ask your admin to add the Topogy settings from the setup page.")
CLAUDE_LIBRARY_NOT_FETCHED = ("Topogy Router is off: your skills library hasn't downloaded yet. "
                              "Start a new session to try again.")
# Whether this run has written its one stdout object.
_emitted = False
# Under Codex, this install's fingerprint, taken once per run: the record and the marker
# must name the same install.
_bundle = None


def _codex_deadline():
    return _STARTED + CODEX_BUDGET_S


def _start_codex_sign_in():
    """Codex can't run the login skill, so with no usable sign-in this session starts one
    (or reuses the one in progress) and keeps its notice. Never raises."""
    global _codex_sign_in
    try:
        import codex_signin  # lazily: a failed import must not take SessionStart down

        data_dir = harness.plugin_data_dir()
        if not data_dir:
            return
        timeout = min(codex_signin.START_TIMEOUT_S, _codex_deadline() - time.monotonic())
        if timeout > 0:
            _codex_sign_in = codex_signin.session_start(data_dir, now=time.time(), timeout=timeout)
    except Exception:
        pass


def _sync_codex_library():
    """Under Codex the engine installs the library itself. A machine with none waits,
    briefly, for the first sync, unless it has no sign-in or Topogy said no; otherwise a
    due refresh runs detached and applies as soon as it lands. When the wait ends with no
    library, notes whether the sync failed or is still running. Never raises."""
    global _codex_first_sync
    try:
        import library_sync  # lazily: a failed import must not take SessionStart down

        data_dir = harness.plugin_data_dir()
        if not data_dir or not library_sync.available():  # e.g. Windows: no sync, stay quiet
            _codex_first_sync = (library_sync.BLOCKED, None)
            return
        if library_sync.installed(data_dir) is None:
            wait = min(library_sync.FIRST_SYNC_WAIT_S, _codex_deadline() - time.monotonic())
            _codex_first_sync = library_sync.first_sync(data_dir, wait)
        elif library_sync.due(data_dir, time.time()):
            library_sync.start_refresh(data_dir)
    except Exception as exc:
        _codex_first_sync = ("not_installed", repr(exc))


def _codex_before_library():
    """Under Codex, everything that has to happen before lib resolves the library."""
    global guidance, lib
    # First, before anything can fail or return early: a session that never reaches the
    # injection (router off, no library) must still not look like locked hooks.
    harness.record_hooks_ran(harness.codex_state_dir(), harness.plugin_version(), _codex_bundle())
    _start_codex_sign_in()
    _sync_codex_library()
    import guidance
    import lib


def _sign_in_notice(inp):
    """Installs the headers helper and returns the sign-in notice to show, if any, as
    (text for the developer, text for Claude). Never raises."""
    try:
        import signin  # lazily: a failed import must not take SessionStart down

        data_dir = signin.plugin_data_dir()
        if not data_dir:
            return None
        signin.install_helper(lib.PLUGIN_ROOT, data_dir)
        return signin.notice(data_dir, now=time.time(), session_id=str(inp.get("session_id") or ""),
                             source=inp.get("source"))
    except Exception as exc:
        lib._debug_note(f"sign-in notice failed: {exc!r}")
        return None


def _scope_ids(sc):
    """Every area and platform id with its label. Codex's load_guidance schema can't list
    them, since it must not change when the library does, so the playbook does."""
    lines = []
    for what, entries in (("areas", sc["areas"]), ("platforms", sc["platforms"])):
        if entries:
            ids = "; ".join(f"`{k}` ({v.get('label') or k})" for k, v in entries.items())
            lines.append(f"Ids for `{what}`, when paths alone don't show it: {ids}.\n")
    return "".join(lines)


def _codex_bundle():
    global _bundle
    if _bundle is None:
        _bundle = harness.current_bundle()
    return _bundle


def _no_library_notice(inp):
    """What to tell the developer when the router is off for want of a library, or None
    when the sign-in or Topogy's answer already explains it."""
    if harness.UNDER_CODEX:
        status = (_codex_first_sync or ("not_installed", None))[0]
        return {"blocked": None, "downloading": CODEX_LIBRARY_DOWNLOADING,
                "unreachable": CODEX_LIBRARY_UNREACHABLE}.get(status, CODEX_LIBRARY_NOT_INSTALLED)
    project = os.environ.get("CLAUDE_PROJECT_DIR") or inp.get("cwd")
    return CLAUDE_LIBRARY_NOT_FETCHED if lib.library_configured(project) else CLAUDE_LIBRARY_NOT_SET_UP


def _emit(text, system_message=None):
    """Under Codex, the marker leads the model's context on every path, alone when there is
    nothing else to say, so the MCP server's instruction can tell the hooks ran."""
    global _emitted
    if harness.UNDER_CODEX:
        marker = harness.hooks_active(_codex_bundle())
        text = f"{marker}\n\n{text}" if text else marker
    if text:
        lib.emit_context("SessionStart", text, system_message=system_message)
        _emitted = True
    elif system_message:
        lib.emit_notice(system_message)
        _emitted = True


def _emit_marker_after_error():
    """Codex only: the hooks did run, so a failed run must still carry the marker."""
    # Built by hand: the failure may have been lib failing to import.
    if harness.UNDER_CODEX and not _emitted:
        out = {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                      "additionalContext": harness.hooks_active(_codex_bundle())}}
        print(json.dumps(out))


def main():
    if os.environ.get("SKILLS_ROUTER_JUDGE"):
        return  # inside a judge's model call — stay silent
    if harness.UNDER_CODEX:
        _codex_before_library()
    inp = lib.read_input()

    sign_in_notice = _codex_sign_in if harness.UNDER_CODEX else _sign_in_notice(inp)

    # Decided once per session and pinned in its state: a background refresh can land
    # mid-session, and gates must not switch off under a playbook that was already
    # injected. Compaction keeps the session, so it keeps the pinned answer.
    state = lib.load_state(inp)
    if inp.get("source") != "compact" or "disabled" not in state:
        # Under Codex, out of time means off for this session; the next one asks again.
        state["disabled"] = lib.check_access(deadline=_codex_deadline() if harness.UNDER_CODEX else None)
        # With no library the router has nothing to serve: off, as when Topogy says no.
        state["no_library"] = not state["disabled"] and not lib.has_library()
        state["disabled"] = state["disabled"] or state["no_library"]
        lib.save_state(inp, state)
    if state["disabled"]:
        no_library = state.get("no_library")
        library_notice = _no_library_notice(inp) if no_library and inp.get("source") != "compact" else None
        if sign_in_notice:
            user_text, context_text = sign_in_notice
            _emit(context_text, system_message=user_text)
        else:
            _emit("", system_message=library_notice)
        detail = {}
        if no_library:
            status, outcome = _codex_first_sync or ((None, None) if not harness.UNDER_CODEX
                                                    else ("unusable", None))
            detail = {"reason": "no_library", "library_wait": status, "library_outcome": outcome}
        lib.trace(inp, "SessionStart", "disabled", source=inp.get("source"), actor=lib.ACTOR, **detail)
        return

    brain_path = os.path.join(lib.PLUGIN_ROOT, "hooks", "brain.md")
    brain = ""
    if os.path.exists(brain_path):
        with open(brain_path) as fh:
            brain = fh.read().strip()

    # With scoped guidance, list only the moments that have something for this
    # repo, and say what the router knows about it. Under Codex the git calls get only
    # what is left of the budget: past it, the session goes on without knowing its repo.
    units = guidance.context(inp.get("cwd"), deadline=_codex_deadline() if harness.UNDER_CODEX else None)
    repo = units[0]["repo"]
    has_guidance = bool(guidance.library())
    repo_line = ""
    if has_guidance:
        sc = guidance.scopes()
        areas = sorted(k for k, a in sc["areas"].items()
                       if any((loc.get("repo") or "").lower() == repo for loc in a.get("locations") or []))
        plats = sorted({p for a in sc["areas"].values() for loc in a.get("locations") or []
                        if (loc.get("repo") or "").lower() == repo for p in loc.get("platforms") or []})
        repo_line = (f"\nThis session's repo: {repo or '(not a git repo with a remote)'}"
                     + (f" — areas: {', '.join(areas)}" if areas else "")
                     + (f"; platforms: {', '.join(plats)}" if plats else "") + ".\n")
        if harness.UNDER_CODEX:
            repo_line += _scope_ids(sc)

    def relevant(m):
        items = guidance.items_for(m)
        if not has_guidance or not items:
            return not has_guidance or bool(lib.body_for(m))
        return any(guidance._repo_ok(it.get("scope") or {}, units[0]) or (it.get("scope") or {}).get("general")
                   for it in items)

    lines = []
    for m in lib.load_playbook():
        if not relevant(m):
            continue
        catch = m.get("catch", {}) or {}
        how = catch.get("regime", "?")
        lines.append(
            f"- `{m['id']}` — {lib.trigger_for(m).strip()} "
            f"[{m.get('enact','nudge')}/{m.get('mode','advise')}, {how}]"
        )
    table = "\n".join(lines) if lines else "- (no moments taken by this actor yet)"

    principles = [
        f"- {m['principle'].strip()}"
        for m in lib.load_playbook()
        if m.get("principle")
    ]
    principles_block = ""
    if principles:
        principles_block = (
            "\n\n## Principles (hold regardless of which tool you use)\n"
            + "\n".join(principles)
        )

    state = lib.load_state(inp)
    if inp.get("source") == "compact":
        # Compaction can drop guidance text that was delivered earlier, so let
        # both paths deliver it again. Gates satisfied by real actions
        # (`invoked`) stay satisfied. /clear starts a new session id anyway.
        state["injected"], state["delivered"], state["pull_denied"] = [], [], []
        lib.save_state(inp, state)
    already = ", ".join(state.get("invoked", []))
    already = f"\nSkills already invoked this session (gates satisfied): {already}." if already else ""

    ctx = (
        f"<SKILLS_ROUTER actor=\"{lib.ACTOR}\">\n"
        f"{brain}\n\n"
        f"## This actor's playbook — moments and their triggers\n"
        f"When a trigger matches what you are about to do, call `{lib.LOAD_TOOL}` "
        f"with {{\"moment\": \"<id>\"}} before you act, and follow what it returns.\n"
        f"{repo_line}"
        f"{table}"
        f"{principles_block}\n"
        f"{already}\n"
        f"</SKILLS_ROUTER>"
    )
    banner = f"Topogy Router loaded with the {lib.actor_display_name()} skills pack."
    warning = lib.compat_warning()
    if warning:
        banner += f" Warning: {warning}."
    if sign_in_notice:
        user_text, context_text = sign_in_notice
        banner += f"\n{user_text}"
        ctx += f"\n\n{context_text}"
    _emit(ctx, system_message=banner)
    lib.trace(inp, "SessionStart", "injected", moments=len(lines), source=inp.get("source"), actor=lib.ACTOR, library=lib.LIBRARY, compat=warning)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # fail open
        sys.stderr.write(f"skills-router session_start: {exc}\n")
        try:
            _emit_marker_after_error()
        except Exception:
            pass
    sys.exit(0)
