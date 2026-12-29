#!/usr/bin/env python3
"""PreToolUse: catch deterministic/hybrid moments on this tool call and enact.

Enact modes:
  force  + block  -> allow the tool call, and until the clear-condition is met
                     push a REQUIRED note on every matching call (the how-to on
                     the first). The router never denies a call: Claude Code
                     shows a deny as a red hook error.
  force  + ask    -> ask the person to approve the call (a permission prompt).
  inline / advise -> allow, inject the skill body (dynamic-load) the first time the
                     path is taken, then a terse reminder thereafter.
  nudge           -> allow, attach a short reminder.
  pull            -> Claude should already have loaded this moment's guidance
                     itself (load_guidance) when its trigger matched. If it
                     hasn't, allow the call and push the guidance in like inline,
                     with a note that the load was skipped and the work so far
                     must be re-checked against it. A pull never denies.

Besides moments, a phase of the session's workflow may carry a `leave_catch`: a call that
usually means the phase is over. The first match in a task pushes the phase's leaving items
and the call that moves on. It never moves the phase itself.

Clear-condition is a precondition predicate (world-state) when present, else the
paired skill being invoked. Shadow (global or per-moment) never denies. Any error
fails open (allow).
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guidance
import lib

READ_FIRST_RESERVE = 1200  # room kept for the read-these-files directive


def run_precondition(moment, inp):
    pc = moment.get("precondition") or {}
    cmd = pc.get("check")
    if not cmd:
        return True, ""
    env = dict(os.environ)
    env["SR_PLUGIN_ROOT"] = lib.PLUGIN_ROOT
    env["SR_LIBRARY"] = lib.LIBRARY
    env["SR_FILE_PATH"] = inp.get("file_path", "") or ""
    env["SR_CWD"] = inp.get("cwd", "") or ""
    for key, val in pc.items():
        if key == "check":
            continue
        env["SR_" + key.upper()] = ",".join(map(str, val)) if isinstance(val, list) else str(val)
    try:
        res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=30, env=env)
    except Exception:
        return True, ""  # fail open
    return res.returncode == 0, (res.stdout.strip() or res.stderr.strip())


def leaving(inp, state):
    """(flow, phase, next phase) when this call matches the session phase's leave_catch and
    that hasn't fired in this task, else None. Subagents are left out: moving the phase is
    the dispatching agent's call to make."""
    if inp.get("raw", {}).get("agent_id"):
        return None
    saved = guidance.load_flow(inp.get("session_id"))
    flow, _ = guidance.saved_or_only(guidance.workflows(), saved)
    if not flow or flow["key"] != saved.get("workflow"):
        return None
    phase = guidance.find_phase(flow, saved.get("phase"))
    after = guidance.next_phase(flow, saved.get("phase"))
    catch = (phase or {}).get("leave_catch")
    # tool_call_matches skips a blank or unknown matcher, so one bad entry would match far
    # more calls than meant.
    if not (after and isinstance(catch, dict) and catch
            and all(k in lib.MATCH_KEYS and isinstance(v, str) and v for k, v in catch.items())):
        return None
    if f"{flow['key']}/{phase['key']}" in state["leave_caught"]:
        return None
    try:
        matched = lib.tool_call_matches(catch, inp)
    except Exception as exc:  # a bad pattern must not cost the call its other guidance
        sys.stderr.write(f"skills-router gate: leave_catch of '{phase['key']}': {exc}\n")
        return None
    return (flow, phase, after) if matched else None


