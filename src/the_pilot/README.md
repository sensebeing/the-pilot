# Module ownership

- `defaults.py`: universal built-in presets, `PIPELINE_STAGE_CONTRACTS`, `COORDINATOR_AGENTS` / `coordinator_cli_names`, host subpath constants, re-exported `PILOT_HOSTS` vocabulary, and project-neutral templates.
- `project.py`: pure overlay normalization and composition for explicit library callers.
- `profile.py`: durable user preference normalization and preset resolution.
- `compiler.py`: pure rendering and managed-document merges; no IO. It renders non-empty `scenes.guardrails` once inside the compiled profile block (above `SCENES_BEGIN`, never repeated per scene, clearing legacy `{{CUSTOM_GUARDRAILS}}` placeholders). It compiles the AGY `the-pilot` hook group (flat `SessionStart`/`PreInvocation`/`Stop` entries plus grouped `PreToolUse`/`PostToolUse` entries importing `INTERACTIVE_PICKER_HOOK_MATCHER` from `assets/runtime.py`), merges and strips the full `THE_PILOT_PROFILE` block in `~/.codex/AGENTS.md` (migrating existing `THE_PILOT_ORCHESTRATION` blocks or single legacy headings in place, and adapting the Codex profile block in `merge_codex_agents_md` with the Codex `request_user_input_async` + `clock.sleep` picker-hold rule above `SCENES_BEGIN` without changing `GEMINI.md` or shortcut templates), and strips or re-exports Turn Pilot's `UserPromptSubmit`/`Stop` `~/.codex/hooks.json` helpers (importing and re-exporting `CODEX_HOOK_EVENTS`, `is_codex_pilot_hook_command`, `is_codex_pilot_hook_entry`, `merge_codex_hooks_json`, and `has_codex_pilot_hooks` from `assets/runtime.py`) without reordering existing hooks or touching Codex trust configuration.
- `distill.py`: read-only sampling and pattern distillation across recent local agent chat logs (including modern Codex rollout `event_msg:item_completed` `UserMessage`/`AgentMessage` records with case-insensitive text block types), plus scene pipeline assessment of the installed profile and scene contracts. It filters machine-generated orchestration, account-switch recovery, Codex bootstrap/question-reply, and Dealer inbox messages and reuses `assets/runtime.py` command parsers to classify built-in commands (including `,rr` and `,loop`).
- `installer.py`: the sole owner of global installation, `self-update`, installation locking and artifact writes. For the default `$HOME/.gemini` install when `~/.codex` already exists, it also maintains `~/.codex/AGENTS.md` (full `THE_PILOT_PROFILE`) and `~/.codex/hooks.json` (`UserPromptSubmit`/`Stop`) symmetrically without creating missing `~/.codex/` directories or touching `~/.codex/config.toml`; `~/.claude/CLAUDE.md` retains `THE_PILOT_ORCHESTRATION` only. It removes obsolete installed project snapshots during apply and uninstall.
- `packaging.py`: the zero-dependency PEP 517/660 backend leaf (`requires = []`). It owns the controlled package file enumeration, the source and wheel tree digests, and wheel, editable and sdist builds outside the checkout. It never reads or writes `build/`, `dist/` or `*.egg-info`; only `installer.py` imports it.
- `assets/runtime.py`: the standalone runtime, copied unchanged on install, serving both Antigravity (`--host agy`) and Codex CLI (`--host codex`) via a thin host adapter over one state machine, one scene/shortcut catalog, and one dual-surface Orca delivery path (`DELIVERY_TARGET_KINDS = ("terminal", "chat")`, honoring `ORCA_CLI_COMMAND` in `orca_binary()`, verifying structured Orca Agent Chat sessions via `ORCA_AGENT_SESSION_ID` + `orca agent show` and submitting `gate=auto` via `orca agent send --id ... --text ... --json` without falling back to `orca terminal list` or emitting PTY OSC 7501 frames, and explicitly degrading non-auto-submit Chat turns via `_settle_chat_prefill_unsupported` so manual `,1`/`,2`/`,3` candidates stay persisted). It owns the `PILOT_HOSTS` vocabulary, the single Codex hooks registry validation, trust-coordinate preservation, merge, and status contract (`CODEX_HOOK_EVENTS`, `is_codex_pilot_hook_command`, `is_codex_pilot_hook_entry`, `merge_codex_hooks_json`, `has_codex_pilot_hooks`, shared by `compiler.py`, `installer.py`, and standalone `status` to report `codex_hooks` on the default `$HOME/.gemini` install when `~/.codex` exists), the single `HOST_QUESTION_TOOLS` / `adapt_guidance_for_host` host question-tool adaptation point (shared by `compiler.py`, `command_sync`, shortcut template adaptation prior to argument interpolation in `handle_prompt_entry`, `,loop`, and `Stop`), Codex `rollout-*.jsonl` projection into canonical steps (ignoring bootstrap `response_item` user messages, pairing `function_call` / `function_call_output` by `call_id`, projecting `compacted`/`ContextCompaction` to `CHECKPOINT`, and suppressing delivery on `turn_aborted`), one `_user_turn_entries` turn-indexing owner shared across prompt entry, Stop catch-up, and `confirm-delivery --host`, per-turn workspace shortcut discovery and validation, built-in `,rr` single-wave re-review and `,loop` bounded multi-wave convergence (including reserved aliases, optional session `state["loop"]`, one authoritative turn-entry transition shared by `PreInvocation`/`UserPromptSubmit` and strictly-newer `Stop` catch-up for exactly-once wave advancement—disarming the loop when catch-up cannot establish wave accounting—compaction re-injection, and `Stop` wave-cap enforcement on `"loop": "next"|"done"` tags), monotonic `Stop` turn-freshness validation (including dispatched-worker bypass frames), question receipt validation (stripping only leading `Created At`, `Completed At`, and `Duration` metadata header lines before parsing numbered or structured answers, and allowing pre-dispatch `INVALID` synchronous question calls with explicit invalid-argument provenance (`invalid_question_args` or host `error` starting with `invalid arguments:`) to be superseded only by a settled synchronous question in a strictly later `PLANNER_RESPONSE` step of the same turn while keeping schema-valid `INVALID` responses without that provenance blocking) with strict separation between unsettled question decisions (which block Turn Pilot suggestions and auto-submit) and physically open synchronous question pickers on the final planner step (the only Stop question condition that emits `blocked:kind=question` to Orca on AGY), plus a bounded once-per-turn Codex `Stop` hold guard (`ASYNC_QUESTION_WAIT_TOOLS` / `_async_question_waited_in_turn` / `waited_async_question_turn_id`) that returns a single `decision: "block"` when `unsettled_reason == "async_question"` has no subsequent `sleep`/`clock.sleep` call in the turn (failing open on `save_state` failure, `stop_hook_active`, `mode == "off"`, or dispatched workers), AGY-only stateless zero-lock `PreToolUse`/`PostToolUse` interactive-picker OSC 7501 guards (single authoritative `INTERACTIVE_PICKER_TOOLS` vocabulary and anchored `INTERACTIVE_PICKER_HOOK_MATCHER` covering synchronous question and permission pickers across both coordinators and dispatched workers, emitting `blocked:kind=question` before empty stdout on `PreToolUse` and `working` before `{}` on `PostToolUse`, and sharing `_native_osc_7501_enabled()` with `announce-boot` to yield PTY writes when `AGY_CLI_OSC7501=on`; Codex hooks never emit OSC frames), terminal lifecycle status and `agy` launch argument semantics, including host-aware pane resolution (`antigravity` or `codex`) and AGY's paired OSC 7501 activity and OSC 2 title write. It owns the single synchronous AGY Stop submission, Codex's detached post-Stop `deliver` submission (waiting for Stop exit and bounded `event_msg/task_complete` settle before sending and confirming in-process via shared `_settle_send_outcome` / `_confirm_accepted_delivery` helpers), post-Stop turn-start observation from the session and transcript, settlement of unconfirmed delivery (including late unfreeze of receiptless `delivery_status="unknown"` upon exact matching prompt entry in `_apply_turn_entry`) in the original pane, and keeping both `GEMINI.md` and `~/.codex/AGENTS.md` aligned on `pilot sync` and `,worker`. The package reuses its host and worker vocabularies, model preference validation and launch flag formatting, universal entry catalog, shortcut schema, comma command parsing/rendering and log rotation.
- `runtime.py`: subprocess adapter to the installed runtime (no second engine).
- `cli.py`: installer versus runtime command routing only.

