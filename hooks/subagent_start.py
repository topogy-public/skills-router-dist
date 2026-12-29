#!/usr/bin/env python3
"""SubagentStart: start a subagent with the guidance the session-start trigger delivers.

Subagents never call load_guidance: the guidance server and the PostToolUse hook would
save their workflow, phase and deliveries as their orchestrator's, since a subagent runs
in the same session. So a subagent gets a short router block in place of the playbook,
and the session-start guidance under the session's saved workflow and phase. The rest
reaches it through the brief its orchestrator writes. Nothing is recorded as delivered:
what reaches a subagent is not in the orchestrator's context. Claude Code and Codex share
this hook's contract.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
import guidance  # under Codex, SessionStart has already synced the library these resolve
import lib

SUBAGENT_BLOCK = (
    "You are a subagent. Follow the router guidance below and the rules in your brief. "
    f"Do not call `{lib.LOAD_TOOL}`: the router gives subagents their guidance here, when "
    "they start, and injects the rest as `SKILLS_ROUTER` notes on your tool calls. Follow "
    "each note before your next action, even one that says a step was skipped, except "
    f"where a note says to call `{lib.LOAD_TOOL}`: never call it. Only the user can lift "
    "a gate."
)
# Claude Code shows only a preview of additionalContext over 10,000 characters, whatever
# SKILLS_ROUTER_INJECT_BUDGET is set to.
CONTEXT_CAP = 9000
CUT = "\n… (cut: the rest didn't fit)"


def session_start_guidance(inp, room):
    """What load_guidance("session-start") would return, in at most `room` characters,
    under the session's saved workflow and phase, which it leaves as they are."""
    m = lib.find_moment("session-start")
    flows = guidance.workflows()
    if not m or not (guidance.items_for(m) or lib.body_for(m) or flows):
        return ""
    saved = guidance.load_flow(inp.get("session_id"))
    flow, flow_via = guidance.saved_or_only(flows, saved)
    phase = (guidance.find_phase(flow, saved.get("phase")) or {}).get("key") \
        if flow and flow["key"] == saved.get("workflow") else None
    echo = guidance.echo(flows, flow, phase, flow_via, correctable=False) if flow else None
    # Without a saved or only workflow, say nothing about the parent's: under Codex none is saved.
    only = " (your only workflow)" if flow_via == "only" else ""
    intro = f"Your parent session is in the {flow.get('label') or flow['key']} workflow{only}." if flow else ""
    listing = guidance.workflow_listing(flows, intro) if flows else ""
    items = guidance.in_flow(guidance.items_for(m), m["id"], flow, phase)
    # The rules first, then as much of the workflow listing as still fits.
    text, _ = guidance.reply(m, items, guidance.context(inp.get("cwd")), room, echo,
                             retry_hints=False)
    if listing:
        text += f"\n\n{listing}"
    if len(text) <= room:
        return text
    # reply keeps the items to its budget; a moment's own text and the listing can overrun it
    return text[:room - len(CUT)] + CUT if room > len(CUT) else ""


def main():
    if os.environ.get("SKILLS_ROUTER_JUDGE"):
        return  # inside a judge's model call
    inp = lib.read_input()
    # SessionStart pins the session's verdict, so a mid-session access refresh can't
    # leave gates on while subagents lose the block that says not to call the tool.
    state = lib.load_state(inp)
    disabled = state["disabled"] if "disabled" in state else lib.router_disabled()
    if disabled or not lib.has_library():
        return
    marker = harness.hooks_active(harness.current_bundle()) if harness.UNDER_CODEX else ""
    head = f"<SKILLS_ROUTER actor=\"{lib.ACTOR}\">\n{SUBAGENT_BLOCK}"
    tail = "</SKILLS_ROUTER>"
    room = min(lib.INJECT_BUDGET, CONTEXT_CAP) - len(marker) - len(head) - len(tail) - 6
    block = "\n\n".join(p for p in (head, session_start_guidance(inp, room)) if p) + "\n" + tail
    lib.emit_context("SubagentStart", "\n\n".join(p for p in (marker, block) if p))
    lib.trace(inp, "SubagentStart", "injected", agent_type=inp["raw"].get("agent_type"), actor=lib.ACTOR)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # fail open: the subagent starts without the router's guidance
        sys.stderr.write(f"skills-router subagent_start: {exc}\n")
    sys.exit(0)
