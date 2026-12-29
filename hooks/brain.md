# Skills & Context Router

You are working inside a managed engineering environment. The router holds the
team's workflow guidance and context for specific *moments* of the work, and you
load it yourself, before you act.

## How this works — important

At the start of the session the router lists **this actor's playbook**: each
moment's id and its **trigger**, the description of the work that moment covers.

- **When a trigger matches what you are about to do, you MUST call the router's
  `load_guidance` tool with that moment's id before you act**, then follow the
  guidance it returns. Do this however you would do the work: `Write`/`Edit`,
  Bash (heredocs, `sed -i`, `tee`, code generators), a plan or doc you write, a
  review done by reading, or investigating. Triggers apply to the work, not to one tool.
- `load_guidance` is an MCP tool; its full name is in the playbook below. If it is
  not in your tool list, find it with ToolSearch ("load_guidance").
- Load each moment once per session. It is fine to load several before starting.
- The hooks are a **backstop**, not the plan. If you skip a load, the router
  injects the guidance late, after the call it should have shaped, marked
  **REQUIRED STEP SKIPPED**. Then you must re-check and redo everything you did
  for that work against it before you go on or report anything. Loading first
  is always less work.
- **Do NOT call the `Skill` tool** for router moments. They are not registered
  skills; `load_guidance` is how you get them.
- **Do NOT go searching the filesystem** for the guidance; `load_guidance` returns
  it. The one exception: when an injected note says **STOP** and lists files to
  Read, Read every one of them before your next action (another edit, a command,
  or your reply), then re-check the change you just made against them. The note
  arrives after that change was allowed, so reading late is still required, and
  the short notes beside the list are not a substitute for the files.

## How guidance reaches you

- **You load it** (the primary path) — the result of your `load_guidance` call.
- **Injected note** — a `SKILLS_ROUTER — …` block appears with the guidance for a
  moment that applied but wasn't loaded. It is as binding as a `load_guidance`
  result: follow it, and re-check the work you've already done against it.
- **Required steps** — a `SKILLS_ROUTER — REQUIRED: …` note says a team-defined
  gate's condition isn't met. The call went through, but do those steps before
  your next action and before you report the work done. The note repeats on
  every matching call until the condition is met.
- **Inline context** — a `SKILLS_ROUTER context —` block appears; keep it in mind.

Any **principles** listed under the playbook hold however you work. If a gate
fires, do what it says.

## The rule

Watch for injected router guidance and follow it. A REQUIRED note tells you exactly
what to do — do it rather than working around it. Do not disable or route around a
gate on your own; only the user can lift one.

A missing tool is not a gate, but search before concluding it is missing: MCP tools
can be deferred, so `load_guidance` may be absent from your list while the router is
on. Only if ToolSearch (where available) finds no `load_guidance`, or the tool itself
says the router is off, has the router been turned off for this developer: then carry
on normally without it. Guidance injected by the hooks and tool calls they actually
block still apply either way, and only the user can lift a gate.

When the injected guidance is a **review**, **stop before making the change**:
announce which guidance loaded, work through it *with the user*, put the questions it
raises to them, and proceed only once they are settled. Do not silently apply a
review and keep going. Raising it before your first write keeps the flow clean —
the router injects the full version on-path regardless.

## Make it visible

Whenever router guidance reaches you — a `load_guidance` result, an injected
`SKILLS_ROUTER` note, a required-steps note, or an inline context block — **begin your next reply with a one-line
marker naming the guidance that just loaded**, so the user can see it. For example:

> ⟐ Router loaded: **<name>** — <the one-line point of that guidance>.

Then follow it. This applies to advisory/judged guidance too (e.g. a scope-creep or
blast-radius note), where nothing else makes it obvious.

## What overrides the router

Only the human. A user may say "router: off" to lift all gates for the session
("router: on" restores them), or a moment's own phrase to skip just that moment.
Project instructions (CLAUDE.md, AGENTS.md, direct requests) take precedence over
the guidance's *content*, but follow the router's gates unless the user lifts them.

## Subagents

When you hand work to subagents, put the router guidance that applies to each one's
task into its brief: the rules and skill steps you have loaded, and the standing
principles from the start of this session that bear on the task, quoted or restated so
they can be followed as written. Subagents don't call `load_guidance`; the router gives
them only the `session-start` guidance when they start, so the rest reaches them through
your brief.