Dependencies flow from the CLI to installer, compiler, profile, project and
defaults. `packaging.py` is a standard-library-only leaf that only `installer.py`
consumes. The standalone asset has standard-library dependencies only. Distill
validates the installed pipeline against the universal catalog. Package bootstrap
can load code from a verified checkout using Git provenance and update metadata.

Global artifacts are compiled with universal defaults. On `PreInvocation` (AGY) or
`UserPromptSubmit` (Codex), the runtime reads the nearest `.pilot/project.json` above
the active workspace and adds its entries and comma aliases to a copy of the installed
shortcut catalog. Profile template overrides apply to matching keys. A malformed overlay
leaves the base catalog available and records `project_overlay_invalid`. Legacy scene,
delivery and preset fields are tolerated by the workspace reader.

### Architecture workflow

`defaults.py` defines the universal pipeline contracts and scene templates.
Planning begins with a first-principles pre-gate: read the affected domain's
product/business goals, non-goals, and architecture simplicity truth first
(stating explicitly when absent), challenge the requirement form and legacy
paradigm (converging repeated same-cause fixes directly when root-fixable
within scope, or escalating cross-boundary/product trade-offs to Class B),
check advancing model capability and native platform capabilities, and
verify physical runtime prerequisites before drafting. It then derives the
post-change minimal domain model from the business goal,
including a single owner, authoritative entities and their relationships, one
state machine per lifecycle, target control loops and lanes, atomic writes, and
direct read projections. Before finalizing table mergers, retirements, or
lifecycle changes, inspect the actual schema and migration constraints
read-only. Check primary and unique key granularity, foreign key `ON DELETE`
behavior, and independent erasure or billing lifecycles. An extension
belongs in the authoritative entity's lifecycle or read projection. A
simplification or repair removes redundant tables, split state machines, and
cross-table side effects at their source. Moving a child table wholesale into
prefixed parent columns and a secondary status column or trimming only
peripheral tables leaves the core complexity intact. Plan review stays in the Coordinator session: it first challenges the problem
premise and deletable existing or copied legacy paradigms, then falsifies
proposed entities, state machines, adapters, and configuration before locking
architectural invariants, binding hard gates (merge-base/CI metrics and
reviewed complexity budgets), external contracts, and retirement targets. Recurring
issues or obsolete paradigms that can be root-fixed within the current module
and authorization scope converge directly as Class A; escalate to Class B via
the host question tool when root-fixing requires crossing authorization
boundaries, multi-module refactoring, or a schedule/product trade-off between
stopgap and paradigm root-fix.