def main():
    if os.environ.get("SKILLS_ROUTER_JUDGE"):
        return  # inside a judge's model call — do not re-route
    inp = lib.read_input()
    if lib.already_handled(inp, "gate"):
        return
    tool = inp.get("tool_name", "") or inp.get("action", "") or "this action"
    state = lib.load_state(inp)
    if state.get("bypass") or state.get("disabled"):
        return
    # Moments whose guidance reached Claude before this call, in this task or an earlier one.
    seen = set(state["loaded"]) | set(state["injected"])

    ask_reasons, notes = [], []
    fresh = []  # inline moments injecting for the first time on this call
    missed = []  # pull moments Claude didn't load itself; pushed on this call
    required = []  # (moment, note, first-time how-to or None, first_time) for block gates
    scoped = []  # (moment, guidance.yaml items) to push on this call
    units = None  # this call's guidance context, built on first need
    dirty = False

    def skipped_pull(m, shadow):
        # Shadow observes only: the guidance is still pushed, but without the
        # REQUIRED STEP SKIPPED preamble, and traced as what enforcement would do.
        if shadow:
            lib.trace(inp, "PreToolUse", "would-block-pull", moment=m["id"], tool=tool)
        else:
            missed.append(m["id"])

    for m in lib.load_playbook():
        catch = m.get("catch", {}) or {}
        if catch.get("event") != "PreToolUse":
            continue
        if catch.get("regime") not in ("deterministic", "hybrid"):
            continue
        if not lib.tool_call_matches(catch.get("match"), inp):
            continue
        if m["id"] in state.get("skipped", []):
            lib.trace(inp, "PreToolUse", "skipped", moment=m["id"], tool=tool)
            continue

        enact = m.get("enact", "nudge")
        eff_shadow = lib.SHADOW or bool(m.get("shadow"))
        first_time = m["id"] not in state["injected"]
        body = lib.body_for(m)          # full guidance, for inline injection
        summary = lib.summary_for(m)    # concise directive, for an ask or REQUIRED note

        # Scoped guidance (guidance.yaml): what matters is which items this call's
        # file reaches that haven't reached Claude yet. None: silent. Some: pushed,
        # and for a pull moment flagged as a load Claude skipped.
        items = guidance.items_for(m) if enact in ("pull", "inline") else []
        if items:
            items = guidance.in_session_flow(items, m["id"], inp.get("session_id"))
            if units is None:
                fp = inp.get("file_path")
                units = guidance.context(inp.get("cwd"), [fp] if fp else [])
            new, _ = guidance.select(items, units, exclude=state["delivered"])
            if not new:
                continue
            if enact == "pull":
                skipped_pull(m, eff_shadow)
            scoped.append((m, new))
            continue

        # Pull: once delivered (by either path) the gate stays silent. Not yet
        # delivered: push it in like inline.
        if enact == "pull":
            if not first_time or not body:
                continue
            skipped_pull(m, eff_shadow)
            fresh.append(m)
            continue

        # Inline: dynamic-load the skill body when the path is taken; never blocks.
        # First-time guidance is collected and sized together after the loop.
        if enact == "inline":
            # No body: nothing to follow, e.g. every item was filtered out as unassigned.
            if not body:
                continue
            if first_time:
                fresh.append(m)
            else:
                notes.append(f"SKILLS_ROUTER: '{m['id']}' still applies — keep following its guidance.")
                lib.trace(inp, "PreToolUse", "inject-repeat", moment=m["id"], tool=tool)
            continue

        # Determine whether the gate is satisfied.
        if m.get("precondition"):
            met, why = run_precondition(m, inp)
            if met:
                lib.trace(inp, "PreToolUse", "satisfied-precondition", moment=m["id"], tool=tool)
                continue
        else:
            why = None
            invocable = [s["id"] for s in m.get("skill_objs", []) if s.get("invoke")]
            if invocable:
                pending = [s for s in invocable if s not in state["invoked"]]
                if not pending:
                    lib.trace(inp, "PreToolUse", "satisfied", moment=m["id"], tool=tool)
                    continue
            elif not first_time:
                # Body-inject review gate: satisfied once its guidance has been shown.
                lib.trace(inp, "PreToolUse", "satisfied-ack", moment=m["id"], tool=tool)
                continue

        if enact == "force" and m.get("mode") in ("block", "ask"):
            if eff_shadow:
                notes.append(f"SKILLS_ROUTER (shadow): would block this {tool} for '{m['id']}'"
                             + (f" — {why}" if why else "") + ".")
                lib.trace(inp, "PreToolUse", "would-block", moment=m["id"], tool=tool, why=why)
                continue
            override = m.get("override", "router: off")
            if m.get("mode") == "ask":
                reason = f"Moment '{m['id']}' ({lib.trigger_for(m)})"
                reason += f": {why}. " if why else ". "
                if first_time and summary:
                    reason += ("What to do (guidance, not a skill to call — do NOT use the Skill tool): "
                               f"{summary} Then retry this {tool}. ")
                else:
                    reason += f"Complete the steps for '{m['id']}', then retry this {tool}. "
                reason += f'To bypass once, the user can say "{override}" (or "router: off" for the session).'
                ask_reasons.append(reason)
                lib.trace(inp, "PreToolUse", "ask", moment=m["id"], tool=tool, why=why)
                if first_time:
                    state["injected"].append(m["id"]); dirty = True
                break  # one prompt at a time, in priority order — the next retry hits the next
            note = (f"SKILLS_ROUTER — REQUIRED: '{m['id']}' ({lib.trigger_for(m)})"
                    + (f": {why}" if why else "") + ". This call was allowed, but the "
                    f"steps for '{m['id']}' are not done. Do them before your next action "
                    "and before you report the work done, and re-check what this call did "
                    "against them. Only the user can lift this "
                    f'("{override}", or "router: off" for the session).')
            required.append((m, note, summary if first_time else None, first_time))
            lib.trace(inp, "PreToolUse", "require", moment=m["id"], tool=tool, why=why)
        else:
            notes.append(f"SKILLS_ROUTER: '{m['id']}' applies — follow its guidance before continuing"
                         + (f" ({why})" if why else "") + ".")
            lib.trace(inp, "PreToolUse", "nudge", moment=m["id"], tool=tool, why=why)

    # An asked call carries no context, so first-time guidance waits for the
    # retry rather than being marked injected and lost.
    stopping = bool(ask_reasons)
    # Likewise a block gate's notes: an ask drops them, so a gate counts as shown
    # only when they go out. A how-to shares the injection budget: in full if it
    # fits, else with skill bodies as paths to Read, else it waits for the next
    # matching call and the gate stays unshown.
    for m, note, how, first_time in ([] if stopping else required):
        if how:
            room = lib.INJECT_BUDGET - sum(len(n) + 1 for n in notes)
            prefix = "\nWhat to do (guidance, not a skill to call — do NOT use the Skill tool): "
            fits = [t for t in (how, lib.pointer_body_for(m))
                    if t and len(note) + len(prefix) + len(t) <= room]
            if fits:
                note += prefix + fits[0]
            else:
                first_time = False
        notes.append(note)
        if first_time:
            state["injected"].append(m["id"])
            dirty = True

    # Several moments can match one call, and they share one injection budget:
    # full text if it all fits, else skill bodies become paths to Read, else the
    # overflow defers to the next matching call (left un-injected so it fires again).
    pushed, to_read = [], []
    if fresh and not stopping:
        header = "SKILLS_ROUTER — guidance for '{}' (read and follow; nothing to invoke):\n\n"
        room = lib.INJECT_BUDGET - sum(len(n) for n in notes)
        full = [header.format(m["id"]) + lib.body_for(m) for m in fresh]
        if sum(map(len, full)) <= room:
            chosen, decision = full, "inject"
        else:
            chosen = [header.format(m["id"]) + lib.pointer_body_for(m) for m in fresh]
            decision = "inject-pointer"
            room -= READ_FIRST_RESERVE
        for m, text in zip(fresh, chosen):
            if len(text) > room:
                notes.append(f"SKILLS_ROUTER: '{m['id']}' also applies — its guidance loads on your next matching call.")
                lib.trace(inp, "PreToolUse", "inject-deferred", moment=m["id"], tool=tool)
                continue
            room -= len(text)
            notes.append(text)
            if decision == "inject-pointer":
                to_read += [lib.skill_body_path(s) for s in m.get("skill_objs", []) if s.get("body")]
            state["injected"].append(m["id"]); dirty = True
            pushed.append(m["id"])
            lib.trace(inp, "PreToolUse", decision, moment=m["id"], tool=tool, source="push",
                      skills=[s["id"] for s in m.get("skill_objs", []) if s.get("body") or s.get("description")])

    # Scoped items share what's left of the budget. Skill bodies go as paths to
    # Read; items that don't fit stay undelivered and come on the next call.
    if scoped and not stopping:
        room = lib.INJECT_BUDGET - sum(len(n) + 1 for n in notes) - READ_FIRST_RESERVE
        for m, new in scoped:
            # Two moments can share items: skip what an earlier batch on this call
            # rendered. Its overflow stays eligible.
            new = [i for i in new if i["id"] not in state["delivered"]]
            if not new:
                continue
            text, delivered, overflow = guidance.render(m["id"], new, {}, units, room, inline_bodies=False)
            if not delivered:
                notes.append(f"SKILLS_ROUTER: '{m['id']}' also applies — its guidance loads on your next matching call.")
                lib.trace(inp, "PreToolUse", "inject-deferred", moment=m["id"], tool=tool)
                continue
            room -= len(text) + 1
            notes.append(text)
            state["delivered"] += [i["id"] for i in delivered]
            if m["id"] not in state["injected"]:
                state["injected"].append(m["id"])
            dirty = True
            pushed.append(m["id"])
            to_read += [os.path.join(lib.LIBRARY, i["body"]) for i in delivered if i["_skill"] and i.get("body")]
            lib.trace(inp, "PreToolUse", "inject-pointer" if to_read else "inject", moment=m["id"],
                      tool=tool, source="push", items=len(delivered), deferred=len(overflow),
                      skills=[i["id"] for i in delivered if i["_skill"]])

    left = None if stopping else leaving(inp, state)
    if left:
        flow, phase, after = left
        if units is None:
            fp = inp.get("file_path")
            units = guidance.context(inp.get("cwd"), [fp] if fp else [])
        head = (f"SKILLS_ROUTER — you are leaving {guidance._name(phase)}. "
                f"Call {guidance.call_phase(after['key'])} now")
        room = lib.INJECT_BUDGET - sum(len(n) + 1 for n in notes) - READ_FIRST_RESERVE
        new, _ = guidance.select(guidance.phase_items(guidance.LEAVING, flow, phase["key"]), units,
                                 exclude=state["delivered"])
        # What doesn't fit stays undelivered and comes with the phase change.
        text, sent, _ = guidance.render(guidance.LEAVING, new, {}, units, room, inline_bodies=False,
                                        title=f"{head}, and finish these before you hand the work over:")
        notes.append(text if sent else f"{head}.")
        state["leave_caught"].append(f"{flow['key']}/{phase['key']}")
        state["delivered"] += [i["id"] for i in sent]
        dirty = True
        bodies = [os.path.join(lib.LIBRARY, i["body"]) for i in sent if i["_skill"] and i.get("body")]
        to_read += bodies
        if sent:
            pushed.append(guidance.LEAVING)
            lib.trace(inp, "PreToolUse", "inject-pointer" if bodies else "inject", moment=guidance.LEAVING,
                      tool=tool, source="push", items=len(sent), skills=[i["id"] for i in sent if i["_skill"]])
        else:
            lib.trace(inp, "PreToolUse", "nudge", moment=guidance.LEAVING, tool=tool)

    if to_read:
        # The call this guidance rides on has already been allowed, so ask for
        # the reads before the agent's next action and a re-check of this one.
        files = "\n".join(f"  - {p}" for p in dict.fromkeys(to_read))
        notes.insert(0, (
            "SKILLS_ROUTER — STOP. Before your next action (another edit, a command, "
            "or your reply), Read each of these files. They hold the guidance for the "
            "moments below, and the notes below are not a substitute for them:\n"
            f"{files}\n"
            "Then re-check the change you just made against them and fix anything "
            "that doesn't conform.\n"
        ))
    skipped = [i for i in dict.fromkeys(missed) if i in pushed]
    # A moment Claude already had this session (a pull for another path, or an earlier
    # task) gets a plain reminder: the strong note is for guidance it has never seen.
    repeated = [i for i in skipped if i in seen]
    if repeated:
        ids = ", ".join(f"'{i}'" for i in repeated)
        notes.insert(0, (
            f"SKILLS_ROUTER — the {ids} guidance applies to this new work too. It reached you "
            f"earlier in this session, but you started this work without calling {lib.LOAD_TOOL} "
            "for it, so the router has delivered it below. Follow it before your next action and "
            "check what you have done so far for this work against it.\n"
        ))
    first_miss = [i for i in skipped if i not in repeated]
    if first_miss:
        ids = ", ".join(f"'{i}'" for i in first_miss)
        notes.insert(0, (
            f"SKILLS_ROUTER — REQUIRED STEP SKIPPED. You started work that the {ids} "
            f"trigger covers without calling {lib.LOAD_TOOL} first, as the playbook "
            "requires. The router has delivered that guidance below instead. It is not "
            "optional and not background: before your next action, and before you give "
            "any findings, answer or summary, follow it and re-check everything you have "
            "done or concluded so far for this work against it, redoing what doesn't "
            "conform. Next time a trigger matches, load its guidance before you act.\n"
        ))
    for i in skipped:
        lib.trace(inp, "PreToolUse", "missed-pull", moment=i, tool=tool)

    if dirty:
        lib.save_state(inp, state)
    if ask_reasons:
        lib.emit_ask(" ".join(ask_reasons))
    elif notes:
        notice = None
        if pushed:
            ids = ", ".join(f"'{i}'" for i in pushed)
            notice = f"Router: injected the {ids} guidance on this {tool}."
        lib.emit_context("PreToolUse", "\n".join(notes), system_message=notice)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # fail open
        sys.stderr.write(f"skills-router gate: {exc}\n")
    sys.exit(0)
