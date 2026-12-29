---
name: the-pilot
description: Install, customize, distill from 7-day chat history, upgrade, remove, and operate scene-based Turn Pilot in Orca (inspect modes, switch worker priority, edit shortcuts, sync scenes, and recover ambiguous delivery).
---

# The Pilot

Run `pilot status --json` first. For installation, interactive four-dimension
onboarding and customization, 7-day chat distillation setup, upgrades, or
removal, read [setup and onboarding](references/setup.md). Inspect `pilot --help`
and subcommand help for current argument syntax.

- `,mode status|gate|confirm|off` or `pilot mode <mode>` controls automatic turns.
- `,worker [agy|codex|claude|cc|status]` (alias `,agent`) or `pilot worker <target>`
  changes durable executor priority. Existing sessions load it on the next turn.
- `,1`, `,2`, `,3 [context]` select the visible next-step candidates.
- `,rr [focus]` runs a single-wave Anchor 0 re-review in the active main session and clears any active `,loop` state.
- `,loop [1-5] [goal]` arms bounded multi-wave convergence (default `3` waves, max `5`); `,loop status` inspects progress and `,loop off` (aliases `stop`, `cancel`) disarms it. Loop state persists across ordinary `{"scene": "NONE"}` worker waits and re-injects `<pilot_loop_context>` on wave entry or compaction.
- `pilot sync` refreshes scene guidance in `GEMINI.md` and (on the default install when `~/.codex/AGENTS.md` has managed scenes markers) `~/.codex/AGENTS.md` after editing installed scene files.
- `pilot set <shortcut> <template>` persists a shortcut template preference.
- `pilot distill [--days 7] [--max-sessions 80] --json` scans the last 7 days of
  local agent chat logs (Antigravity, Claude Code, Codex, Cursor) to identify
  recurring user input patterns and recommend scenes, guardrails or shortcuts.
  It also assesses the installed scene pipeline, including stage completeness,
  per-stage deliverables and exit quality bars, transition continuity, and
  whether custom scenes or guardrails add machinery without independent value.
- `pilot log` inspects recent runtime events.
- `,pilot recover` explicitly recovers an ambiguous delivery only after
  checking what the previous send actually did. Never blindly replay a send.
  Pre-rename `,autopilot recover` remains accepted for open sessions.

The model owns scene and intent decisions; the runtime owns mechanical delivery,
question settlement, turn limits and session locking. Visible `,1` / `,2` lines
are human display only. The single trailing structured JSON comment is the sole
execution source, parsed with `json.loads`:
`<!-- pilot: {"scene": "<场景名>", "gate": "auto|pause", "1": "<主推文本>", "2": "<备选文本>"} -->`.
Omit optional alternatives when absent. When `,loop` is active, the tag may include
`"loop": "next"` (only with `"scene": "plan-and-orchestrate"`) to advance to the
next wave under the runtime's hard wave cap, or `"loop": "done"` (only with
`"scene": "NONE"`) to finish convergence and clear loop state. For no next step, use
`<!-- pilot: {"scene": "NONE"} -->` (the `scene=NONE` shorthand and
pre-rename `<!-- autopilot: ... -->` tags are also accepted). Earlier prose
and code examples are not candidates.
When a Class B design or boundary choice needs user approval, proactively call
the host's interactive question tool (`ask_question` on Antigravity;
`request_user_input` / `request_user_input_async` on Codex CLI) with clear
context, option trade-offs, and recommendation rationale instead of listing
options in plain text behind `gate=pause`. On Codex CLI, after calling
`request_user_input_async` with no parallel authorized work, keep the turn and
interactive picker open with a bounded `clock.sleep` (which wakes immediately on
reply) rather than ending immediately with `scene=NONE`; Codex `Stop` also
enforces a bounded once-per-turn hold if `clock.sleep` was skipped.
Do not invent authorization from a scene or change existing write safety gates.
In Orca Agent Chat sessions (`ORCA_STRUCTURED_SESSION=1` / `ORCA_AGENT_SESSION_ID`) across both Antigravity and Codex, `gate=auto` turns verify the live chat binding via `orca agent show` and submit through `orca agent send` using the same delivery state machine (with zero terminal fallback or PTY OSC 7501 output). Because Orca CLI has no chat composer draft/prefill API, `confirm`, `gate=pause`, and turn-cap turns degrade explicitly (`chat_prefill_unsupported`) while persisting `,1`/`,2`/`,3` candidates for manual selection.

Runtime commands select the installation with `THE_PILOT_GEMINI_DIR`.
For tests use a temporary root. Never use real user directories as fixtures.
Global files stay project-neutral. `PreInvocation` (Antigravity) and
`UserPromptSubmit` (Codex CLI) read the nearest `.pilot/project.json` above the
active workspace and apply its shortcut entries and comma aliases in memory for
that turn. Follow the repository's instructions, runbooks and authorized skills
for delivery and closeout.
Re-running `pilot apply` preserves the installed `profile.json` preferences.
Use `pilot apply --upgrade` to recompile and remove any obsolete project snapshot.
The Pilot does not dispatch network work or run background Dealer daemons.

## Automatic updates

Eligible hooks can hot-sync the installed engine from a clean local checkout and
schedule a background update on a six-hour cooldown. Use `pilot status --json`
for update results. Set `THE_PILOT_DISABLE_AUTO_UPDATE=1` to disable background checks.