`compiler.py` renders the built-in scenes and Orca handoff instructions for
installation. Delivery and closeout use the configured strategy and follow the
active repository's guidance, runbooks, ledgers and authorized skills. Workers may adapt
file organization and must preserve the reviewed model. Approval locks the
architectural invariants, binding hard gates (merge-base/CI metrics and
reviewed complexity budgets), external contracts, and retirement targets: while
preserving those invariants and binding gates, the Coordinator autonomously
decides engineering adjustments during implementation and review (such as
fixing review blockers, handling code-level constraints, and fine-tuning
non-gating file layout or code volume). The Coordinator reserves the host's
interactive question tool (`ask_question` on Antigravity; `request_user_input`
/ `request_user_input_async` on Codex CLI) for product trade-offs,
architectural invariant degradation (adding tables, state machines, or dual
tracks, or cancelling planned retirements), relaxing binding hard gates or
reviewed complexity budgets, or external/security/release boundary changes.
The Coordinator uses `ask`/`reply` to resolve architecture disagreements without
accepting dual tracks, sidecar tables or state machines, or Python wrappers and
formatting as substitutes for structural convergence. Tests tied to obsolete
process tables must move to domain entrypoints and authoritative entity state.

On `worker_done`, the Coordinator must never approve a merge without completing
dual-anchor three-step zero-based reconciliation and independent review;
however, deterministic `gate=auto` dispatches (launching independent review or
`guard review` after auditing the diff and whole module, sending blocking rework
back to the implementation worker, or directing the worker to land once review
is zero-blocker) execute in the same wakeup turn and yield with `scene=NONE`
to wait for `worker_done` instead of bouncing through an idle Turn Pilot scene
turn. Delivery and closeout contracts distinguish waiting on an in-flight worker
dispatch (`scene=NONE` permitted) from completed delivery with no in-flight
worker (where remaining closeout or worktree-release obligations must route to
`closeout-and-sync` rather than exiting with `scene=NONE`). Route
`architecture-re-review`, `deliver-and-verify`, or `closeout-and-sync` only when
the Coordinator needs local multi-step self-review/closeout or faces an
unconfirmed Class B trade-off. For non-heavyweight changes (single-module or
ordinary fault/alert fixes), `guard review` substitutes for the independent
reviewer and reuses its `GO` receipt at landing only when `the-guard` is enabled
and its engine satisfies `review_agents`—never run a receiptless same-engine
review worker followed by a cold second `guard review`, and fall back to the
configured `review_agents` reviewer when those prerequisites are unmet.
Heavyweight changes (cross-module, state-machine, schema, or 0→1) slice into
≤25 production files per wave, require Pattern-Wide Sweep plus failure-case
regression tests on rework, run parallel independent architecture review +
`guard review` without duplicating full reviews in the same engine, and default
rework rounds to incremental `guard review` (no repeated `--force` cold starts).
To raise effective Orca Run concurrency and cut first-round `NO-GO` rework and
waterfall waits, the compiled orchestration and scene contracts also enforce
four project-neutral rules within the existing byte budgets:
(1) cross-module or complex diagnosis fans out 2–4 read-only probe workers
(`--setup skip`, sliced by evidence surface, with evidence-only acceptance
criteria and no code/test edits) instead of serial main-session reading across
30+ files;
(2) cross-service or cross-client features land a minimal shared
contract/schema PR (≤10 files) to `main` first, then fan out 2–4 isolated
`new-child` module implementation worktrees (≤25 production files each) from
the updated `origin/main`;
(3) every implementation and rework worker dispatch spec includes 3–5
Pre-Mortem failure/concurrency/idempotency/boundary regression test cases
required before completion (read-only probes use evidence-only acceptance
instead), heavy build/integration verification may overlap in parallel with
read-only `guard review` once fast unit tests pass and commit, and Wave 2 may
start from the landed `main` SHA as soon as Wave 1 enters its deploy/E2E
window; and
(4) model selection stratifies by complexity—strong primary models for complex
architecture and concurrent state machines, and per-agent optional `fast` tier
models (`orchestration.worker_models.<agent>.fast`, configured via
`--worker-model AGENT:fast=MODEL[:EFFORT]` alongside default `AGENT=MODEL[:EFFORT]`,
supporting default-only, default+fast, or fast-only entries across AGY, Codex,
and Claude, rendered compactly in the executor clause and `,worker` hot-reload)
or deterministic scripts for read-only probes, documentation sync, deployment
observation, and mechanical test additions (falling back to the default tier
when `fast` is not configured).
Lightweight single-module deterministic fixes draft, self-review, freeze, and
dispatch the worker in one turn rather than splitting into three serial turns.
The `architecture-re-review` scene (and `,rr`) performs dual-anchor review:
reread both Anchor 0 (the initial review, original requirements, or design) and
the product/business goals, non-goals, and architecture simplicity truth;
inventory the current schema, state machines, subpackage responsibilities,
triggers, and read/write paths; then check each against the business goal from
first principles. Both Coordinator review and independent review (prioritized
by `review_agents`) audit paradigm fit and deletable complexity before local
details. Compare the implementation against Anchor 0 architectural invariants, binding
hard gates (merge-base/CI metrics and reviewed complexity budgets), retirement
targets, and the `main` baseline to catch unauthorized architectural
degradation, cancelled retirements, or relaxation of binding gates.
Reject table-count reductions that widen parent tables or add secondary status
columns while AST statements, state enums, control loops, and lanes fail to
shrink, as well as exceeding binding budgets, over-engineering, redundant
transitional adapters, adapters larger than the core substrate wrapped,
consumer-side duplicated legacy protocol shims or projections, and uncontracted
speculative columns, enums, or state machines. Send structural gaps back for
rework before delivery.

Before merging or rolling out migrations that backfill data, tighten
constraints, or drop tables or columns, run a read-only check for orphan rows,
deferred foreign keys, and historical enum or version values in the target
environment. Record the unverified scope when that environment is inaccessible.

In `closeout-and-sync`, once documentation/ledger sync, authorized closeout
receipts, and worker/worktree cleanup are clear, the final summary report
appends a 1–2 sentence first-principles closure verdict that cannot be satisfied
by claiming this turn added no patch—it must step outside the current diff and
ask whether upstream or downstream subsystems show repeated fixes in the last
30 days, overloaded semantics, or legacy mechanisms ready for whole-block
retirement. Emit `scene=NONE` only when no such debt remains and the paradigm
has converged; otherwise explicitly list remaining paradigm debt and offer a
root-fix `plan-and-orchestrate` (`gate=pause`) option.

### Automatic updates

`pilot self-update` serializes source updates, global skill symlink synchronization,
and project-neutral artifact recompilation while preserving `profile.json` preferences.
The CLI can use a newer clean `~/the-pilot` main checkout immediately. Persisted
`installed_sha` and `installed_tree_digest` keep the uv tool bundle aligned with
the checkout, including after an external pull or a missing launcher.

A uv tool update is a two-stage transaction. `installer.py` first builds a wheel
in-process from the checkout's controlled files and requires its package tree
digest to equal the checkout digest; no subprocess touches the launcher during
that stage, so an unbuildable or inconsistent checkout leaves the live
`~/.local/bin/pilot` intact. Only the verified wheel reaches the single
`uv tool install --force <wheel>` call, after which the launcher and installed
package digest are checked again. A failed command raises `SetupError` carrying
its exit status or timeout plus the tail of its `stderr` (or `stdout`), so
`auto_update.json` and `auto_update.log` record the real cause.

For the default Gemini root, the compiler renders the managed shell startup
block and the installer owns startup file selection. The block defaults
`AGY_CLI_OSC7501` to `off` and forwards interactive `agy` arguments to the
installed runtime's internal `announce-boot` entry point before launching it.
An initial prompt emits `working`, an explicit resume without a prompt emits
`done`, and a fresh promptless launch emits no frame. Orca can then wait for
`agy` to take the foreground before delivering the initial input for a fresh
session. One-shot commands and `AGY_CLI_OSC7501=on` skip the boot announcement.
Account-switch recovery can call the same entry point before invoking `env agy`.
`apply` (including `self-update`'s upgrade) manages `~/.zshenv` and any
existing `~/.bash_profile`, `~/.bashrc`, or `~/.profile`. `status` reports
shell block drift, and `uninstall` strips the block while retaining each file,
its permissions, and any symlink. A skill root supplied to
`self-update --home-dir` leaves shell ownership tied to the default Gemini root.

`SessionStart` announces the initial pane state and performs best-effort,
24-hour-throttled pruning of stale `session-*.json` and `session-*.lock` files
older than 14 days in `STATE_DIR` via the shared `_file_lock` protocol (which
verifies pathname `(st_dev, st_ino)` after `flock` and retries when detached,
leaving missing `STATE_DIR` untouched), and `PreToolUse`/`PostToolUse`
run the stateless interactive-picker OSC 7501 guard without acquiring locks,
touching session state, or triggering local engine sync. The PreInvocation and eligible
Stop hooks request a local engine sync before
evaluating the turn. This sync can repair drifted installed artifacts even when
the runtime matches the checkout. If the engine changes, the hook runs the
updated standalone `runtime.py` once for the current event. A detached
`--local-only` repair preserves the six-hour remote-check timestamp.
`pilot status --json` exposes the persisted result.

The installer alone schedules maintenance. Successful install and runtime
mutations can request it, as can eligible hook syncs. Inspection commands
read the current install and update status. A redirected Gemini root can
repair its own artifacts and Gemini skill links. Home-wide tool and skill
maintenance requires the default Gemini root or an explicit
`self-update --home-dir` override.

Runtime and updater events go to `state/pilot.log` and `state/auto_update.log`.
Each writer serializes rotation and append and keeps one `.1` archive.
