#!/usr/bin/env python3
"""Single-file Turn Pilot runtime for Antigravity + Orca.

The engine is deliberately small and mechanical:

* PreInvocation expands `,mode`, `,1`/`,2`/`,3`, custom `,` commands and the
  short entry commands, then records whether the new turn was auto-submitted.
* Stop reads the trailing structured suggestion tag and stores the candidates.
  It pre-fills a draft or submits it once and settles the receipt before returning.
* Everything durable lives in `profile.json` (preferences) and a per-session
  JSON file (conversation turn state). No delivery ledger, no install marker.

Global settings come from the installation. Repository shortcuts come from
the active workspace and live only for the current PreInvocation.
"""
from __future__ import annotations

import argparse
import copy
import errno
import fcntl
import hashlib
import json
import os
import select
import shlex
import signal
import stat
from collections.abc import Collection, Mapping, Sequence
from contextlib import contextmanager
from functools import cache
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Literal, TypeGuard


PILOT_SUBDIR = Path("config") / "the-pilot"
LEGACY_AUTOPILOT_SUBDIR = Path("config") / "autopilot"
PROFILE_BLOCK_HEADING = "## 个人研发状态机与 Turn Pilot 规范"
LEGACY_PROFILE_BLOCK_HEADING = "## 个人研发状态机与 Turn Autopilot 规范"


def _env_value(primary: str, legacy: str) -> str:
    """Read the canonical environment variable, then its legacy fallback."""
    return os.environ.get(primary, "").strip() or os.environ.get(legacy, "").strip()


def _gemini_dir() -> Path:
    override = _env_value("THE_PILOT_GEMINI_DIR", "ORCA_AUTOPILOT_GEMINI_DIR")
    if override:
        return Path(override).expanduser()
    script = Path(__file__)
    return (script.resolve() if __name__ == "__main__" else script.absolute()).parents[2]


GEMINI_DIR = _gemini_dir()
PILOT_DIR = GEMINI_DIR / PILOT_SUBDIR
PROFILE_PATH = PILOT_DIR / "profile.json"
CONFIG_PATH = PILOT_DIR / "config.json"
SCENES_DIR = PILOT_DIR / "scenes"
GEMINI_MD_PATH = GEMINI_DIR / "config" / "GEMINI.md"
STATE_DIR = Path(
    _env_value("THE_PILOT_STATE_DIR", "ORCA_AUTOPILOT_STATE_DIR")
    or str(PILOT_DIR / "state")
).expanduser()
LOG_PATH = STATE_DIR / "pilot.log"
LOG_ROTATE_BYTES = 512 * 1024
STATE_PRUNE_MAX_AGE_DAYS = 14
STATE_PRUNE_MIN_INTERVAL_SECONDS = 86400
STATE_PRUNE_STAMP_NAME = ".prune.stamp"
# The installer gives its own ``apply`` child 30 s; this outer deadline must be
# longer so a legitimate repair always finishes before the hook may kill it.
LOCAL_SYNC_TIMEOUT_SECONDS = 45
STOP_EXIT_TIMEOUT_SECONDS = 2.0
CONFIRM_TIMEOUT_SECONDS = 2.0
CONFIRM_DEADLINE_SECONDS = 5.0
CODEX_POST_STOP_SETTLE_SECONDS = 2.0
POST_STOP_SEND_TIMEOUT_SECONDS = 10.0

WORKER_AGENT_ORDER = ("claude", "codex", "agy")
WORKER_AGENT_ALIASES = {
    "claude": "claude", "claude-code": "claude", "cc": "claude",
    "codex": "codex", "agy": "agy", "antigravity": "agy",
}
ORCA_AGENT_IDS = {"claude": "claude", "codex": "codex", "agy": "antigravity"}
PILOT_HOSTS = ("agy", "codex")
DELIVERY_TARGET_KINDS = ("terminal", "chat")
CODEX_HOOK_EVENTS = ("UserPromptSubmit", "Stop")
CODEX_HOOK_STATUS_MESSAGES = {
    "UserPromptSubmit": "Turn Pilot: expanding prompt",
    "Stop": "Turn Pilot: checking next step",
}
CODEX_HOOK_TRUST_SHIFT_ERROR = (
    "Codex hooks.json 中 Turn Pilot Hook 后存在其他 Hook，移除或去重会改变其 /hooks 信任索引，"
    "已拒绝修改；请先手动调整 hooks.json 顺序后重试"
)
HOST_QUESTION_TOOLS = {
    "agy": "`ask_question`",
    "codex": "`request_user_input` / `request_user_input_async`",
}
AGENT_LABELS = {"claude": "Claude Code", "codex": "Codex", "agy": "AGY"}


def is_codex_pilot_hook_command(command: str) -> bool:
    """Match a Turn Pilot Codex hook command deterministically without regex."""
    if not isinstance(command, str) or not command.strip():
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    try:
        hook_idx = tokens.index("hook")
    except ValueError:
        return False
    if hook_idx < 2 or Path(tokens[hook_idx - 1]).name != "runtime.py":
        return False
    flags = tokens[hook_idx + 1 :]
    host_val = ""
    event_val = ""
    index = 0
    while index < len(flags):
        token = flags[index]
        if token == "--host" and index + 1 < len(flags):
            host_val = flags[index + 1]
            index += 2
        elif token.startswith("--host="):
            host_val = token.partition("=")[2]
            index += 1
        elif token == "--event" and index + 1 < len(flags):
            event_val = flags[index + 1]
            index += 2
        elif token.startswith("--event="):
            event_val = token.partition("=")[2]
            index += 1
        else:
            return False
    return host_val == "codex" and event_val in CODEX_HOOK_EVENTS


def is_codex_pilot_hook_entry(entry: Any) -> bool:
    """Return True when a Codex hooks.json entry invokes Turn Pilot's runtime."""
    return (
        isinstance(entry, dict)
        and entry.get("type") == "command"
        and is_codex_pilot_hook_command(str(entry.get("command") or ""))
    )


def _codex_pilot_hook_group(event: str, engine_path: str) -> dict[str, Any]:
    quoted_engine = shlex.quote(str(Path(engine_path).expanduser().resolve()))
    return {
        "hooks": [
            {
                "type": "command",
                "command": f"python3 {quoted_engine} hook --host codex --event {event}",
                "timeout": 10,
                "statusMessage": CODEX_HOOK_STATUS_MESSAGES[event],
            }
        ]
    }


def validated_codex_hooks_root(
    existing: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate and copy the Codex hooks.json root object."""
    if existing is None:
        registry: dict[str, Any] = {}
    elif isinstance(existing, dict):
        registry = copy.deepcopy(existing)
    else:
        raise ValueError("codex hooks registry 必须是 JSON 对象")
    raw_hooks = registry.get("hooks")
    if raw_hooks is None:
        hooks_map: dict[str, Any] = {}
    elif isinstance(raw_hooks, dict):
        hooks_map = dict(raw_hooks)
    else:
        raise ValueError("Codex hooks.json 的 hooks 字段必须是 JSON 对象")
    registry["hooks"] = hooks_map
    return registry, hooks_map


def validated_codex_event_groups(
    hooks_map: dict[str, Any], event: str,
) -> list[dict[str, Any]]:
    """Validate and shallow-copy one event's hook groups array."""
    raw_groups = hooks_map.get(event)
    if raw_groups is None:
        return []
    if not isinstance(raw_groups, list):
        raise ValueError(f"Codex hooks.json 的 hooks.{event} 必须是 JSON 数组")
    groups: list[dict[str, Any]] = []
    for group in raw_groups:
        if not isinstance(group, dict):
            raise ValueError(f"Codex hooks.json 的 hooks.{event} 组项必须是 JSON 对象")
        raw_entries = group.get("hooks")
        if raw_entries is not None and not isinstance(raw_entries, list):
            raise ValueError(f"Codex hooks.json 的 hooks.{event} 组内 hooks 必须是 JSON 数组")
        groups.append(dict(group))
    return groups


def non_pilot_hook_coordinates(
    groups: list[dict[str, Any]],
) -> list[tuple[int, int, dict[str, Any]]]:
    """Return ``(group_idx, hook_idx, entry)`` for every non-pilot hook entry."""
    coords: list[tuple[int, int, dict[str, Any]]] = []
    for group_idx, group in enumerate(groups):
        for hook_idx, entry in enumerate(group.get("hooks") or []):
            if not is_codex_pilot_hook_entry(entry):
                coords.append((group_idx, hook_idx, entry))
    return coords


def assert_non_pilot_coordinates_preserved(
    before_groups: list[dict[str, Any]], after_groups: list[dict[str, Any]],
) -> None:
    """Fail closed if modifying Turn Pilot hooks shifts another hook's trust index."""
    if non_pilot_hook_coordinates(before_groups) != non_pilot_hook_coordinates(after_groups):
        raise ValueError(CODEX_HOOK_TRUST_SHIFT_ERROR)


def merge_codex_hooks_json(existing: dict[str, Any], engine_path: str) -> dict[str, Any]:
    """Append or update Turn Pilot Codex hooks without shifting any other hook's trust index."""
    registry, hooks_map = validated_codex_hooks_root(existing)
    for event in CODEX_HOOK_EVENTS:
        groups = validated_codex_event_groups(hooks_map, event)
        desired = _codex_pilot_hook_group(event, engine_path)
        updated: list[dict[str, Any]] = []
        placed = False
        for group in groups:
            entries = list(group.get("hooks") or [])
            pilot_mask = [is_codex_pilot_hook_entry(entry) for entry in entries]
            if entries and all(pilot_mask):
                if not placed:
                    updated.append(desired)
                    placed = True
                continue
            if any(pilot_mask):
                cleaned_group = dict(group)
                cleaned_group["hooks"] = [
                    entry for entry, is_pilot in zip(entries, pilot_mask) if not is_pilot
                ]
                updated.append(cleaned_group)
                continue
            updated.append(group)
        if not placed:
            updated.append(desired)
        assert_non_pilot_coordinates_preserved(groups, updated)
        hooks_map[event] = updated
    return registry


def has_codex_pilot_hooks(existing: dict[str, Any], engine_path: str) -> tuple[bool, bool]:
    """Return ``(installed, up_to_date)`` for Codex hooks.json using one trust-safe check."""
    _, hooks_map = validated_codex_hooks_root(existing)
    installed = True
    for event in CODEX_HOOK_EVENTS:
        groups = validated_codex_event_groups(hooks_map, event)
        if not any(
            is_codex_pilot_hook_entry(entry)
            for group in groups
            for entry in (group.get("hooks") or [])
        ):
            installed = False
    if not installed:
        return False, False
    expected = merge_codex_hooks_json(existing, engine_path)
    return True, existing == expected


def host_question_tool(host: str = "agy") -> str:
    """Return the live interactive question tool reference for ``host``."""
    return HOST_QUESTION_TOOLS.get(host, HOST_QUESTION_TOOLS["agy"])


def adapt_guidance_for_host(text: str, host: str = "agy") -> str:
    """Adapt rendered guidance text to ``host``'s live question tool."""
    if host == "agy":
        return text
    return text.replace(HOST_QUESTION_TOOLS["agy"], host_question_tool(host))
WORKER_EFFORT_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
WORKER_TARGETS = (*WORKER_AGENT_ALIASES, "status")
MODES = ("gate", "confirm", "off")
PROFILE_SCHEMA = "the-pilot-profile/v1"
LEGACY_PROFILE_SCHEMA = "orca-autopilot-profile/v1"
PROJECT_SCHEMA = "the-pilot-project/v1"
UNIVERSAL_ENTRY_SPECS = {
    "r": {
        "command_id": "CMD_MOD_REVIEW",
        "description": "对指定功能/模块进行完整代码与最简架构 Review",
        "requires_arg": True,
        "usage": "r <module>",
        "template": (
            "详细 review 一下目前 {arg} 的整个代码和设计，从整个架构去看是否有更简洁、"
            "更加根本的设计或收敛方案，判断是否有过度设计、工程质量是否达标、是否已经达到最简架构要求"
        ),
    },
    "rt": {
        "command_id": "CMD_TOOL_REVIEW",
        "description": "以 Anthropic 内部架构师视角对指定类别工具进行整体 Review",
        "requires_arg": True,
        "usage": "rt <工具类别>",
        "template": "再整体 review 下 {arg} 相关工具，以 anthropic 内部架构师的视角，工具的设计是否最佳，是否已经最简洁",
    },
    "d": {
        "command_id": "CMD_CLARIFY_DESIGN",
        "description": "先澄清需求并产出最符合工程架构的详细设计方案，再用 Orca 编排实施",
        "requires_arg": False,
        "usage": "d [需求描述]",
        "template": "你先和我澄清需求和产出最符合工程架构的详细设计方案。然后再用项目的 orca 编排模式来推进子会话/子工作区实施",
    },
    "pull": {
        "command_id": "CMD_GIT_PULL",
        "description": "先拉下代码到最新 origin/main",
        "requires_arg": False,
        "usage": "pull",
        "template": "先拉下代码到最新 origin/main",
    },
}
UNIVERSAL_ENTRY_KEYS = tuple(UNIVERSAL_ENTRY_SPECS)
RESERVED_COMMA_ALIASES = frozenset(
    {"1", "2", "3", "mode", "worker", "agent", "pilot", "autopilot", "rr", "loop"}
)
DEFAULT_LOOP_WAVES = 3
MAX_LOOP_WAVES = 5
LOOP_TAG_VALUES = frozenset({"next", "done"})
LEGACY_PROJECT_FIELDS = frozenset({"presets", "scene_specs", "deliver_content", "feedback_closeout"})
RECOVERY_FAILED_MESSAGE = (
    "【Pilot 恢复失败】状态文件未能安全重建，自动投递保持暂停；"
    "请用一句话告知用户，无需执行其他操作。"
)
GEMINI_BEGIN = "<!-- BEGIN THE_PILOT_PROFILE -->"
GEMINI_END = "<!-- END THE_PILOT_PROFILE -->"
SCENES_BEGIN = "<!-- BEGIN THE_PILOT_SCENES -->"
SCENES_END = "<!-- END THE_PILOT_SCENES -->"
ORCHESTRATION_BEGIN = "<!-- BEGIN THE_PILOT_ORCHESTRATION -->"
ORCHESTRATION_END = "<!-- END THE_PILOT_ORCHESTRATION -->"
LEGACY_GEMINI_BEGIN = "<!-- BEGIN ORCA_AUTOPILOT_PROFILE -->"
LEGACY_GEMINI_END = "<!-- END ORCA_AUTOPILOT_PROFILE -->"
LEGACY_SCENES_BEGIN = "<!-- BEGIN AUTOPILOT SCENES -->"
LEGACY_SCENES_END = "<!-- END AUTOPILOT SCENES -->"
SYNC_ASK_QUESTION_TOOLS = frozenset(
    {"ask_question", "AskUserQuestion", "request_user_input"}
)
ASYNC_ASK_QUESTION_TOOLS = frozenset({"request_user_input_async"})
ASYNC_QUESTION_WAIT_TOOLS = frozenset({"sleep", "clock.sleep"})
ASK_QUESTION_TOOLS = SYNC_ASK_QUESTION_TOOLS | ASYNC_ASK_QUESTION_TOOLS
INTERACTIVE_PICKER_TOOLS = SYNC_ASK_QUESTION_TOOLS | frozenset(
    {"ask_permission", "ask_custom_permission"}
)
INTERACTIVE_PICKER_HOOK_MATCHER = (
    "^(" + "|".join(sorted(INTERACTIVE_PICKER_TOOLS)) + ")$"
)
TOOL_RESPONSE_STEP_TYPES = frozenset({"GENERIC", "TOOL_RESPONSE"})
RESPONSE_METADATA_HEADERS = frozenset({"created at", "completed at", "duration"})
TERMINAL_TOOL_RESPONSE_STATUSES = frozenset(
    {"DONE", "ERROR", "CANCELLED", "CANCELED", "INVALID"}
)
# `transcript.jsonl` truncates these fields; `transcript_full.jsonl` keeps the
# same non-empty line indices with the complete values.
TRUNCATING_STEP_FIELDS = frozenset({"content", "tool_calls"})
STRUCTURED_ANSWER_TOOLS = frozenset({"AskUserQuestion", "request_user_input"})
STRUCTURED_COMPLETED_STATUSES = frozenset(
    {"ok", "done", "completed", "answered", "submitted"}
)
TAG_FIELDS = frozenset(
    {
        "scene",
        "stage",
        "gate",
        "action",
        "next",
        "loop",
        "1",
        "2",
        "3",
        "p1",
        "p2",
        "p3",
        "prompt",
        "alt",
    }
)
# Orca retains titles across PTY output gaps. Write activity first so a
# question blocks delivery before the neutral title clears the Ready title.
OSC_7501_WORKING = "\x1b]7501;state=working:app=antigravity\x07\x1b]2;\u280b Antigravity Working\x07"
OSC_7501_DONE = "\x1b]7501;state=done:app=antigravity\x07\x1b]2;Antigravity Ready\x07"
OSC_7501_WAITING_QUESTION = "\x1b]7501;state=blocked:kind=question:app=antigravity\x07\x1b]2;Antigravity\x07"
SHELL_WRAPPER_NAMES = frozenset({"sh", "dash", "bash", "zsh"})
AGY_PRINT_FLAGS = frozenset({"p", "print", "prompt"})
AGY_INTERACTIVE_PROMPT_FLAGS = frozenset({"i", "prompt-interactive"})
AGY_RESUME_BOOL_FLAGS = frozenset({"c", "continue"})
AGY_RESUME_VALUE_FLAGS = frozenset({"conversation", "r", "resume"})
AGY_BOOT_VALUE_FLAGS = (
    AGY_PRINT_FLAGS | AGY_INTERACTIVE_PROMPT_FLAGS | AGY_RESUME_VALUE_FLAGS | {
        "add-dir", "agent", "effort", "input-format", "json-schema",
        "log-file", "mode", "model", "output-format", "print-timeout", "project", "settings",
    }
)
AGY_NON_SESSION_FLAGS = AGY_PRINT_FLAGS | {"h", "help", "v", "version"}
AGY_MANAGEMENT_COMMANDS = frozenset({
    "acp", "agent", "agents", "changelog", "help", "install", "mcp", "mic-serve",
    "models", "plugin", "plugins", "remote-control", "update",
})
# A non-blocking PTY slave accepts status bytes only while its output ring
# buffer has room; drain transient backpressure for this long, then fail.
OSC_WRITE_TIMEOUT_SECONDS = 0.25
class HookExecutionError(RuntimeError):
    """A hook refused to act because its installed configuration is unusable."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail

def _find_all_positions(text: str, marker: str) -> list[int]:
    positions: list[int] = []
    start = text.find(marker)
    while start >= 0:
        positions.append(start)
        start = text.find(marker, start + len(marker))
    return positions


def _command_parts(text: str, *, comma: bool = False) -> tuple[str, str]:
    if comma:
        if not text.startswith(","):
            return "", ""
        text = text[1:].lstrip()
    parts = text.split(maxsplit=1)
    return (parts[0], parts[1].strip() if len(parts) == 2 else "") if parts else ("", "")


def _named_command(text: str, names: set[str], targets: Collection[str], default: str = "") -> str:
    name, arg = _command_parts(text, comma=True)
    if name.lower() not in names:
        return ""
    target = arg.lower() or default
    return target if target in targets else ""


def worker_command_target(text: str) -> str:
    return _named_command(text, {"worker", "agent"}, WORKER_TARGETS, "status")


def _is_ascii_int_literal(token: str) -> bool:
    digits = token[1:] if token[:1] in {"+", "-"} else token
    return bool(digits) and digits.isascii() and digits.isdigit()


def parse_re_review_command(text: str) -> tuple[bool, str]:
    name, arg = _command_parts(text.strip(), comma=True)
    if name.lower() != "rr":
        return False, ""
    return True, arg


def parse_loop_command(text: str) -> dict[str, Any] | None:
    name, arg = _command_parts(text.strip(), comma=True)
    if name.lower() != "loop":
        return None
    if not arg:
        return {"action": "start", "max_waves": DEFAULT_LOOP_WAVES, "goal": ""}
    first, rest = _command_parts(arg)
    lower_first = first.lower()
    if lower_first == "status":
        if rest:
            return {
                "action": "invalid",
                "error": (
                    "`,loop status` 不接受额外参数；用法：`,loop status` / "
                    "`,loop off` / `,loop [1-5] [目标]`。"
                ),
            }
        return {"action": "status"}
    if lower_first in {"off", "stop", "cancel"}:
        if rest:
            return {
                "action": "invalid",
                "error": (
                    f"`,loop {lower_first}` 不接受额外参数；关闭请仅输入 `,loop off`，"
                    f"启动请用 `,loop [1-{MAX_LOOP_WAVES}] [目标]`。"
                ),
            }
        return {"action": "off"}
    if _is_ascii_int_literal(first):
        waves = int(first)
        if 1 <= waves <= MAX_LOOP_WAVES:
            return {"action": "start", "max_waves": waves, "goal": rest}
        return {
            "action": "invalid",
            "error": (
                f"波次上限必须在 1..{MAX_LOOP_WAVES} 之间（收到 `{first}`）；"
                f"用法：`,loop [1-{MAX_LOOP_WAVES}] [目标]`。"
            ),
        }
    return {"action": "start", "max_waves": DEFAULT_LOOP_WAVES, "goal": arg}


def _active_loop(state: dict[str, Any]) -> dict[str, Any] | None:
    loop = state.get("loop")
    if not isinstance(loop, dict):
        return None
    wave = loop.get("wave")
    max_waves = loop.get("max_waves")
    if (
        isinstance(wave, bool)
        or not isinstance(wave, int)
        or wave < 1
        or isinstance(max_waves, bool)
        or not isinstance(max_waves, int)
        or not 1 <= max_waves <= MAX_LOOP_WAVES
    ):
        return None
    return loop


def _commit_loop_state(conversation_id: str, state: dict[str, Any], action: str) -> None:
    """Persist a loop lifecycle change or fail the hook closed."""
    if not save_state(conversation_id, state):
        log_event("loop_state_save_failed", cid=conversation_id, action=action)
        raise HookExecutionError(
            "loop_state_save_failed",
            f"{session_path(conversation_id)}: failed to persist loop state ({action})",
        )


def _matched_loop_next_candidate(
    candidates: list[Any],
    *,
    text: str,
    manual_input: bool,
    candidate_index: str,
) -> dict[str, Any] | None:
    """Return the selected or submitted candidate when it carries a `loop_next` transition."""
    items = [item for item in candidates if isinstance(item, dict)]
    if not items:
        return None
    chosen: dict[str, Any] | None = None
    if not manual_input:
        chosen = next(
            (item for item in items if str(item.get("prompt") or "") == text),
            items[0],
        )
    elif candidate_index in {"1", "2", "3"}:
        selected = int(candidate_index)
        chosen = next((item for item in items if item.get("index") == selected), None)
    else:
        chosen = next(
            (
                item
                for item in items
                if item.get("prompt") and text == str(item.get("prompt") or "")
            ),
            None,
        )
    if chosen is None or chosen.get("loop_next") is not True or not chosen.get("prompt"):
        return None
    return chosen


def _render_re_review_prompt(focus: str) -> str:
    focus_clause = f"\n- 补充聚焦：{focus}" if focus else ""
    return (
        "【Pilot 单波次主题复审 `,rr` 展开】\n"
        "请立即锚定本会话最初的核心主题、产品目标/非目标真源与 Anchor 0，基于当前最新代码或运行态做一轮完整穿透复审（不要复述历史流水账）："
        f"{focus_clause}\n"
        "1. 对照项目目标/非目标真源、Anchor 0、改动后模块全貌与实际行为，先审范式与可删减面（含体量漂移与过渡适配层膨胀），再逐项核查架构、边界、状态机、契约与工程质量问题。\n"
        "2. 若发现实质问题：按既有四阶段流程推进（通过 `plan-and-orchestrate`、`gate=auto` 完成本单波次方案、实施、复审、交付与收尾），本波次结束后停下汇报。\n"
        '3. 若确认无实质问题或仅剩极轻边角微瑕：列出具体核验依据，直接以 `<!-- pilot: {"scene": "NONE"} -->` 结案。'
    )


def _render_loop_start_prompt(max_waves: int, goal: str, *, host: str = "agy") -> str:
    goal_text = goal or "沿用本会话原始主题与 Anchor 0"
    question_tool = host_question_tool(host)
    return (
        f"【Pilot 多波收敛 `,loop` 已启动 — 第 1/{max_waves} 波】\n"
        f"- 锚定目标：{goal_text}\n"
        "请基于当前最新代码或运行态开启第 1 波完整穿透审查与收敛（不要复述历史流水账）：\n"
        f'1. 派发 Orca 子工作区等待唤醒或等待外部回复时，照常输出 `<!-- pilot: {{"scene": "NONE"}} -->`（保留循环状态）；遇需用户拍板的 B 类决策时主动调用 {question_tool}。\n'
        '2. 确认已无实质问题或仅剩极轻边角微瑕，或本波已达末波完成收尾时，列出依据并输出 `<!-- pilot: {"scene": "NONE", "loop": "done"} -->` 结束循环。\n'
        '3. 本波确有实质改动并完成四阶段收尾且仍有剩余波次时，输出 `<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "开启下一波全量复审与收敛"} -->` 推进下一波。'
    )


def _render_loop_context(loop: dict[str, Any]) -> str:
    wave = int(loop["wave"])
    max_waves = int(loop["max_waves"])
    goal = str(loop.get("goal") or "").strip() or "沿用本会话原始主题与 Anchor 0"
    if wave >= max_waves:
        exit_rule = (
            "本波为最终波次：完成收尾或确认无实质问题/仅剩极轻边角微瑕时，"
            '必须输出 `{"scene": "NONE", "loop": "done"}` 结束循环。'
        )
    else:
        exit_rule = (
            '确认无实质问题或仅剩极轻边角微瑕时输出 `{"scene": "NONE", "loop": "done"}`；'
            "本波有实质改动并完成收尾且仍有剩余波次时输出 "
            '`{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "..."}` 推进下一波。'
        )
    return (
        "<pilot_loop_context>\n"
        f"多波收敛进行中：第 {wave}/{max_waves} 波；锚定目标：{goal}。\n"
        f'等待子会话唤醒或外部回复照常输出 `{{"scene": "NONE"}}`（保留循环状态）；{exit_rule}\n'
        "</pilot_loop_context>"
    )


def is_comma_alias(value: str) -> bool:
    return bool(value) and value[0] in "abcdefghijklmnopqrstuvwxyz0123456789" and all(
        char in "abcdefghijklmnopqrstuvwxyz0123456789_-" for char in value
    )


def is_entry_key(value: str) -> bool:
    return is_comma_alias(value) and value[0] in "abcdefghijklmnopqrstuvwxyz"


def shortcut_override_name(name: str) -> str:
    name = name.strip()
    return name.lower() if name.startswith(",") else name


def shortcut_override_owners(
    enabled_entries: Any, entries: Any, comma_commands: Any,
) -> tuple[dict[str, str], set[str]]:
    """Reserve durable and active shortcut names ahead of secondary command IDs."""
    entries = entries if isinstance(entries, dict) else {}
    commands = comma_commands if isinstance(comma_commands, dict) else {}
    enabled = enabled_entries if isinstance(enabled_entries, list) else []
    primary: dict[str, set[str]] = {}
    secondary: dict[str, set[str]] = {}

    def claim_id(spec: dict[str, Any], owner: str) -> None:
        command_id = spec.get("command_id")
        if not isinstance(command_id, str):
            return
        name = shortcut_override_name(command_id)
        if name.startswith(",") and (
            not is_comma_alias(name[1:]) or name[1:] in RESERVED_COMMA_ALIASES
        ):
            return
        if name:
            secondary.setdefault(name, set()).add(owner)

    for key in (*enabled, *entries):
        if isinstance(key, str) and key:
            primary.setdefault(key, set()).add(key)
            primary.setdefault(f",{key}", set()).add(key)
    for key, spec in entries.items():
        if isinstance(key, str) and isinstance(spec, dict):
            claim_id(spec, key)
    for spec in commands.values():
        if not isinstance(spec, dict):
            continue
        aliases = spec.get("aliases")
        if not isinstance(aliases, list):
            continue
        names = [shortcut_override_name(alias) for alias in aliases if isinstance(alias, str)]
        owner = spec.get("canonical_key") or (names[0].lstrip(",") if names else "")
        if not isinstance(owner, str) or not owner:
            continue
        for name in (owner, *names):
            primary.setdefault(name, set()).add(owner)
        claim_id(spec, owner)

    claims = {**secondary, **primary}
    return (
        {name: next(iter(owners)) for name, owners in claims.items() if len(owners) == 1},
        {name for name, owners in claims.items() if len(owners) > 1},
    )


def _shortcut_parts(text: str, *, comma: bool = False) -> tuple[str, str]:
    # Custom aliases do not allow whitespace between the comma and their name.
    raw = text[1:] if comma and text.startswith(",") else text
    if comma and (not text.startswith(",") or not raw or raw[0].isspace()):
        return "", ""
    key, arg = _command_parts(raw)
    checked = key.lower() if comma else key
    if not checked or not all(char in "abcdefghijklmnopqrstuvwxyz0123456789_-" for char in checked):
        return "", ""
    if not comma and checked[0] not in "abcdefghijklmnopqrstuvwxyz":
        return "", ""
    return ("," + checked if comma else checked), arg


def read_payload() -> tuple[dict[str, Any] | None, str]:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}, ""
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        log_event("payload_invalid", error=str(exc))
        return None, f"invalid JSON payload: {exc}"
    if not isinstance(payload, dict):
        log_event("payload_invalid", error="not_object")
        return None, "hook payload must be a JSON object"
    return payload, ""


def log_event(event: str, **fields: Any) -> None:
    try:
        append_log_event(LOG_PATH, event, **fields)
    except OSError:
        return


def append_log_event(path: Path, event: str, /, **fields: Any) -> None:
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields}
    archive = path.with_name(f"{path.name}.1")
    with _file_lock(path.with_name(f"{path.name}.lock")):
        try:
            if path.stat().st_size >= LOG_ROTATE_BYTES:
                os.replace(path, archive)
        except FileNotFoundError:
            pass
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_json(path: Path) -> tuple[dict[str, Any] | None, str, str]:
    """Read one JSON object file as ``(value, status, detail)``.

    ``status`` is ``"ok"``, ``"missing"`` or ``"corrupt"`` so callers can tell
    an absent optional file from content that must never be treated as empty
    configuration.
    """
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "missing", f"{path}: file does not exist"
    except (OSError, ValueError) as exc:
        log_event("json_read_failed", path=str(path), error=str(exc))
        return None, "corrupt", f"{path}: {exc}"
    if not isinstance(value, dict):
        log_event("json_not_object", path=str(path))
        return None, "corrupt", f"{path}: JSON root must be an object"
    return value, "ok", ""


def save_text(path: Path, text: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
        return True
    except OSError as exc:
        log_event("text_write_failed", path=str(path), error=str(exc))
        return False


def save_user_text(path: Path, text: str) -> bool:
    """Rewrite an existing user-owned file, keeping its symlink target and mode."""
    try:
        target = path.resolve(strict=True)
        mode = stat.S_IMODE(target.stat().st_mode)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            temporary.write_text(text, encoding="utf-8")
            os.chmod(temporary, mode)
            os.replace(temporary, target)
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass
        return True
    except OSError as exc:
        log_event("user_text_write_failed", path=str(path), error=str(exc))
        return False


def save_json(path: Path, value: dict[str, Any]) -> bool:
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    return save_text(path, text)


def _pilot_binary() -> str:
    override = _env_value("THE_PILOT_BIN", "ORCA_AUTOPILOT_PILOT_BIN")
    local = Path.home() / "the-pilot/bin/pilot"
    if override:
        candidate = override
    elif (local.parent.parent / ".git").exists() and local.is_file() and os.access(local, os.X_OK):
        candidate = str(local)
    else:
        candidate = shutil.which("pilot") or str(local)
    return candidate if os.path.isfile(candidate) and os.access(candidate, os.X_OK) else ""


def _run_local_sync(command: list[str]) -> tuple[int, str, str] | None:
    """Run one local engine sync and kill the whole process group if it overruns.

    The updater may spawn an ``apply`` child that writes the installation. Its
    own 30 s budget fits inside this deadline, so a healthy repair finishes; if
    the updater still overruns, the group is killed so the caller can never
    leave an orphaned writer behind.
    """
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        log_event("local_auto_sync_failed", error=str(exc))
        return None
    try:
        stdout, stderr = process.communicate(timeout=LOCAL_SYNC_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.kill()
        process.communicate()
        log_event("local_auto_sync_timeout")
        return None
    return process.returncode, stdout, stderr


def maybe_sync_local_engine() -> bool:
    """Sync the local engine and report whether no repair is outstanding.

    A ``False`` result means a repair was started but did not confirm
    completion, so callers must not inspect or re-execute the installed engine
    this turn.
    """
    if (_env_value("THE_PILOT_GEMINI_DIR", "ORCA_AUTOPILOT_GEMINI_DIR")
            and _env_value("THE_PILOT_ENABLE_AUTO_UPDATE", "ORCA_AUTOPILOT_ENABLE_AUTO_UPDATE") != "1"
            and not _env_value("THE_PILOT_BIN", "ORCA_AUTOPILOT_PILOT_BIN")):
        return True
    pilot_bin = _pilot_binary()
    if not pilot_bin:
        return True
    command = [pilot_bin, "self-update", "--project-only", "--gemini-dir", str(GEMINI_DIR), "--json"]
    completed = _run_local_sync(command)
    if completed is None:
        log_event("local_auto_sync_failed", error="local_sync_incomplete")
        return False
    returncode, stdout, stderr = completed
    if returncode != 0:
        log_event(
            "local_auto_sync_failed",
            returncode=returncode,
            error=(stderr or stdout).strip()[-300:],
        )
        return False
    try:
        receipt = json.loads(stdout) if stdout.strip() else {}
    except ValueError as exc:
        log_event("local_auto_sync_failed", error=str(exc))
        return False
    if not isinstance(receipt, dict):
        log_event("local_auto_sync_failed", error="receipt_not_object")
        return False
    if receipt.get("error"):
        log_event("local_auto_sync_failed", error=str(receipt["error"]))
        return False
    if receipt.get("local_source_status") == "updated":
        log_event("local_auto_synced")
    return True


def request_background_update() -> None:
    pilot_bin = _pilot_binary()
    if not pilot_bin:
        return
    try:
        result = subprocess.run(
            [pilot_bin, "self-update", "--background", "--gemini-dir", str(GEMINI_DIR), "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log_event("auto_update_request_failed", error=str(exc))
        return
    if result.returncode != 0:
        log_event("auto_update_request_failed", error=(result.stderr or result.stdout).strip()[-300:])


def load_profile() -> tuple[dict[str, Any] | None, str, str]:
    value, status, detail = load_json(PROFILE_PATH)
    if status != "ok":
        return None, status, detail
    if "pilot" in value and "autopilot" in value:
        log_event("profile_section_ambiguous")
        return (
            None,
            "corrupt",
            f"{PROFILE_PATH}: profile contains both pilot and autopilot sections",
        )
    orchestration = value.get("orchestration")
    if isinstance(orchestration, dict) and orchestration.get("worker_models") is not None:
        try:
            orchestration["worker_models"] = normalize_worker_models(
                orchestration["worker_models"], clears="reject",
            )
        except ValueError as exc:
            log_event("profile_worker_models_invalid", error=str(exc))
            return None, "corrupt", f"{PROFILE_PATH}: {exc}"
    return value, "ok", ""


def load_config() -> tuple[dict[str, Any] | None, str, str]:
    return load_json(CONFIG_PATH)


def validate_project_entries(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate and expand the shortcut specs declared by a v1 overlay."""
    if not isinstance(raw, dict) or raw.get("schema") != PROJECT_SCHEMA:
        raise ValueError(f"project.schema must be {PROJECT_SCHEMA}")
    allowed = {"schema", "projectId", "description", "entry_order", "entry_specs", *LEGACY_PROJECT_FIELDS}
    if set(raw) - allowed:
        raise ValueError(f"Unknown project fields: {sorted(set(raw) - allowed)}")
    if not isinstance(raw.get("projectId"), str) or not raw["projectId"].strip():
        raise ValueError("projectId must be a nonempty string")
    if "description" in raw and not isinstance(raw["description"], str):
        raise ValueError("project.description must be a string")
    specs = raw.get("entry_specs", {})
    order = raw.get("entry_order", list(UNIVERSAL_ENTRY_KEYS))
    for field in LEGACY_PROJECT_FIELDS | {"entry_specs"}:
        if field in raw and not isinstance(raw[field], dict):
            raise ValueError(f"project.{field} must be an object")
    if (not isinstance(order, list) or not all(isinstance(key, str) for key in order)
            or len(order) != len(set(order)) or set(specs) - set(order)
            or set(order) - set(specs) - set(UNIVERSAL_ENTRY_KEYS)):
        raise ValueError("entry_order must list each entry spec once and may include built-in entries")
    identities = set()
    required = {"command_id", "description", "requires_arg", "usage", "template"}
    normalized = {}
    for key in order:
        if key not in specs:
            continue
        fields = specs[key]
        if not is_entry_key(key) or key in RESERVED_COMMA_ALIASES:
            raise ValueError(f"Invalid or reserved entry key: {key}")
        if not isinstance(fields, dict) or set(fields) - required - {"workflow_type"}:
            raise ValueError(f"Invalid entry spec: {key}")
        spec = {**UNIVERSAL_ENTRY_SPECS.get(key, {}), **fields}
        if not required <= set(spec):
            raise ValueError(f"Invalid entry spec: {key}")
        if not isinstance(spec["requires_arg"], bool):
            raise ValueError(f"{key}.requires_arg must be boolean")
        for field in set(spec) - {"requires_arg"}:
            if not isinstance(spec[field], str) or not spec[field].strip():
                raise ValueError(f"{key}.{field} must be nonempty text")
        if spec["command_id"] in identities:
            raise ValueError("Project entry command IDs must be unique")
        identities.add(spec["command_id"])
        normalized[key] = spec
    return normalized


def entry_comma_command(key: str, shortcut: dict[str, Any]) -> dict[str, Any]:
    return {
        "command_id": shortcut["command_id"],
        "canonical_key": key,
        "aliases": [f",{key}"],
        "scene": "",
        "title": shortcut["description"],
        "template": shortcut["template"],
        **({"workflow_type": shortcut["workflow_type"]} if "workflow_type" in shortcut else {}),
    }


def _workspace_directory(payload: dict[str, Any]) -> Path:
    paths = payload.get("workspacePaths")
    if isinstance(paths, list):
        for path in paths:
            if isinstance(path, str) and path.strip():
                return Path(path)
    cwd = payload.get("cwd")
    return Path(cwd) if isinstance(cwd, str) and cwd.strip() else Path.cwd()


def _read_workspace_entries(
    payload: dict[str, Any],
) -> tuple[Path, dict[str, dict[str, Any]]] | None:
    workspace = _workspace_directory(payload).resolve()
    for directory in (workspace, *workspace.parents):
        path = directory / ".pilot/project.json"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        try:
            return path, validate_project_entries(json.loads(text))
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"{path}: {exc}") from exc
    return None


def workspace_config(
    config: dict[str, Any], profile: dict[str, Any], payload: dict[str, Any],
) -> dict[str, Any]:
    """Layer shortcut specs in memory, preserving the base on invalid input."""
    preferences = profile.get("shortcuts")
    preferences = preferences if isinstance(preferences, dict) else {}
    enabled_entry = preferences.get("enabled_entry")
    if isinstance(enabled_entry, list) and not enabled_entry:
        return config
    try:
        overlay = _read_workspace_entries(payload)
        if overlay is None:
            return config
        path, specs = overlay
        if isinstance(enabled_entry, list):
            specs = {
                key: spec for key, spec in specs.items()
                if key not in UNIVERSAL_ENTRY_KEYS or key in enabled_entry
            }
        if not specs:
            return config
        entries = dict(config.get("entry_shortcuts") or {})
        commands = dict(config.get("comma_commands") or {})
        effective = {**config, "entry_shortcuts": entries, "comma_commands": commands}
        for key in specs.keys() & entries.keys():
            existing = entries[key]
            if isinstance(existing, dict) and isinstance(existing.get("command_id"), str):
                commands.pop(existing["command_id"], None)
        for key, spec in specs.items():
            entry = {**spec, "canonical_key": key}
            command_id = entry["command_id"]
            if command_id in commands or find_comma_command(effective, f",{key}"):
                raise ValueError(f"{path}: shortcut {key!r} conflicts with an installed command")
            entries[key] = entry
            commands[command_id] = entry_comma_command(key, entry)
        overrides = preferences.get("template_overrides")
        if isinstance(overrides, dict) and overrides:
            owners, _ = shortcut_override_owners(enabled_entry, entries, commands)
            overrides = {shortcut_override_name(alias): template for alias, template in overrides.items()}
            for key in specs:
                entry = entries[key]
                command_id = entry["command_id"]
                for alias in (key, f",{key}", shortcut_override_name(command_id)):
                    template = overrides.get(alias)
                    if owners.get(alias) == key and isinstance(template, str) and template.strip():
                        entry["template"] = commands[command_id]["template"] = template
                        break
        return effective
    except (OSError, ValueError, RuntimeError) as exc:
        log_event(
            "project_overlay_invalid",
            cid=payload.get("conversationId") or payload.get("session_id"),
            error=str(exc),
        )
        return config


def _installed_config_failure(
    profile_status: str,
    profile_err: str,
    *,
    config_status: str = "ok",
    config_err: str = "",
    scene_errors: list[str] | tuple[str, ...] = (),
) -> tuple[str, str] | None:
    """Return the hook failure code and detail for unusable installed inputs."""
    corrupt_details = []
    if profile_status == "corrupt":
        corrupt_details.append(profile_err)
    if config_status == "corrupt":
        corrupt_details.append(config_err)
    corrupt_details.extend(scene_errors)
    if corrupt_details:
        return "config_corrupt", "; ".join(item for item in corrupt_details if item)
    if profile_status == "missing" or config_status == "missing":
        return "config_missing", profile_err or config_err
    return None


def _pilot_section(profile: dict[str, Any]) -> Any:
    """Return the pilot-mode mapping, accepting one legacy ``autopilot`` key.

    Two keys in the same profile mean two owners for the same mode and turn
    cap, so the runtime fails closed instead of guessing which one wins.
    """
    if "pilot" in profile and "autopilot" in profile:
        log_event("profile_section_ambiguous")
        return None
    if "pilot" in profile:
        return profile.get("pilot")
    return profile.get("autopilot")


def _prepare_profile_for_write(profile: dict[str, Any]) -> bool:
    """Normalize a profile to canonical sections before writing it back.

    Two keys in the same profile leave two owners for the same mode and turn
    cap, so the write fails closed instead of guessing which one wins.
    """
    if "pilot" in profile and "autopilot" in profile:
        log_event("profile_section_ambiguous")
        return False
    if "autopilot" in profile:
        profile["pilot"] = profile.pop("autopilot")
    if profile.get("schema") == LEGACY_PROFILE_SCHEMA:
        profile["schema"] = PROFILE_SCHEMA
    return True


def current_mode(profile: dict[str, Any]) -> str:
    pilot = _pilot_section(profile)
    if isinstance(pilot, dict):
        mode = str(pilot.get("mode") or "").lower()
        if mode in MODES:
            return mode
    return "off"


def _current_agents(
    profile: dict[str, Any], *, key: str, allowed: Sequence[str], defaults: list[str],
) -> list[str]:
    orchestration = profile.get("orchestration")
    agents = orchestration.get(key) if isinstance(orchestration, dict) else None
    if (isinstance(agents, list) and agents
            and all(isinstance(agent, str) and agent in allowed for agent in agents)
            and len(set(agents)) == len(agents)):
        return agents.copy()
    return defaults


def current_worker_agents(profile: dict[str, Any]) -> list[str]:
    return _current_agents(
        profile, key="worker_agents", allowed=WORKER_AGENT_ORDER, defaults=["claude", "codex"],
    )


def normalize_worker_agent(raw: str) -> str | None:
    return WORKER_AGENT_ALIASES.get(raw.strip().lower())


def is_worker_model_id(value: Any) -> TypeGuard[str]:
    return (
        isinstance(value, str) and bool(value) and value.isprintable()
        and not any(char.isspace() for char in value) and "`" not in value
    )


def normalize_worker_effort(value: Any, where: str) -> str:
    effort = value.strip().lower() if isinstance(value, str) else None
    if effort is None or effort not in WORKER_EFFORT_LEVELS:
        raise ValueError(f"{where} 必须是 {WORKER_EFFORT_LEVELS} 之一，实际为 {value!r}")
    return effort


def canonical_worker_model_keys(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    where = "orchestration.worker_models"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} 必须是 JSON 对象")
    models: dict[str, Any] = {}
    for key, spec in raw.items():
        agent = normalize_worker_agent(key) if isinstance(key, str) else None
        if agent is None or agent not in WORKER_AGENT_ORDER:
            raise ValueError(f"{where} 含未知执行器 {key!r}")
        if agent in models:
            raise ValueError(f"{where} 重复指定执行器 {agent!r}")
        models[agent] = spec
    return models


def _normalize_worker_model_slot(
    spec: Any,
    where: str,
    *,
    clears: Literal["keep", "drop", "reject"],
) -> dict[str, str | None]:
    if not isinstance(spec, dict):
        raise ValueError(f"{where} 必须是 JSON 对象")
    unknown = spec.keys() - {"model", "effort"}
    if unknown:
        raise ValueError(f"{where} 含未知字段 {sorted(unknown, key=str)}")
    model = spec.get("model")
    if not is_worker_model_id(model):
        raise ValueError(f"{where}.model 必须是无空白、控制字符或反引号的非空字符串")
    slot: dict[str, str | None] = {"model": model}
    if spec.get("effort") is not None:
        slot["effort"] = normalize_worker_effort(spec["effort"], f"{where}.effort")
    elif clears == "keep" and "effort" in spec:
        slot["effort"] = None
    return slot


def normalize_worker_models(
    raw: Any, *, clears: Literal["keep", "drop", "reject"] = "drop",
) -> dict[str, dict[str, Any] | None]:
    """Validate launch preferences, retaining null directives only while merging."""
    models: dict[str, dict[str, Any] | None] = {}
    for agent, spec in canonical_worker_model_keys(raw).items():
        if spec is None and clears != "reject":
            if clears == "keep":
                models[agent] = None
            continue
        where = f"orchestration.worker_models.{agent}"
        if not isinstance(spec, dict):
            raise ValueError(f"{where} 必须是 JSON 对象")
        unknown = spec.keys() - {"model", "effort", "fast"}
        if unknown:
            raise ValueError(f"{where} 含未知字段 {sorted(unknown, key=str)}")
        if not spec:
            raise ValueError(f"{where} 必须至少配置 model 或 fast")
        config: dict[str, Any] = {}
        if "model" in spec:
            model = spec["model"]
            if not is_worker_model_id(model):
                raise ValueError(f"{where}.model 必须是无空白、控制字符或反引号的非空字符串")
            config["model"] = model
            if spec.get("effort") is not None:
                config["effort"] = normalize_worker_effort(spec["effort"], f"{where}.effort")
            elif clears == "keep" and "effort" in spec:
                config["effort"] = None
        elif "effort" in spec:
            if spec["effort"] is not None or clears == "reject":
                raise ValueError(f"{where}.effort 不能在未配置 {where}.model 时单独指定")
            if clears == "keep":
                config["effort"] = None
        if "fast" in spec:
            fast = spec["fast"]
            if fast is None:
                if clears == "reject":
                    raise ValueError(f"{where}.fast 必须是 JSON 对象")
                if clears == "keep":
                    config["fast"] = None
            else:
                config["fast"] = _normalize_worker_model_slot(fast, f"{where}.fast", clears=clears)
        if not config:
            if clears == "drop":
                continue
            raise ValueError(f"{where} 必须至少配置 model 或 fast")
        models[agent] = config
    return models


def current_worker_models(profile: dict[str, Any]) -> dict[str, dict[str, Any]]:
    orchestration = profile.get("orchestration")
    return (orchestration.get("worker_models") or {}) if isinstance(orchestration, dict) else {}


def format_agent_order(agents: Sequence[str]) -> str:
    return " > ".join(AGENT_LABELS[agent] for agent in agents)


def _format_model_flags(spec: Mapping[str, Any] | None) -> str:
    if not isinstance(spec, Mapping):
        return ""
    model = spec.get("model")
    if not isinstance(model, str) or not model:
        return ""
    flags = f"--model {shlex.quote(model)}"
    effort = spec.get("effort")
    if isinstance(effort, str) and effort:
        flags += f" --effort {shlex.quote(effort)}"
    return flags


def format_worker_fast_flags(
    agent: str, worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    spec = (worker_models or {}).get(agent, {})
    fast = spec.get("fast") if isinstance(spec, Mapping) else None
    return _format_model_flags(fast)


def format_worker_launch_flags(
    agent: str,
    worker_models: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    tier: Literal["default", "fast"] = "default",
) -> str:
    if tier not in {"default", "fast"}:
        raise ValueError(f"未知 worker 模型档位 {tier!r}")
    flags = f"--agent {ORCA_AGENT_IDS[agent]}"
    spec = (worker_models or {}).get(agent, {})
    fast = spec.get("fast") if tier == "fast" and isinstance(spec, Mapping) else None
    model_flags = _format_model_flags(fast) if isinstance(fast, Mapping) else _format_model_flags(spec)
    return f"{flags} {model_flags}" if model_flags else flags


def _format_worker_executor_entry(
    agent: str, worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    default_flags = format_worker_launch_flags(agent, worker_models)
    fast_flags = format_worker_fast_flags(agent, worker_models)
    if fast_flags:
        return f"{AGENT_LABELS[agent]}（`{default_flags}`；快 `{fast_flags}`）"
    return f"{AGENT_LABELS[agent]}（`{default_flags}`）"


def format_worker_executor_clause(
    workers: Sequence[str], worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    entries = [_format_worker_executor_entry(agent, worker_models) for agent in workers]
    clause = f"优先使用 {entries[0]}"
    if len(entries) > 1:
        clause += f"，其次使用 {entries[1]}"
    if len(entries) > 2:
        clause += "，备选 " + "、".join(entries[2:])
    return clause


def format_worker_secondary_hint(
    workers: Sequence[str], worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    if len(workers) <= 1:
        return ""
    alternatives = " / ".join(f"`{format_worker_launch_flags(agent, worker_models)}`" for agent in workers[1:])
    return f"次选 {alternatives}；"


def _format_worker_priority_slot(
    agent: str, worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    default_flags = format_worker_launch_flags(agent, worker_models)
    fast_flags = format_worker_fast_flags(agent, worker_models)
    return f"{default_flags} (fast: {fast_flags})" if fast_flags else default_flags


def worker_priority(
    workers: Sequence[str], worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    primary, *alternatives = [_format_worker_priority_slot(agent, worker_models) for agent in workers]
    secondary = f", secondary: {' / '.join(alternatives)}" if alternatives else ""
    return f"Orca Worker Priority: {format_agent_order(workers)} (primary: {primary}{secondary})"


def compile_worker_hot_reload(
    workers: Sequence[str], worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    primary_default = format_worker_launch_flags(workers[0], worker_models)
    if format_worker_fast_flags(workers[0], worker_models):
        primary_fast = format_worker_launch_flags(workers[0], worker_models, tier="fast")
        launch_clause = (
            f"本会话后续 worker-start 常规用 {primary_default}，"
            f"高确定性/轻量任务可切快模型档 {primary_fast}。"
        )
    else:
        launch_clause = f"本会话后续所有 worker-start 调用立即使用 {primary_default}。"
    return (
        "<orca_worker_agent_hot_reload>\n"
        f"{worker_priority(workers, worker_models)}。立即覆盖本会话启动时的旧设定，"
        f"{launch_clause}"
        "其他编排与审查边界保持不变。\n</orca_worker_agent_hot_reload>"
    )


def _replace_priority(text: str, marker: str, priority: str) -> str:
    before, separator, tail = text.partition(marker)
    if not separator:
        return text
    end = next((index for index, char in enumerate(tail) if char in "）\r\n"), len(tail))
    return before + separator + priority + tail[end:]


def _after_worker_clause_entry(text: str) -> str | None:
    label, start, flags = text.partition("（`--agent ")
    if not start or label.strip() not in AGENT_LABELS.values():
        return None
    default_tail, close_tick, rest = flags.partition("`")
    if not close_tick or not default_tail or "\n" in default_tail or "）" in default_tail:
        return None
    if rest.startswith("）"):
        return rest[1:]
    if rest.startswith("；快 `--model "):
        fast_tail, fast_end, tail = rest.removeprefix("；快 `--model ").partition("`）")
        if fast_end and fast_tail and "\n" not in fast_tail and "）" not in fast_tail:
            return tail
    return None


def _replace_worker_clause(line: str, executor: str) -> str:
    for prefix in ("优先使用", "默认优先"):
        before, marker, clause = line.partition(prefix)
        tail = _after_worker_clause_entry(clause) if marker else None
        if tail is None:
            continue
        for delimiter in ("，其次使用 ", "，备选 ", "、"):
            while tail.startswith(delimiter):
                rest = _after_worker_clause_entry(tail.removeprefix(delimiter))
                if rest is None:
                    return line
                tail = rest
        return before + prefix + executor.removeprefix("优先使用") + tail
    return line


def _replace_worker_example(line: str, primary: str, secondary_hint: str) -> str:
    before, worktree, tail = line.partition("--worktree ")
    command, fence, context = tail.partition("`")
    selector, agent, flags = command.partition(" --agent ")
    _, end, settings = flags.partition(" --setup ")
    if not end:
        _, end, settings = flags.partition(" --json")
    if not (worktree and fence and agent and end):
        return line

    if context.startswith("（"):
        choices = context[1:]
        if choices.startswith("次选 "):
            _, _, choices = choices.partition("`；")
        if choices.startswith(("或 `task-create`", "`orca worktree create`")):
            context = "（" + secondary_hint + choices
    return before + worktree + selector + " " + primary + end + settings + fence + context


def replace_worker_guidance(
    text: str, workers: Sequence[str], worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """Replace executor slots without owning or reproducing orchestration rules."""
    priority = format_agent_order(workers)
    executor = format_worker_executor_clause(workers, worker_models)
    primary = format_worker_launch_flags(workers[0], worker_models)
    secondary_hint = format_worker_secondary_hint(workers, worker_models)
    for marker in ("Orca Orchestration：", "执行器优先级："):
        text = _replace_priority(text, marker, priority)
    return "".join(
        _replace_worker_example(_replace_worker_clause(line, executor), primary, secondary_hint)
        for line in text.splitlines(keepends=True)
    )


def update_orchestration_guidance(
    text: str, workers: Sequence[str], worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str | None:
    """Refresh worker slots inside the single managed orchestration block.

    A single valid marker pair scopes the rewrite so unrelated user prose is
    never touched. Without markers the file is not ours to rewrite, so it is
    returned unchanged; duplicate or malformed markers return ``None`` so the
    caller fails closed instead of guessing which section the tool owns.
    """
    begins = _find_all_positions(text, ORCHESTRATION_BEGIN)
    ends = _find_all_positions(text, ORCHESTRATION_END)
    if not begins and not ends:
        return text
    if len(begins) != 1 or len(ends) != 1 or begins[0] > ends[0]:
        log_event("orchestration_block_ambiguous")
        return None
    start = begins[0] + len(ORCHESTRATION_BEGIN)
    end = ends[0]
    return (
        text[:start]
        + replace_worker_guidance(text[start:end], workers, worker_models)
        + text[end:]
    )


def _profile_block_bounds(text: str) -> tuple[int, int] | None:
    """Return the profile block content bounds, accepting one legacy block."""
    blocks: list[tuple[int, int]] = []
    for begin_marker, end_marker, heading in (
        (GEMINI_BEGIN, GEMINI_END, PROFILE_BLOCK_HEADING),
        (LEGACY_GEMINI_BEGIN, LEGACY_GEMINI_END, LEGACY_PROFILE_BLOCK_HEADING),
    ):
        starts = _find_all_positions(text, begin_marker)
        if not starts:
            continue
        if len(starts) != 1:
            return None
        content_start = starts[0] + len(begin_marker)
        boundaries = [text.find(candidate, content_start) for candidate in (heading, end_marker)]
        boundaries = [boundary for boundary in boundaries if boundary >= 0]
        if not boundaries:
            return None
        blocks.append((content_start, min(boundaries)))
    if len(blocks) > 1:
        log_event("profile_block_ambiguous")
        return None
    return blocks[0] if blocks else None


def _update_codex_agents_worker_guidance(
    text: str, workers: Sequence[str], worker_models: Mapping[str, Mapping[str, Any]] | None = None,
) -> str | None:
    """Refresh worker slots in ``~/.codex/AGENTS.md`` across profile or legacy blocks."""
    has_profile = any(
        marker in text
        for marker in (GEMINI_BEGIN, GEMINI_END, LEGACY_GEMINI_BEGIN, LEGACY_GEMINI_END)
    )
    has_orch = any(marker in text for marker in (ORCHESTRATION_BEGIN, ORCHESTRATION_END))
    if has_profile and has_orch:
        log_event("profile_block_ambiguous")
        return None
    if has_profile:
        bounds = _profile_block_bounds(text)
        if bounds is None:
            return None
        start, end = bounds
        return text[:start] + replace_worker_guidance(text[start:end], workers, worker_models) + text[end:]
    if has_orch:
        return update_orchestration_guidance(text, workers, worker_models)
    return text


def set_worker_agents(target: str) -> tuple[bool, list[str], list[str], dict[str, dict[str, Any]]]:
    primary = normalize_worker_agent(target)
    if primary is None:
        return False, [], [], {}
    updated: list[str] = []
    with _file_lock(PILOT_DIR / ".pilot.lock"):
        profile, profile_status, profile_err = load_profile()
        if profile_status != "ok" or profile is None:
            log_event(f"worker_write_profile_{profile_status}", error=profile_err)
            return False, [], updated, {}
        old_workers = current_worker_agents(profile)
        models = current_worker_models(profile)
        failure = False, old_workers, updated, models
        if not profile or not _prepare_profile_for_write(profile):
            return failure
        new_workers = [primary, *(agent for agent in old_workers if agent != primary)]
        prepared: list[tuple[Path, str]] = []
        user_prepared: list[tuple[Path, str]] = []
        try:
            if GEMINI_MD_PATH.is_file():
                text = GEMINI_MD_PATH.read_text(encoding="utf-8")
                bounds = _profile_block_bounds(text)
                if bounds is None:
                    return failure
                start, end = bounds
                guidance = replace_worker_guidance(text[start:end], new_workers, models)
                text = text[:start] + guidance + text[end:]
                prepared.append((GEMINI_MD_PATH, text))
            if GEMINI_DIR.resolve() == (Path.home() / ".gemini").resolve():
                claude_path = Path.home() / ".claude/CLAUDE.md"
                if claude_path.is_file():
                    text = claude_path.read_text(encoding="utf-8")
                    guidance = update_orchestration_guidance(text, new_workers, models)
                    if guidance is None:
                        return failure
                    if guidance != text:
                        user_prepared.append((claude_path, guidance))
                codex_path = Path.home() / ".codex/AGENTS.md"
                if codex_path.is_file():
                    text = codex_path.read_text(encoding="utf-8")
                    guidance = _update_codex_agents_worker_guidance(text, new_workers, models)
                    if guidance is None:
                        return failure
                    if guidance != text:
                        user_prepared.append((codex_path, guidance))
        except (OSError, UnicodeError) as exc:
            log_event("worker_guidance_read_failed", error=str(exc))
            return failure
        profile.setdefault("orchestration", {})["worker_agents"] = new_workers
        prepared.insert(0, (PROFILE_PATH, json.dumps(profile, ensure_ascii=False, indent=2) + "\n"))
        for path, text in prepared:
            if not save_text(path, text):
                return failure
            updated.append(str(path))
        for path, text in user_prepared:
            if not save_user_text(path, text):
                return failure
            updated.append(str(path))
    return True, new_workers, updated, models


def max_consecutive_turns(profile: dict[str, Any]) -> int:
    pilot = _pilot_section(profile)
    if isinstance(pilot, dict):
        value = pilot.get("max_consecutive_auto_turns")
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 50:
            return value
    return 8


def set_mode(mode: str) -> bool:
    with _file_lock(PILOT_DIR / ".pilot.lock"):
        profile, profile_status, profile_err = load_profile()
        if profile_status != "ok" or profile is None:
            log_event(f"mode_write_profile_{profile_status}", error=profile_err)
            return False
        if not profile or not _prepare_profile_for_write(profile):
            return False
        pilot = profile.setdefault("pilot", {})
        if not isinstance(pilot, dict):
            return False
        pilot["mode"] = mode
        if not save_json(PROFILE_PATH, profile):
            return False
    log_event("mode_changed", mode=mode)
    return True


def _truncated_fields(step: dict[str, Any]) -> list[str]:
    fields = step.get("truncated_fields")
    if not isinstance(fields, list):
        return []
    return [field for field in fields if isinstance(field, str)]


def _current_turn_start(steps: list[dict[str, Any]]) -> int:
    for index in range(len(steps) - 1, -1, -1):
        if steps[index].get("type") == "USER_INPUT":
            return index
    return 0


def _hydrate_truncated_steps(steps: list[dict[str, Any]], path: Path) -> None:
    """Replace truncated current-turn steps with their full transcript lines.

    The compact transcript and its full sibling share 0-based non-empty line
    indices, so a truncated step is hydrated positionally. Every way hydration
    can fail is logged and leaves the compact step untouched, keeping its
    `truncated_fields` so callers still fail closed on a missing answer.
    """
    needed = {
        index
        for index in range(_current_turn_start(steps), len(steps))
        if TRUNCATING_STEP_FIELDS.intersection(_truncated_fields(steps[index]))
    }
    if not needed:
        return
    if path.name != "transcript.jsonl":
        log_event("transcript_full_unavailable", path=str(path), indices=sorted(needed))
        return
    full_path = path.parent / "transcript_full.jsonl"
    if not full_path.is_file():
        log_event("transcript_full_missing", path=str(full_path), indices=sorted(needed))
        return
    limit = max(needed)
    line_index = -1
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                line_index += 1
                if line_index > limit:
                    break
                if line_index in needed:
                    _hydrate_step(steps, line_index, line, full_path)
    except OSError as exc:
        log_event("transcript_full_read_failed", path=str(full_path), error=str(exc))
        return
    if line_index < limit:
        log_event(
            "transcript_full_short",
            path=str(full_path),
            expected=limit,
            actual=line_index,
        )


def _hydrate_step(
    steps: list[dict[str, Any]], index: int, line: str, full_path: Path
) -> None:
    try:
        full_item = json.loads(line)
    except ValueError:
        log_event("transcript_full_corrupt_line", path=str(full_path), index=index)
        return
    if not isinstance(full_item, dict):
        log_event("transcript_full_corrupt_line", path=str(full_path), index=index)
        return
    compact = steps[index]
    step_index = compact.get("step_index")
    if full_item.get("type") != compact.get("type") or (
        step_index is not None and full_item.get("step_index") != step_index
    ):
        log_event("transcript_full_step_mismatch", path=str(full_path), index=index)
        return
    steps[index] = full_item


def _extract_codex_content_text(content: Any, *, allowed_types: Collection[str]) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and str(item.get("type") or "").lower() in allowed_types:
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _extract_codex_tool_output(output: Any) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return _extract_codex_content_text(
            output, allowed_types=("text", "input_text", "output_text"),
        )
    if output is not None:
        return json.dumps(output, ensure_ascii=False)
    return ""


def _read_codex_rollout(
    transcript_path: str | None,
) -> tuple[list[dict[str, Any]], bool, bool, bool, bool]:
    """Project a Codex rollout JSONL file into canonical Turn Pilot steps."""
    if not transcript_path:
        return [], False, False, False, False
    path = Path(transcript_path)
    if not path.is_file():
        log_event("transcript_missing", path=str(path))
        return [], False, False, False, False
    nodes: list[dict[str, Any]] = []
    call_nodes: dict[str, dict[str, Any]] = {}
    complete = True
    valid_records = 0
    has_user_input = False
    turn_aborted = False
    turn_completed = False
    next_turn_started = False
    active_turn_id = ""
    last_user_turn_id = ""
    pending_user_dedup: tuple[str, int, str, str] | None = None
    turn_assistant_texts: set[str] = set()
    last_fallback_node_idx: int | None = None
    last_fallback_text = ""

    def emit_user_input(source: str, raw_text: str, record_turn_id: str) -> None:
        nonlocal has_user_input, last_user_turn_id, turn_aborted, turn_completed, next_turn_started
        nonlocal pending_user_dedup, last_fallback_node_idx, last_fallback_text
        text = raw_text.strip()
        effective_turn_id = record_turn_id or active_turn_id
        if pending_user_dedup is not None:
            prev_source, prev_idx, prev_text, prev_turn_id = pending_user_dedup
            if (
                prev_source != source
                and prev_text == text
                and (not prev_turn_id or not effective_turn_id or prev_turn_id == effective_turn_id)
            ):
                if effective_turn_id and not nodes[prev_idx]["step"].get("turn_id"):
                    nodes[prev_idx]["step"]["turn_id"] = effective_turn_id
                if effective_turn_id and not last_user_turn_id:
                    last_user_turn_id = effective_turn_id
                pending_user_dedup = None
                return
        nodes.append(
            {"step": {"type": "USER_INPUT", "content": text, "turn_id": effective_turn_id}}
        )
        pending_user_dedup = (source, len(nodes) - 1, text, effective_turn_id)
        has_user_input = True
        last_user_turn_id = effective_turn_id
        turn_aborted = False
        turn_completed = False
        next_turn_started = False
        turn_assistant_texts.clear()
        last_fallback_node_idx = None
        last_fallback_text = ""

    def emit_checkpoint() -> None:
        nonlocal pending_user_dedup, last_fallback_node_idx
        pending_user_dedup = None
        last_fallback_node_idx = None
        if not nodes or nodes[-1]["step"].get("type") != "CHECKPOINT":
            nodes.append({"step": {"type": "CHECKPOINT"}})

    try:
        with path.open("rb") as handle:
            for raw_line in handle:
                try:
                    line = raw_line.decode("utf-8").strip()
                    if not line:
                        continue
                    record = json.loads(line)
                except ValueError:
                    complete = False
                    continue
                if not isinstance(record, dict):
                    complete = False
                    continue
                valid_records += 1
                record_type = record.get("type")
                payload = record.get("payload")
                if record_type == "compacted":
                    emit_checkpoint()
                    continue
                if not isinstance(payload, dict):
                    continue
                if record_type == "turn_context":
                    turn_id = str(payload.get("turn_id") or "")
                    if turn_id:
                        active_turn_id = turn_id
                    continue
                if record_type == "event_msg":
                    event_type = payload.get("type")
                    record_turn_id = str(payload.get("turn_id") or "")
                    if record_turn_id:
                        active_turn_id = record_turn_id
                    if event_type == "task_started":
                        pending_user_dedup = None
                        if has_user_input and (
                            turn_completed
                            or (record_turn_id and last_user_turn_id and record_turn_id != last_user_turn_id)
                        ):
                            next_turn_started = True
                        turn_completed = False
                        continue
                    if event_type == "task_complete":
                        if not next_turn_started and (
                            not record_turn_id or not last_user_turn_id or record_turn_id == last_user_turn_id
                        ):
                            turn_completed = True
                        pending_user_dedup = None
                        continue
                    if event_type == "turn_aborted":
                        turn_aborted = True
                        turn_completed = False
                        pending_user_dedup = None
                        continue
                    if event_type == "user_message":
                        emit_user_input(
                            "user_message", str(payload.get("message") or ""), record_turn_id
                        )
                        continue
                    if event_type == "agent_message":
                        text = str(payload.get("message") or "")
                        if text and text not in turn_assistant_texts:
                            pending_user_dedup = None
                            last_fallback_node_idx = len(nodes)
                            last_fallback_text = text
                            nodes.append(
                                {"step": {"type": "PLANNER_RESPONSE", "content": text, "tool_calls": []}}
                            )
                            turn_assistant_texts.add(text)
                        continue
                    if event_type == "item_completed":
                        item = payload.get("item")
                        if not isinstance(item, dict):
                            continue
                        item_type = item.get("type")
                        if item_type == "UserMessage":
                            text = _extract_codex_content_text(
                                item.get("content"), allowed_types=("text", "input_text")
                            )
                            emit_user_input("item_completed", text, record_turn_id)
                        elif item_type == "ContextCompaction":
                            emit_checkpoint()
                        elif item_type == "AgentMessage":
                            text = _extract_codex_content_text(
                                item.get("content"), allowed_types=("output_text", "text")
                            )
                            if not text and isinstance(item.get("text"), str):
                                text = item["text"]
                            if text and text not in turn_assistant_texts:
                                pending_user_dedup = None
                                last_fallback_node_idx = len(nodes)
                                last_fallback_text = text
                                nodes.append(
                                    {"step": {"type": "PLANNER_RESPONSE", "content": text, "tool_calls": []}}
                                )
                                turn_assistant_texts.add(text)
                    continue
                if record_type == "response_item":
                    item_type = payload.get("type")
                    if item_type == "function_call":
                        pending_user_dedup = None
                        last_fallback_node_idx = None
                        call_id = str(payload.get("call_id") or "")
                        call_entry = {
                            "name": str(payload.get("name") or ""),
                            "arguments": payload.get("arguments"),
                            "call_id": call_id,
                        }
                        node: dict[str, Any] = {
                            "step": {
                                "type": "PLANNER_RESPONSE",
                                "content": "",
                                "tool_calls": [call_entry],
                            },
                            "output": None,
                        }
                        nodes.append(node)
                        if call_id:
                            call_nodes[call_id] = node
                    elif item_type == "function_call_output":
                        call_id = str(payload.get("call_id") or "")
                        target = call_nodes.get(call_id)
                        if target is not None:
                            output_step: dict[str, Any] = {
                                "type": "TOOL_RESPONSE",
                                "status": "DONE",
                                "content": _extract_codex_tool_output(payload.get("output")),
                            }
                            if payload.get("is_error"):
                                output_step["is_error"] = True
                            target["output"] = output_step
                    elif item_type == "message" and payload.get("role") == "assistant":
                        text = _extract_codex_content_text(
                            payload.get("content"), allowed_types=("output_text", "text")
                        )
                        if text:
                            pending_user_dedup = None
                            if (
                                last_fallback_node_idx is not None
                                and last_fallback_node_idx == len(nodes) - 1
                                and last_fallback_text == text
                            ):
                                last_fallback_node_idx = None
                                turn_assistant_texts.add(text)
                            else:
                                last_fallback_node_idx = None
                                nodes.append(
                                    {"step": {"type": "PLANNER_RESPONSE", "content": text, "tool_calls": []}}
                                )
                                turn_assistant_texts.add(text)
    except OSError as exc:
        log_event("transcript_read_failed", path=str(path), error=str(exc))
        return [], False, False, False, False

    steps: list[dict[str, Any]] = []
    for node in nodes:
        steps.append(node["step"])
        output_step = node.get("output")
        if output_step is not None:
            steps.append(output_step)

    if valid_records == 0:
        complete = False
    if not complete:
        log_event("transcript_incomplete", path=str(path), steps=len(steps))
    return steps, complete, turn_aborted, turn_completed, next_turn_started


def _read_codex_steps(
    transcript_path: str | None,
) -> tuple[list[dict[str, Any]], bool, bool]:
    steps, complete, turn_aborted, _, _ = _read_codex_rollout(transcript_path)
    return steps, complete, turn_aborted


def read_steps(
    transcript_path: str | None, *, hydrate: bool = True, host: str = "agy",
) -> tuple[list[dict[str, Any]], bool]:
    if host == "codex":
        steps, complete, _ = _read_codex_steps(transcript_path)
        return steps, complete
    if not transcript_path:
        return [], False
    path = Path(transcript_path)
    if not path.is_file():
        log_event("transcript_missing", path=str(path))
        return [], False
    steps: list[dict[str, Any]] = []
    complete = True
    try:
        with path.open("rb") as handle:
            for raw_line in handle:
                try:
                    line = raw_line.decode("utf-8").strip()
                    if not line:
                        continue
                    item = json.loads(line)
                except ValueError:
                    complete = False
                    continue
                if not isinstance(item, dict):
                    complete = False
                    continue
                steps.append(item)
    except OSError as exc:
        log_event("transcript_read_failed", path=str(path), error=str(exc))
        return [], False
    if not steps:
        complete = False
    if not complete:
        log_event("transcript_incomplete", path=str(path), steps=len(steps))
        return steps, complete
    if hydrate:
        _hydrate_truncated_steps(steps, path)
    return steps, complete


def current_turn_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for index in range(len(steps) - 1, -1, -1):
        if steps[index].get("type") == "USER_INPUT":
            return steps[index + 1 :]
    return steps


def is_first_invocation_of_turn(steps: list[dict[str, Any]]) -> bool:
    for step in reversed(steps):
        step_type = str(step.get("type") or "")
        if step_type == "USER_INPUT":
            return True
        if step_type in {"PLANNER_RESPONSE", "EPHEMERAL_MESSAGE", "GENERIC", "TOOL_RESPONSE"}:
            return False
    return True


def extract_user_text(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    start = raw.find("<USER_REQUEST>")
    end = raw.find("</USER_REQUEST>", start + len("<USER_REQUEST>")) if start >= 0 else -1
    return (raw[start + len("<USER_REQUEST>"):end] if end >= 0 else raw).strip()


def _has_worker_preamble(text: str) -> bool:
    for line in text.splitlines():
        key, colon, value = line.partition(":")
        token = value.strip()
        if colon and key.strip().lower() in {
            "task id", "dispatch id", "your task id is", "your dispatch id is",
        } and len(token) >= 6:
            if all(char.isascii() and (char.isalnum() or char in "_-") for char in token):
                return True
    return False


def is_dispatched_worker(steps: list[dict[str, Any]], text: str = "") -> bool:
    for key in ("ORCA_DISPATCH_ID", "ORCA_TASK_ID", "ORCA_WORKER_DISPATCH_ID"):
        if os.environ.get(key, "").strip():
            return True
    if text and _has_worker_preamble(text):
        return True
    for step in steps[:4]:
        if step.get("type") == "USER_INPUT":
            if _has_worker_preamble(str(step.get("content") or "")):
                return True
            break
    for step in reversed(steps):
        if step.get("type") == "USER_INPUT":
            return _has_worker_preamble(str(step.get("content") or ""))
    return False


def render_template(template: str, arg: str = "", note: str = "") -> str:
    text = template.strip()
    if not text:
        return ""
    if "{arg}" in text:
        text = text.replace("{arg}", arg.strip())
    elif arg.strip():
        text = f"{text}\n\n{arg.strip()}"
    if note.strip():
        text = f"{text}（补充要求：{note.strip()}）"
    return text.strip()


class _DuplicateTagField(ValueError):
    """Raised from the JSON object hook so duplicate keys fail closed."""


def _collect_tag_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    collected: dict[str, Any] = {}
    for key, value in pairs:
        lowered = str(key).strip().lower()
        if lowered in collected:
            raise _DuplicateTagField(lowered)
        collected[lowered] = value
    return collected


def _parse_json_tag(text: str) -> tuple[dict[str, str], str]:
    try:
        parsed = json.loads(text, object_pairs_hook=_collect_tag_pairs)
    except _DuplicateTagField:
        return {}, "duplicate_field"
    except ValueError:
        return {}, "invalid_json"
    if not isinstance(parsed, dict):
        return {}, "invalid_json"
    values: dict[str, str] = {}
    for key, value in parsed.items():
        if isinstance(value, str):
            values[key] = value.strip()
        else:
            return {}, "invalid_json"
    return values, ""


def _parse_tag_body(body: str) -> tuple[dict[str, str], str]:
    text = body.strip()
    if not text:
        return {}, "empty_tag"
    if text.startswith("{"):
        return _parse_json_tag(text)
    if text.lower() == "scene=none":
        return {"scene": "NONE"}, ""
    return {}, "invalid_json"


def _has_unquoted_comment_delimiter(payload: str) -> bool:
    if not payload.startswith("{"):
        return "<!--" in payload or "-->" in payload
    in_string = False
    escape = False
    for index, char in enumerate(payload):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif payload.startswith("<!--", index) or payload.startswith("-->", index):
            return True
    return False


def _trailing_tag(text: str) -> tuple[str, str] | None:
    """Return the trailing suggestion tag's prefix and payload.

    Sessions opened before the rename still end with ``<!-- autopilot: ... -->``
    in their loaded system prompt, so both names stay readable during the
    transition.
    """
    trimmed = text.rstrip()
    if not trimmed.endswith("-->"):
        return None
    content = trimmed[:-3]
    for position in _find_all_positions(content, "<!--"):
        body = content[position + 4:].strip()
        payload = ""
        for name in ("pilot", "autopilot"):
            lowered = body.lower()
            if not lowered.startswith(name):
                continue
            rest = body[len(name):]
            if rest and not (rest[0].isspace() or rest[0] == ":"):
                continue
            payload = rest.lstrip().removeprefix(":").strip()
            break
        else:
            continue
        if _has_unquoted_comment_delimiter(payload):
            continue
        return content[:position], payload
    return None


def _tag_field(values: dict[str, str], names: tuple[str, ...]) -> tuple[str, bool]:
    """Collapse one logical field across aliases; tag text is never display-cleaned."""
    selected = ""
    for name in names:
        if name not in values:
            continue
        candidate = values[name].strip()
        if not candidate:
            continue
        if selected and candidate != selected:
            return "", True
        selected = candidate
    return selected, False


def parse_suggestion(text: str) -> dict[str, Any]:
    tag = _trailing_tag(text or "")
    if tag is None:
        return _invalid_suggestion("missing_tag")
    prefix, body = tag
    if _trailing_tag(prefix) is not None:
        return _invalid_suggestion("multiple_tags")
    values, tag_error = _parse_tag_body(body)
    if tag_error:
        return _invalid_suggestion(tag_error)
    if not values:
        return _invalid_suggestion("empty_tag")
    if set(values) - TAG_FIELDS:
        return _invalid_suggestion("unknown_field")
    if (
        "scene" in values
        and "stage" in values
        and values["scene"] != values["stage"]
    ):
        return _invalid_suggestion("conflicting_scene")
    if (
        "gate" in values
        and "action" in values
        and values["gate"].lower() != values["action"].lower()
    ):
        return _invalid_suggestion("conflicting_gate")

    scene = values.get("scene") or values.get("stage") or ""
    gate = (values.get("gate") or values.get("action") or "").lower()
    next_value = (values.get("next") or "").upper()
    loop_value = (values.get("loop") or "").lower()
    if loop_value and loop_value not in LOOP_TAG_VALUES:
        return _invalid_suggestion("invalid_loop")
    if scene.upper() in {"NONE", "SKIP", "WAIT", "WAITING_USER", "ASK_QUESTION"}:
        scene = "NONE"
    elif next_value in {"NONE", "SKIP", "WAIT", "ASK_QUESTION"}:
        scene = "NONE"
    elif not scene:
        return _invalid_suggestion("missing_scene")
    elif gate not in {"auto", "pause"}:
        return _invalid_suggestion("invalid_gate")
    if loop_value == "done" and scene != "NONE":
        return _invalid_suggestion("conflicting_loop")
    if loop_value == "next" and scene != "plan-and-orchestrate":
        return _invalid_suggestion("conflicting_loop")
    if scene == "NONE":
        return {
            "scene": scene,
            "prompt": "",
            "alternatives": [],
            "gate": gate,
            "loop": loop_value,
            "invalid": "",
        }

    primary, conflict = _tag_field(values, ("1", "p1", "prompt"))
    if conflict:
        return _invalid_suggestion("conflicting_prompt")
    if not primary:
        return _invalid_suggestion("missing_prompt")
    alternatives: list[dict[str, Any]] = []
    seen = {primary}
    for index, names in ((2, ("2", "p2", "alt")), (3, ("3", "p3"))):
        value, conflict = _tag_field(values, names)
        if conflict:
            return _invalid_suggestion("duplicate_alternative")
        if value and value not in seen:
            alternatives.append({"index": index, "prompt": value})
            seen.add(value)
    return {
        "scene": scene,
        "prompt": primary,
        "alternatives": alternatives,
        "gate": gate,
        "loop": loop_value,
        "invalid": "",
    }


def _invalid_suggestion(reason: str) -> dict[str, Any]:
    return {
        "scene": "",
        "prompt": "",
        "alternatives": [],
        "gate": "",
        "loop": "",
        "invalid": reason,
    }


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    meta: dict[str, Any] = {}
    for line in text[4:end].splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        value = raw.strip()
        if value.startswith('"'):
            try:
                meta[key.strip()] = json.loads(value)
            except ValueError:
                meta[key.strip()] = value.strip('"')
        elif value in ("true", "false"):
            meta[key.strip()] = value == "true"
        else:
            meta[key.strip()] = value
    return meta, text[end + 5 :]


def scan_scenes() -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Read every scene file, returning unreadable ones instead of hiding them."""
    scenes: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    if not SCENES_DIR.is_dir():
        return scenes, errors
    for path in sorted(SCENES_DIR.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            log_event("scene_read_failed", path=str(path), error=str(exc))
            errors.append(f"{path}: {exc}")
            continue
        meta, body = split_frontmatter(text)
        name = str(meta.get("name") or "")
        if name:
            scenes[name] = {"meta": meta, "body": body, "path": path}
    return scenes, errors


def scene_gate_default(scene: str, scenes: dict[str, dict[str, Any]]) -> str:
    entry = scenes.get(scene)
    if not entry:
        return "pause"
    value = entry["meta"].get("auto_in_gate_mode", True)
    if isinstance(value, str):
        return "auto" if value.strip().lower() == "true" else "pause"
    return "auto" if value else "pause"


def resolve_gate(scene: str, explicit: str, scenes: dict[str, dict[str, Any]]) -> str:
    if explicit == "auto" and scene_gate_default(scene, scenes) == "auto":
        return "auto"
    return "pause"


def _positional_tool_responses(
    turn_steps: list[dict[str, Any]], index: int
) -> list[dict[str, Any]]:
    """Return the tool-response steps that belong to the planner step at ``index``.

    The transcript is positional: every step after a planner step until the
    next planner or user step, in call order, answers that planner's tool
    calls one for one.
    """
    responses: list[dict[str, Any]] = []
    for step in turn_steps[index + 1 :]:
        step_type = step.get("type")
        if step_type in {"PLANNER_RESPONSE", "USER_INPUT"}:
            break
        if step_type in TOOL_RESPONSE_STEP_TYPES:
            responses.append(step)
    return responses


def _is_response_header(line: str) -> bool:
    header, colon, _ = line.partition(":")
    return bool(colon) and " ".join(header.lower().split()) in RESPONSE_METADATA_HEADERS


def _answer_body_lines(content: str) -> list[str]:
    """Return answer lines after stripping leading runtime metadata headers."""
    lines = content.splitlines()
    start = 0
    while start < len(lines) and (
        not lines[start].strip() or _is_response_header(lines[start])
    ):
        start += 1
    return lines[start:]


def _expected_question_count(
    planner_step: dict[str, Any], call: dict[str, Any]
) -> tuple[int | None, str]:
    """Return the call's declared question count, or why it is untrustworthy.

    Every supported question tool declares `questions` as a non-empty list, so
    there is no legitimate unknown count: a truncated call or malformed
    arguments refuse the receipt instead of letting the answer define it.
    """
    if "tool_calls" in _truncated_fields(planner_step):
        return None, "tool_calls_truncated"
    raw_args: Any = call.get("args")
    if raw_args is None:
        raw_args = call.get("input")
    if raw_args is None:
        raw_args = call.get("arguments")
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except ValueError:
            return None, "invalid_question_args"
    if not isinstance(raw_args, dict):
        return None, "invalid_question_args"
    raw_questions = raw_args.get("questions")
    if isinstance(raw_questions, str):
        try:
            raw_questions = json.loads(raw_questions)
        except ValueError:
            return None, "invalid_question_args"
    if (
        not isinstance(raw_questions, list)
        or not raw_questions
        or not all(
            isinstance(item, dict)
            and isinstance(item.get("question"), str)
            and bool(item["question"].strip())
            for item in raw_questions
        )
    ):
        return None, "invalid_question_args"
    return len(raw_questions), ""


def _numbered_answers(body_lines: list[str]) -> dict[int, str] | None:
    """Parse the `ask_question` owner receipt, or None when it is not one."""
    chunks: dict[int, list[str]] = {}
    current: int | None = None
    for line in body_lines:
        header, colon, answer = line.partition(":")
        digits = header[1:]
        if colon and header.startswith("A") and digits and digits[0] in "123456789" and digits.isdecimal():
            index = int(digits)
            if index in chunks:
                return None
            chunks[index] = [answer.lstrip(" \t")]
            current = index
            continue
        if current is None:
            if line.strip():
                return None
            continue
        chunks[current].append(line)
    return {index: "\n".join(lines).strip() for index, lines in chunks.items()}


def _numbered_answers_match(answers: dict[int, str], expected_count: int) -> bool:
    if set(answers) != set(range(1, expected_count + 1)):
        return False
    return all(answer.strip() for answer in answers.values())


def _structured_answer_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return bool(value) and all(
            isinstance(item, str) and item.strip() for item in value
        )
    if isinstance(value, dict):
        inner = value.get("answers")
        return (
            isinstance(inner, list)
            and bool(inner)
            and all(isinstance(item, str) and item.strip() for item in inner)
        )
    return False


def _structured_answers_settled(body: str, expected_count: int) -> bool:
    """Validate the structured `answers` owner receipt."""
    try:
        obj = json.loads(body)
    except ValueError:
        return False
    if not isinstance(obj, dict):
        return False
    if any(obj.get(key) for key in ("error", "is_error", "cancelled", "canceled")):
        return False
    status = obj.get("status")
    if status is not None and (
        not isinstance(status, str)
        or status.strip().lower() not in STRUCTURED_COMPLETED_STATUSES
    ):
        return False
    answers = obj.get("answers")
    if not isinstance(answers, dict) or len(answers) != expected_count:
        return False
    return all(_structured_answer_value(value) for value in answers.values())


def _answer_receipt_settled(
    name: str, body_lines: list[str], expected_count: int
) -> bool:
    """Return whether the receipt answers exactly the declared questions."""
    body = "\n".join(body_lines).strip()
    if name in STRUCTURED_ANSWER_TOOLS and body.startswith("{"):
        return _structured_answers_settled(body, expected_count)
    answers = _numbered_answers(body_lines)
    if answers is None:
        return False
    return _numbered_answers_match(answers, expected_count)


def _response_unsettled_reason(response: Any) -> str | None:
    """Return why a positional response is not an answer, or None when it is."""
    if not isinstance(response, dict):
        return "missing_response"
    if str(response.get("status") or "").upper() != "DONE":
        return "status_not_done"
    if response.get("error") or response.get("is_error"):
        return "response_error"
    if "content" in _truncated_fields(response):
        return "content_truncated"
    content = response.get("content")
    if not isinstance(content, str):
        return "non_string_content"
    if not "\n".join(_answer_body_lines(content)).strip():
        return "empty_answer"
    return None


def _sync_question_picker_open(response: Any) -> bool:
    """Return whether a synchronous question call still lacks a terminal response."""
    return (
        not isinstance(response, dict)
        or str(response.get("status") or "").upper()
        not in TERMINAL_TOOL_RESPONSE_STATUSES
    )


def _question_decision_unsettled_reason(
    planner_step: dict[str, Any], call: dict[str, Any], response: Any
) -> str | None:
    """Return why one question call does not settle its user decision."""
    if call.get("name") not in SYNC_ASK_QUESTION_TOOLS:
        # `request_user_input_async`: its enqueue receipt only proves
        # delivery; it stays pending until a new user turn.
        return "async_question"
    expected_count, args_reason = _expected_question_count(planner_step, call)
    if expected_count is None:
        return args_reason or "invalid_question_args"
    reason = _response_unsettled_reason(response)
    if reason:
        return reason
    body_lines = _answer_body_lines(response["content"])
    if not _answer_receipt_settled(
        str(call.get("name") or ""), body_lines, expected_count
    ):
        return "invalid_answer_receipt"
    return None


def _is_pre_dispatch_invalid_sync_question(
    call: dict[str, Any], response: Any, reason: str
) -> bool:
    """Return True only when an `INVALID` synchronous question has pre-dispatch provenance.

    Explicit provenance requires either structural argument rejection
    (`reason == "invalid_question_args"`) or a host argument-validation error
    string starting with `"invalid arguments:"`. Schema-valid `INVALID`
    responses without that provenance stay blocking.
    """
    if (
        call.get("name") not in SYNC_ASK_QUESTION_TOOLS
        or not isinstance(response, dict)
        or str(response.get("status") or "").upper() != "INVALID"
    ):
        return False
    if reason == "invalid_question_args":
        return True
    error = response.get("error")
    return isinstance(error, str) and error.strip().lower().startswith(
        "invalid arguments:"
    )


def _inspect_turn_questions(
    turn_steps: list[dict[str, Any]],
) -> tuple[str | None, bool]:
    """Classify a turn's question decision state and physical picker state.

    Returns `(unsettled_reason, picker_open)` in a single pass:
    - `unsettled_reason` is the first deterministic reason any active question
      call in the turn lacks a positive, complete answer receipt (blocking Turn
      Pilot suggestions and auto-submit). A pre-dispatch `INVALID` synchronous
      question call with explicit invalid-argument provenance
      (`invalid_question_args` or host `error` starting with
      `"invalid arguments:"`) is superseded only when a strictly later
      `PLANNER_RESPONSE` step in the same turn settles a synchronous question
      call; schema-valid `INVALID` responses without that provenance remain
      blocking.
    - `picker_open` is True only when a synchronous question call on the final
      `PLANNER_RESPONSE` step still lacks a terminal tool response (indicating
      an interactive picker may still own the terminal input).
    """
    last_planner_index = -1
    for index, step in enumerate(turn_steps):
        if step.get("type") == "PLANNER_RESPONSE":
            last_planner_index = index
    picker_open = False
    last_settled_sync_index = -1
    unsettled: list[tuple[int, str, bool]] = []
    for index, step in enumerate(turn_steps):
        if step.get("type") != "PLANNER_RESPONSE":
            continue
        calls = step.get("tool_calls")
        if not isinstance(calls, list):
            continue
        questions = [
            (offset, call)
            for offset, call in enumerate(calls)
            if isinstance(call, dict) and call.get("name") in ASK_QUESTION_TOOLS
        ]
        if not questions:
            continue
        responses = _positional_tool_responses(turn_steps, index)
        for offset, call in questions:
            response = responses[offset] if offset < len(responses) else None
            if (
                index == last_planner_index
                and call.get("name") in SYNC_ASK_QUESTION_TOOLS
                and _sync_question_picker_open(response)
            ):
                picker_open = True
            reason = _question_decision_unsettled_reason(step, call, response)
            if reason is None:
                last_settled_sync_index = index
            else:
                unsettled.append(
                    (
                        index,
                        reason,
                        _is_pre_dispatch_invalid_sync_question(
                            call, response, reason
                        ),
                    )
                )
    unsettled_reason = next(
        (
            reason
            for index, reason, pre_dispatch_invalid in unsettled
            if not (pre_dispatch_invalid and index < last_settled_sync_index)
        ),
        None,
    )
    return unsettled_reason, picker_open


def _async_question_waited_in_turn(turn_steps: list[dict[str, Any]]) -> bool:
    """Return True when a wait tool ran after the turn's last async question."""
    last_async_pos: tuple[int, int] | None = None
    last_wait_pos: tuple[int, int] | None = None
    for step_index, step in enumerate(turn_steps):
        if step.get("type") != "PLANNER_RESPONSE":
            continue
        calls = step.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call_offset, call in enumerate(calls):
            if not isinstance(call, dict):
                continue
            name = call.get("name")
            pos = (step_index, call_offset)
            if name in ASYNC_ASK_QUESTION_TOOLS:
                last_async_pos = pos
            elif name in ASYNC_QUESTION_WAIT_TOOLS:
                last_wait_pos = pos
    return (
        last_async_pos is not None
        and last_wait_pos is not None
        and last_wait_pos > last_async_pos
    )


def ask_question_unsettled_reason(turn_steps: list[dict[str, Any]]) -> str | None:
    """Return why the turn still waits on the user, or None when it does not.

    A synchronous question tool blocks inside the current user turn: the
    runtime appends its positional tool response and resumes the planner in
    the same turn once the user answers. Only a `DONE` owner receipt answering
    exactly the declared question count settles the call — numbered `A1:`
    lines for `ask_question`, or a structured `answers` object for
    `AskUserQuestion` / `request_user_input`. A pre-dispatch `INVALID`
    synchronous question call with explicit invalid-argument provenance
    (`invalid_question_args` or host `error` starting with
    `"invalid arguments:"`) is superseded only when a strictly later
    `PLANNER_RESPONSE` step in the same turn settles a synchronous question;
    schema-valid `INVALID` responses without that provenance remain blocking.
    An async question is never settled by its enqueue receipt — it waits for
    the next user turn.
    """
    return _inspect_turn_questions(turn_steps)[0]


def _session_digest(conversation_id: str) -> str:
    return hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()[:24]


def session_path(conversation_id: str) -> Path:
    return STATE_DIR / f"session-{_session_digest(conversation_id)}.json"


def state_lock_path(conversation_id: str) -> Path:
    return STATE_DIR / f"session-{_session_digest(conversation_id)}.lock"


_MAX_LOCK_RETRIES = 64


def _same_inode(fd: int, path: Path) -> bool:
    fd_stat = os.fstat(fd)
    try:
        path_stat = path.stat()
    except FileNotFoundError:
        return False
    return (fd_stat.st_dev, fd_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino)


@contextmanager
def _file_lock(path: Path, *, blocking: bool = True, create: bool = True):
    """Acquire an exclusive lock verified against the live pathname identity.

    After ``flock`` succeeds, the open descriptor is checked against the live
    ``(st_dev, st_ino)`` of ``path``. If another process unlinked the lock file
    while we waited (for example during stale session pruning), blocking callers
    release the detached descriptor and reopen ``path`` so all writers serialize
    on one live inode; non-blocking callers yield ``None``.
    """
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    handle = None
    fd = -1
    for _ in range(_MAX_LOCK_RETRIES):
        if create:
            handle = path.open("a+", encoding="utf-8")
        else:
            try:
                raw_fd = os.open(path, os.O_RDWR)
            except FileNotFoundError:
                yield None
                return
            handle = os.fdopen(raw_fd, "r+", encoding="utf-8")
        fd = handle.fileno()
        try:
            fcntl.flock(fd, mode)
        except BlockingIOError:
            handle.close()
            if blocking:
                raise
            yield None
            return
        except BaseException:
            handle.close()
            raise
        try:
            matched = _same_inode(fd, path)
        except BaseException:
            fcntl.flock(fd, fcntl.LOCK_UN)
            handle.close()
            raise
        if matched:
            break
        fcntl.flock(fd, fcntl.LOCK_UN)
        handle.close()
        handle = None
        if not blocking:
            yield None
            return
    else:
        raise OSError(f"lock file repeatedly detached: {path}")
    try:
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            handle.close()


# Lock order: hooks may hold a session lock before taking the profile lock.
# Profile writers never acquire session locks or scan session state.
@contextmanager
def state_lock(conversation_id: str):
    with _file_lock(state_lock_path(conversation_id)):
        yield


def load_state(conversation_id: str) -> dict[str, Any] | None:
    """Return session state; None when an existing file cannot be trusted.

    A missing file is a first run (`{}`). A corrupt or unreadable file is not
    evidence of a fresh session: hooks must neither overwrite it nor auto-send
    from a guessed state.
    """
    path = session_path(conversation_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        log_event("state_read_failed", cid=conversation_id, error=str(exc))
        return None
    try:
        value = json.loads(text)
    except ValueError as exc:
        log_event("state_corrupt", cid=conversation_id, error=str(exc))
        return None
    if not isinstance(value, dict):
        log_event("state_not_object", cid=conversation_id)
        return None
    return value


def backup_state(conversation_id: str) -> bool:
    """Copy an unusable session file aside as evidence, leaving the original in place.

    The corrupt main file keeps blocking every hook until a rebuilt state is
    atomically persisted over it, so a failed rebuild can never look like a
    first run.
    """
    path = session_path(conversation_id)
    backup = path.with_name(f"{path.name}.corrupt-{time.time_ns()}")
    try:
        shutil.copy2(path, backup)
    except OSError as exc:
        log_event("state_backup_failed", cid=conversation_id, error=str(exc))
        return False
    log_event("state_backup_created", cid=conversation_id, backup=str(backup))
    return True


def save_state(conversation_id: str, state: dict[str, Any]) -> bool:
    state["conversation_id"] = conversation_id
    state["updated_at"] = time.time()
    return save_json(session_path(conversation_id), state)


def _try_unlink_stale_session(json_path: Path, cutoff_ts: float) -> bool:
    """Unlink one stale ``session-*.json`` (and its stale lock) via ``_file_lock``."""
    try:
        if json_path.is_symlink() or not json_path.is_file():
            return False
        if json_path.stat().st_mtime > cutoff_ts:
            return False
    except OSError:
        return False
    lock_path = json_path.with_suffix(".lock")
    try:
        if lock_path.is_symlink():
            return False
        lock_existed = lock_path.exists()
        with _file_lock(lock_path, blocking=False, create=True) as fd:
            if fd is None:
                return False
            try:
                json_stat = json_path.stat()
            except FileNotFoundError:
                return False
            if json_stat.st_mtime > cutoff_ts:
                return False
            json_path.unlink(missing_ok=True)
            try:
                if (not lock_existed) or os.fstat(fd).st_mtime <= cutoff_ts:
                    lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            return True
    except OSError:
        return False


def _try_unlink_orphan_lock(lock_path: Path, cutoff_ts: float) -> bool:
    """Unlink one stale orphan ``session-*.lock`` (no matching ``.json``) via ``_file_lock``."""
    json_path = lock_path.with_suffix(".json")
    try:
        if lock_path.is_symlink() or not lock_path.is_file():
            return False
        if json_path.exists() or json_path.is_symlink():
            return False
        if lock_path.stat().st_mtime > cutoff_ts:
            return False
        with _file_lock(lock_path, blocking=False, create=False) as fd:
            if fd is None:
                return False
            if json_path.exists() or json_path.is_symlink():
                return False
            if os.fstat(fd).st_mtime > cutoff_ts:
                return False
            lock_path.unlink(missing_ok=True)
            return True
    except OSError:
        return False


def _touch_prune_stamp(stamp_path: Path, now: float) -> None:
    temp = stamp_path.with_name(f".prune.stamp.{os.getpid()}.tmp")
    try:
        temp.write_text(f"{now:.6f}\n", encoding="utf-8")
        os.replace(temp, stamp_path)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass


def _prune_stale_state_files(
    max_age_days: int = STATE_PRUNE_MAX_AGE_DAYS,
    min_interval_seconds: int = STATE_PRUNE_MIN_INTERVAL_SECONDS,
) -> int:
    """Best-effort, throttled pruning of stale ``session-*.json`` and ``.lock`` files."""
    try:
        if not STATE_DIR.is_dir():
            return 0
        now = time.time()
        stamp_path = STATE_DIR / STATE_PRUNE_STAMP_NAME
        if min_interval_seconds > 0:
            try:
                if now - stamp_path.stat().st_mtime < min_interval_seconds:
                    return 0
            except FileNotFoundError:
                pass
            except OSError:
                return 0
        cutoff_ts = now - max_age_days * 86400
        pruned = 0
        for json_path in sorted(STATE_DIR.glob("session-*.json")):
            if _try_unlink_stale_session(json_path, cutoff_ts):
                pruned += 1
        for lock_path in sorted(STATE_DIR.glob("session-*.lock")):
            if _try_unlink_orphan_lock(lock_path, cutoff_ts):
                pruned += 1
        _touch_prune_stamp(stamp_path, now)
        return pruned
    except OSError:
        return 0


def turn_identity(steps: list[dict[str, Any]]) -> str:
    last_user_index = -1
    last_planner = ""
    for index, step in enumerate(steps):
        if step.get("type") == "USER_INPUT":
            last_user_index = index
        elif step.get("type") == "PLANNER_RESPONSE":
            last_planner = str(step.get("content") or "")
    digest = hashlib.sha256(last_planner.encode("utf-8")).hexdigest()[:16]
    return f"{last_user_index}:{len(steps)}:{digest}"


def _user_turn_entries(
    steps: list[dict[str, Any]], *, host: str = "agy",
) -> list[tuple[int, dict[str, Any]]]:
    if host == "codex":
        return [
            (ordinal, step)
            for ordinal, step in enumerate(
                step for step in steps if step.get("type") == "USER_INPUT"
            )
        ]
    return [
        (index, step)
        for index, step in enumerate(steps)
        if step.get("type") == "USER_INPUT"
    ]


def turn_user_identity(steps: list[dict[str, Any]], *, host: str = "agy") -> str:
    entries = _user_turn_entries(steps, host=host)
    if not entries:
        return ""
    turn_index, step = entries[-1]
    content = str(step.get("content") or "")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    return f"{turn_index}:{digest}"


def _parse_user_turn_index(turn_id: str) -> int | None:
    index_text, sep, digest = turn_id.partition(":")
    if (
        not sep
        or not index_text
        or not digest
        or digest.strip() != digest
        or ":" in digest
        or not (index_text.isascii() and index_text.isdigit())
    ):
        return None
    return int(index_text)


def _is_stale_user_turn(current: str, incoming: str) -> bool:
    if not current or current == "missing" or current == incoming:
        return False
    current_index = _parse_user_turn_index(current)
    incoming_index = _parse_user_turn_index(incoming)
    if current_index is None or incoming_index is None:
        return True
    return incoming_index <= current_index


def _reject_stale_stop_turn(
    conversation_id: str, current_user_turn: str, user_turn: str
) -> bool:
    if not _is_stale_user_turn(current_user_turn, user_turn):
        return False
    log_event(
        "stop_stale_turn",
        cid=conversation_id,
        current=current_user_turn,
        incoming=user_turn,
    )
    return True


def _stop_turn_is_stale_in_session(conversation_id: str, user_turn: str) -> bool:
    if not user_turn:
        return False
    with state_lock(conversation_id):
        state = load_state(conversation_id)
    if not isinstance(state, dict):
        return False
    return _reject_stale_stop_turn(
        conversation_id, str(state.get("current_user_turn_id") or ""), user_turn
    )


def _parse_control_commands(
    text: str,
) -> tuple[str, str, tuple[bool, str], dict[str, Any] | None]:
    worker_target = worker_command_target(text)
    mode_target = _named_command(text, {"mode"}, {"gate", "confirm", "off", "status"})
    re_review = parse_re_review_command(text)
    loop_cmd = parse_loop_command(text)
    return worker_target, mode_target, re_review, loop_cmd


def _apply_turn_entry(
    conversation_id: str,
    state: dict[str, Any],
    *,
    user_turn: str,
    text: str,
    is_control_cmd: bool,
    allow_manual_unfreeze: bool = True,
) -> tuple[list[Any], str, str, str, tuple[int, int] | None]:
    """Apply the single authoritative user-turn entry transition to session state."""
    state["current_user_turn_id"] = user_turn or "missing"
    auto_text = str(state.get("auto_submitted_text") or "")
    manual_input = not auto_text or text != auto_text
    pending_req = str(state.get("delivery_request_id") or "")
    unconfirmed_req = str(state.get("unconfirmed_request_id") or "")
    _clear_delivery_confirmation(state)
    if manual_input:
        if allow_manual_unfreeze:
            state["consecutive_auto_turns"] = 0
    elif pending_req:
        state.update(last_confirmed_request_id=pending_req, delivery_status="none")
    elif state.get("delivery_status") == "unknown":
        state["delivery_status"] = "none"
        details = {"request_id": unconfirmed_req} if unconfirmed_req else {}
        log_event(
            "auto_submitted",
            cid=conversation_id,
            scene=str(state.get("scene") or ""),
            verified=True,
            late=True,
            **details,
        )
    if (
        state.get("delivery_status") in {"pending", "unknown"}
        and manual_input
        and allow_manual_unfreeze
    ):
        previous_status = str(state.get("delivery_status") or "")
        state["delivery_status"] = "cleared"
        state["last_settled_turn_id"] = ""
        log_event(
            "delivery_state_cleared",
            cid=conversation_id,
            status=previous_status,
        )
    elif state.get("delivery_status") not in {"pending", "unknown"}:
        state["delivery_status"] = "none"
    state["auto_submitted_text"] = ""
    candidates = state.get("candidates") or []
    candidate_turn = str(state.get("candidate_turn_id") or "")
    state["candidates"] = []
    state["candidate_turn_id"] = ""

    candidate, note = _command_parts(text, comma=True)
    advanced_wave: tuple[int, int] | None = None
    if (
        not is_control_cmd
        and _matched_loop_next_candidate(
            candidates,
            text=text,
            manual_input=manual_input,
            candidate_index=candidate,
        )
        is not None
    ):
        active_loop = _active_loop(state)
        if active_loop is not None and active_loop["wave"] < active_loop["max_waves"]:
            active_loop["wave"] += 1
            advanced_wave = (active_loop["wave"], active_loop["max_waves"])
    return candidates, candidate_turn, candidate, note, advanced_wave


def _caught_up_user_input(
    steps: list[dict[str, Any]], current_user_turn: str, *, host: str = "agy",
) -> tuple[str | None, str]:
    """Return `(user_text, "")` when exactly one readable user turn elapsed."""
    current_index = _parse_user_turn_index(current_user_turn)
    if current_index is None:
        return None, "unparseable_current_turn"
    newer_user_steps = [
        step
        for index, step in _user_turn_entries(steps, host=host)
        if index > current_index
    ]
    if len(newer_user_steps) != 1:
        return None, "multiple_turns_skipped"
    step = newer_user_steps[0]
    if "content" in _truncated_fields(step) or not isinstance(step.get("content"), str):
        return None, "user_input_truncated"
    return extract_user_text(step["content"]), ""


def _reconcile_stop_catch_up(
    conversation_id: str,
    state: dict[str, Any],
    *,
    steps: list[dict[str, Any]],
    previous_user_turn: str,
    user_turn: str,
    host: str = "agy",
) -> None:
    """Reconcile a missed PreInvocation when Stop observes a strictly newer user turn."""
    advanced_wave: tuple[int, int] | None = None
    loop_cleared = False
    unverified_reason = ""
    if previous_user_turn == "missing":
        has_loop_next = any(
            isinstance(item, dict) and item.get("loop_next") is True
            for item in (state.get("candidates") or [])
        )
        if has_loop_next:
            unverified_reason = "missing_previous_turn"
        if (
            state.get("candidates")
            or state.get("auto_submitted_text")
            or state.get("delivery_status") in {"accepted", "pending", "unknown"}
        ):
            _apply_turn_entry(
                conversation_id,
                state,
                user_turn=user_turn,
                text="",
                is_control_cmd=True,
                allow_manual_unfreeze=not has_loop_next,
            )
        else:
            state["current_user_turn_id"] = user_turn
    else:
        caught_up_text, unverified_reason = _caught_up_user_input(
            steps, previous_user_turn, host=host,
        )
        if caught_up_text is not None:
            worker_target, mode_target, (is_rr, _), loop_cmd = _parse_control_commands(
                caught_up_text
            )
            is_control_cmd = bool(
                worker_target or mode_target or is_rr or loop_cmd is not None
            )
            if is_rr or (
                loop_cmd is not None and loop_cmd.get("action") in {"start", "off"}
            ):
                unverified_reason = "missed_loop_command"
            elif not caught_up_text:
                unverified_reason = "user_input_empty"
            _, _, _, _, advanced_wave = _apply_turn_entry(
                conversation_id,
                state,
                user_turn=user_turn,
                text=caught_up_text,
                is_control_cmd=is_control_cmd or bool(unverified_reason),
                allow_manual_unfreeze=(unverified_reason != "user_input_empty"),
            )
        else:
            _apply_turn_entry(
                conversation_id,
                state,
                user_turn=user_turn,
                text="",
                is_control_cmd=True,
                allow_manual_unfreeze=(unverified_reason == "multiple_turns_skipped"),
            )
    if unverified_reason and state.pop("loop", None) is not None:
        loop_cleared = True
        _commit_loop_state(conversation_id, state, "stop_catchup_loop_unverified")
        log_event(
            "loop_accounting_unverified",
            cid=conversation_id,
            reason=unverified_reason,
            previous=previous_user_turn,
            incoming=user_turn,
        )
    elif advanced_wave is not None:
        _commit_loop_state(conversation_id, state, "stop_catchup_loop_advance")
        log_event(
            "loop_wave_advanced",
            cid=conversation_id,
            wave=advanced_wave[0],
            max_waves=advanced_wave[1],
            source="stop_catchup",
        )
    elif not save_state(conversation_id, state):
        log_event("stop_catchup_state_save_failed", cid=conversation_id)
    log_event(
        "stop_turn_caught_up",
        cid=conversation_id,
        previous=previous_user_turn,
        incoming=user_turn,
        wave_advanced=advanced_wave is not None,
        loop_cleared=loop_cleared,
    )


def _clear_delivery_request(state: dict[str, Any]) -> None:
    state.update(delivery_request_id="", delivery_deadline_at=0.0)


def _clear_delivery_confirmation(state: dict[str, Any]) -> None:
    _clear_delivery_request(state)
    state.update(last_confirmed_request_id="", unconfirmed_request_id="", rejected_reason="")


def clear_suggestion(state: dict[str, Any]) -> None:
    state.update(
        {
            "scene": "NONE",
            "gate_action": "pause",
            "primary_text": "",
            "candidates": [],
            "candidate_turn_id": "",
            "auto_submitted_text": "",
        }
    )
    _clear_delivery_confirmation(state)
    if state.get("delivery_status") not in {"pending", "unknown"}:
        state["delivery_status"] = "none"


def orca_binary() -> str:
    configured = os.environ.get("ORCA_CLI_COMMAND", "").strip()
    if configured:
        return configured
    return shutil.which("orca") or "orca"


def run_orca(args: list[str], timeout: float) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            [orca_binary(), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log_event("orca_call_failed", args=args, error=str(exc))
        return None


def same_path(left: str, right: str) -> bool:
    if not left or not right:
        return False
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return left.rstrip("/") == right.rstrip("/")


def _agent_identity_for_host(host: str) -> str:
    return ORCA_AGENT_IDS.get(host, "antigravity")


def _connected_terminals(agent_identity: str = "antigravity") -> list[dict[str, Any]]:
    result = run_orca(["terminal", "list", "--json"], timeout=3)
    if result is None or result.returncode != 0:
        log_event("terminal_list_failed", returncode=None if result is None else result.returncode)
        return []
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        log_event("terminal_list_invalid", error=str(exc))
        return []
    result_data = payload.get("result") if isinstance(payload, dict) else None
    terminals = result_data.get("terminals") if isinstance(result_data, dict) else None
    if not isinstance(terminals, list):
        log_event("terminal_list_invalid", reason="missing_terminals")
        return []
    return [
        item
        for item in terminals
        if isinstance(item, dict)
        and item.get("agentIdentity") == agent_identity
        and item.get("connected") is True
    ]


def _connected_antigravity_terminals() -> list[dict[str, Any]]:
    return _connected_terminals("antigravity")


def _terminals_for_agent(agent_identity: str) -> list[dict[str, Any]]:
    if agent_identity == "antigravity":
        return _connected_antigravity_terminals()
    return _connected_terminals(agent_identity)


def _is_structured_chat_env(explicit_handle: str = "") -> bool:
    if explicit_handle.strip() or os.environ.get("ORCA_TERMINAL_HANDLE", "").strip():
        return False
    return (
        os.environ.get("ORCA_STRUCTURED_SESSION", "").strip() == "1"
        or bool(os.environ.get("ORCA_AGENT_SESSION_ID", "").strip())
    )


def _normalize_chat_session_id(raw: str) -> str:
    session_id = raw.strip().removeprefix("orca_session_id:")
    if not session_id or not session_id.isprintable() or any(c.isspace() for c in session_id):
        return ""
    return f"orca_session_id:{session_id}"


def _resolve_chat_binding(agent_identity: str) -> str:
    address = _normalize_chat_session_id(os.environ.get("ORCA_AGENT_SESSION_ID", ""))
    if not address:
        log_event("chat_binding_missing", agent=agent_identity)
        return ""
    result = run_orca(["agent", "show", address, "--json"], timeout=3)
    if result is None or result.returncode != 0:
        log_event("chat_show_failed", address=address, agent=agent_identity, returncode=None if result is None else result.returncode)
        return ""
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        log_event("chat_show_invalid", address=address, error=str(exc))
        return ""
    result_data = payload.get("result") if isinstance(payload, dict) and payload.get("ok") is True else None
    if not isinstance(result_data, dict):
        log_event("chat_show_invalid", address=address, reason="invalid_payload")
        return ""
    if result_data.get("kind") != "chat":
        log_event("chat_binding_mismatch", address=address, agent=agent_identity, kind=str(result_data.get("kind") or ""))
        return ""
    places = result_data.get("places")
    if not isinstance(places, list) or not places:
        log_event("chat_binding_missing", address=address, agent=agent_identity, reason="no_places")
        return ""
    if not any(isinstance(p, dict) and p.get("kind") == "chat" and p.get("agent") == agent_identity for p in places):
        log_event("chat_binding_mismatch", address=address, agent=agent_identity)
        return ""
    return address


def _resolve_delivery_binding(
    workspace_path: str, explicit_handle: str = "", *, agent_identity: str = "antigravity",
    expected_incarnation: str = "",
) -> tuple[str, str, str]:
    if _is_structured_chat_env(explicit_handle):
        return "chat", _resolve_chat_binding(agent_identity), ""
    handle, incarnation = _resolve_terminal_binding(
        workspace_path, explicit_handle, agent_identity=agent_identity, expected_incarnation=expected_incarnation,
    )
    return "terminal", handle, incarnation


def _resolve_terminal_binding(
    workspace_path: str, explicit_handle: str = "", *, agent_identity: str = "antigravity",
    expected_incarnation: str = "",
) -> tuple[str, str]:
    if not workspace_path:
        log_event("terminal_workspace_missing")
        return "", ""
    requested = explicit_handle.strip() or os.environ.get("ORCA_TERMINAL_HANDLE", "").strip()
    candidates = [
        item for item in _terminals_for_agent(agent_identity)
        if item.get("writable", True) is not False
    ]
    if requested:
        matched = [
            item for item in candidates if str(item.get("handle") or "") == requested
        ]
        if len(matched) != 1:
            log_event("terminal_binding_missing", handle=requested, candidates=len(candidates))
            return "", ""
        if not same_path(str(matched[0].get("worktreePath") or ""), workspace_path):
            log_event("terminal_binding_workspace_mismatch", handle=requested)
            return "", ""
        handle = requested
    else:
        matched = [
            item
            for item in candidates
            if same_path(str(item.get("worktreePath") or ""), workspace_path)
        ]
        if len(matched) != 1:
            log_event("terminal_ambiguous", candidates=len(matched), workspace=workspace_path)
            return "", ""
        handle = str(matched[0].get("handle") or "")
    incarnation = str(matched[0].get("incarnationId") or "")
    if expected_incarnation and incarnation != expected_incarnation:
        log_event("terminal_incarnation_mismatch", handle=handle, expected=expected_incarnation, actual=incarnation)
        return "", ""
    return handle, incarnation


def resolve_terminal(
    workspace_path: str, explicit_handle: str = "", *, agent_identity: str = "antigravity",
) -> str:
    return _resolve_terminal_binding(
        workspace_path, explicit_handle, agent_identity=agent_identity,
    )[0]


def _terminal_incarnation_matches(
    handle: str, expected_incarnation: str, *, agent_identity: str = "antigravity",
) -> bool:
    if not expected_incarnation:
        return False
    for terminal in _terminals_for_agent(agent_identity):
        if terminal.get("handle") == handle:
            return terminal.get("incarnationId") == expected_incarnation
    return False


def _start_terminal_send(handle: str, text: str, enter: bool) -> subprocess.Popen[str]:
    args = [orca_binary(), "terminal", "send", "--terminal", handle, "--text", text, "--json"]
    if enter:
        args.append("--enter")
    return subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _start_delivery_send(
    target_kind: str, target_id: str, text: str, *, enter: bool,
) -> subprocess.Popen[str]:
    if target_kind == "chat":
        if not enter:
            raise ValueError("chat surface does not support prefill without submit")
        args = [orca_binary(), "agent", "send", "--id", target_id, "--text", text, "--json"]
        return subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
    return _start_terminal_send(target_id, text, enter=enter)


def _wait_for_delivery_receipt(
    process: subprocess.Popen[str], target_id: str, enter: bool,
    *, target_kind: str = "terminal", timeout: float = 5.0,
) -> tuple[str, dict[str, Any]]:
    kind_field = {"target_kind": target_kind} if target_kind != "terminal" else {}
    with process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            process.kill()
            log_event("send_unknown", handle=target_id, enter=enter, error=str(exc), **kind_field)
            return "unknown", {}
    try:
        payload = json.loads(stdout)
    except ValueError as exc:
        if process.returncode == 0:
            log_event("send_receipt_invalid", handle=target_id, error=str(exc), **kind_field)
            return "unknown", {}
        payload = None
    result_data = payload.get("result") if isinstance(payload, dict) else None
    chat_failed = target_kind == "chat" and isinstance(payload, dict) and payload.get("ok") is False
    if process.returncode != 0 or chat_failed:
        error = payload.get("error") if isinstance(payload, dict) else None
        details: dict[str, Any] = {"error_code": error["code"]} if isinstance(error, dict) and error.get("code") else {}
        if target_kind == "terminal":
            receipt = result_data.get("send") if isinstance(result_data, dict) else None
            if isinstance(receipt, dict) and receipt.get("refusedReason"):
                details["refused_reason"] = receipt["refusedReason"]
        log_event(
            "send_rejected", handle=target_id, enter=enter, returncode=process.returncode,
            stderr=stderr[-500:], stdout=stdout[-500:], **kind_field, **details,
        )
        return "rejected", {}
    if target_kind == "chat":
        if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(result_data, dict):
            log_event("send_receipt_invalid", handle=target_id, reason="invalid_chat_payload", **kind_field)
            return "unknown", {}
        status = result_data.get("status")
        if status == "accepted":
            receipt = result_data.get("receipt")
            if receipt is not None and (not isinstance(receipt, dict) or receipt.get("kind") not in (None, "chat")):
                log_event("send_receipt_invalid", handle=target_id, reason="invalid_chat_receipt", **kind_field)
                return "unknown", {}
            receipt_dict = receipt if isinstance(receipt, dict) else {}
            mutation = result_data.get("mutation") if isinstance(result_data.get("mutation"), dict) else {}
            request_id = str(receipt_dict.get("requestId") or mutation.get("requestId") or "").strip()
            log_event(
                "send_receipt", handle=target_id, target_kind="chat", enter=True,
                accepted=True, delivery=str(receipt_dict.get("delivery") or ""),
            )
            return (
                "accepted",
                {
                    "accepted": True,
                    "prompt": {
                        "requestId": request_id,
                        "observation": "supported" if request_id else "unsupported",
                        "stages": ["input_accepted"],
                        "processIncarnation": "",
                    },
                },
            )
        if status in ("rejected", "refused", "fenced"):
            log_event("send_rejected", handle=target_id, enter=enter, returncode=process.returncode, status=str(status), **kind_field)
            return "rejected", {}
        log_event("send_receipt_invalid", handle=target_id, reason="unexpected_chat_status", **kind_field)
        return "unknown", {}
    receipt = result_data.get("send") if isinstance(result_data, dict) else None
    if isinstance(receipt, dict) and isinstance(receipt.get("accepted"), bool):
        log_event("send_receipt", handle=target_id, enter=enter, accepted=receipt["accepted"])
        return ("accepted" if receipt["accepted"] else "rejected"), receipt
    log_event("send_receipt_invalid", handle=target_id, reason="missing_accepted")
    return "unknown", {}


def injection(message: str) -> dict[str, Any]:
    return {"injectSteps": [{"ephemeralMessage": message}]}


def _format_injection(message: str, host: str = "agy") -> dict[str, Any]:
    if host == "codex":
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": message,
            }
        }
    return injection(message)


def _ps_process(pid: int) -> tuple[int, str, str] | None:
    """Return one process's `(ppid, tty, comm)` or None when it is unknown."""
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "ppid=,tty=,comm="],
            capture_output=True,
            text=True,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    parts = result.stdout.strip().split(None, 2)
    if len(parts) != 3:
        return None
    try:
        ppid = int(parts[0])
    except ValueError:
        return None
    return ppid, parts[1], parts[2]


def _osc_target_from_tty(tty: str) -> tuple[Path, bool] | None:
    """Validate one `ps` tty column and turn it into a `/dev` path."""
    value = tty.strip()
    if not value or value in {"?", "??", "-"} or ".." in value.split("/"):
        return None
    candidate = Path("/dev") / value
    try:
        resolved = candidate.resolve()
        device_root = Path("/dev").resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(device_root):
        return None
    return candidate, False


def _uses_orca_pane() -> bool:
    if os.environ.get("ORCA_STRUCTURED_SESSION", "").strip() == "1":
        return False
    return not _env_value("THE_PILOT_GEMINI_DIR", "ORCA_AUTOPILOT_GEMINI_DIR") and bool(
        os.environ.get("ORCA_PANE_KEY", "").strip()
        or os.environ.get("ORCA_TERMINAL_HANDLE", "").strip()
    )


def _resolve_osc_target(*, allow_predecessor_shell: bool = False) -> tuple[Path, bool] | None:
    """Resolve the Orca pane TTY that owns the agent process.

    Antigravity allocates child PTYs for subprocesses, so `os.ctermid()` inside
    this hook names the wrong terminal. Only the ancestor `agy` process's `ps`
    tty column points at Orca's pane; nested shell shims (`sh -> bash -> agy`)
    are walked for up to three hops after skipping the re-exec Python parent.
    At boot, a shell's TTY can serve as the target before `agy` exists.
    Structured Chat sessions suppress PTY OSC writes before any override.
    Otherwise an explicit override or captured pane binding wins, and
    Gemini-root isolation or non-Orca hosts return before probing devices.
    """
    if _is_structured_chat_env():
        return None
    raw_override = os.environ.get("THE_PILOT_OSC_TARGET")
    if raw_override is not None:
        stripped = raw_override.strip()
        if not stripped or stripped.lower() == "none":
            return None
        is_override = os.environ.get("THE_PILOT_OSC_TARGET_IS_PANE") != "1"
        return Path(stripped).expanduser(), is_override
    if not _uses_orca_pane():
        return None
    skip_python_parent = (
        allow_predecessor_shell or _env_value("THE_PILOT_REEXEC", "ORCA_AUTOPILOT_REEXEC") == "1"
    )
    pid = os.getppid()
    shell_ttys: list[str] = []
    while pid > 1:
        process = _ps_process(pid)
        if process is None:
            break
        ppid, tty, comm = process
        executable = Path(comm.strip().lstrip("-")).name
        if executable == "agy":
            return _osc_target_from_tty(tty)
        if not (skip_python_parent and executable.lower().startswith("python")):
            if executable not in SHELL_WRAPPER_NAMES or len(shell_ttys) == 3:
                break
            shell_ttys.append(tty)
        skip_python_parent = False
        pid = ppid
    if allow_predecessor_shell:
        for tty in shell_ttys:
            target = _osc_target_from_tty(tty)
            if target is not None:
                return target
    return None


def _resolve_boot_osc_target() -> tuple[Path, bool] | None:
    return _resolve_osc_target(allow_predecessor_shell=True)


def _is_owned_character_device(status: os.stat_result) -> bool:
    return stat.S_ISCHR(status.st_mode) and status.st_uid == os.getuid()


def _bound_pane_matches(opened: os.stat_result) -> bool:
    if os.environ.get("THE_PILOT_OSC_TARGET_IS_PANE") != "1":
        return True
    try:
        expected = (int(os.environ["THE_PILOT_OSC_DEV"]), int(os.environ["THE_PILOT_OSC_INO"]))
    except (KeyError, ValueError):
        return False
    return (opened.st_dev, opened.st_ino) == expected


def _open_override_target(target: Path) -> int:
    """Open an explicit `THE_PILOT_OSC_TARGET` for one frame append."""
    if target.exists():
        mode = target.stat().st_mode
        if stat.S_ISCHR(mode) or stat.S_ISFIFO(mode):
            return os.open(target, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    target.parent.mkdir(parents=True, exist_ok=True)
    return os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)


def _write_osc_bytes(fd: int, data: bytes) -> None:
    """Write one frame, draining transient PTY backpressure until the deadline.

    A non-blocking tty slave raises `EAGAIN` while its output ring buffer is
    full (1 KiB on macOS), so a status frame can arrive exactly when agy is
    flushing a TUI redraw. Wait for writability instead of dropping the frame,
    but never spin or block the hook past `OSC_WRITE_TIMEOUT_SECONDS`.
    """
    deadline = time.monotonic() + OSC_WRITE_TIMEOUT_SECONDS
    written = 0
    while written < len(data):
        try:
            count = os.write(fd, data[written:])
        except InterruptedError:
            continue
        except OSError as exc:
            if exc.errno not in {errno.EAGAIN, errno.EWOULDBLOCK}:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            _, writable, _ = select.select([], [fd], [], remaining)
            if not writable:
                raise
            continue
        if count <= 0:
            raise OSError("short_osc_write")
        written += count


def emit_osc_7501(frame: str, *, boot: bool = False) -> bool:
    """Write one paired activity/title frame to Orca's pane."""
    if not frame:
        return False
    resolved = _resolve_boot_osc_target() if boot else _resolve_osc_target()
    if resolved is None:
        return False
    target, is_override = resolved
    data = frame.encode("utf-8")
    try:
        if is_override:
            fd = _open_override_target(target)
        else:
            status = os.stat(target)
            if not _is_owned_character_device(status):
                log_event("osc_status_target_rejected", target=str(target))
                return False
            fd = os.open(target, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            if not is_override:
                # The path may be replaced between stat and open: re-check the
                # descriptor actually opened before writing escape bytes.
                opened = os.fstat(fd)
                if not _is_owned_character_device(opened) or not _bound_pane_matches(opened):
                    log_event("osc_status_target_rejected", target=str(target))
                    return False
            _write_osc_bytes(fd, data)
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        log_event("osc_status_write_failed", target=str(target), error=str(exc))
        return False
    return True


def classify_agy_boot_args(args: Sequence[str]) -> str | None:
    """Resolve the initial frame from agy's Go flag and positional arguments."""
    tokens = iter(args)
    has_interactive_prompt = False
    has_positional_prompt = False
    has_resume = False
    for token in tokens:
        if token == "--":
            has_positional_prompt = any(value.strip() for value in tokens)
            break
        if token == "-" or not token.startswith("-"):
            if token in AGY_MANAGEMENT_COMMANDS:
                return None
            has_positional_prompt = bool(token.strip()) or any(value.strip() for value in tokens)
            break
        flag = token[2:] if token.startswith("--") else token[1:]
        name, separator, value = flag.partition("=")
        if name in AGY_NON_SESSION_FLAGS:
            return None
        if name in AGY_RESUME_BOOL_FLAGS and value.lower() not in {"0", "f", "false"}:
            has_resume = True
        if name in AGY_BOOT_VALUE_FLAGS:
            if not separator:
                value = next(tokens, "")
            if name in AGY_INTERACTIVE_PROMPT_FLAGS and value.strip():
                has_interactive_prompt = True
            if name in AGY_RESUME_VALUE_FLAGS and value:
                has_resume = True
    if has_interactive_prompt or has_positional_prompt:
        return OSC_7501_WORKING
    return OSC_7501_DONE if has_resume else None


def _native_osc_7501_enabled() -> bool:
    return os.environ.get("AGY_CLI_OSC7501", "").strip().lower() == "on"


def _extract_hook_tool_name(payload: Mapping[str, Any]) -> str:
    """Read the invoked tool name deterministically from a tool hook payload."""
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        name = tool_call.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    for key in ("toolName", "tool_name"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _handle_picker_tool_hook(event: str, payload: Mapping[str, Any]) -> int:
    """Guard synchronous interactive pickers with stateless OSC 7501 transitions."""
    tool_name = _extract_hook_tool_name(payload)
    if tool_name in INTERACTIVE_PICKER_TOOLS and not _native_osc_7501_enabled():
        frame = (
            OSC_7501_WAITING_QUESTION
            if event == "PreToolUse"
            else OSC_7501_WORKING
        )
        emit_osc_7501(frame)
    if event == "PostToolUse":
        print("{}", flush=True)
    return 0


def command_announce_boot(agy_args: Sequence[str]) -> int:
    """Announce a prospective interactive launch without holding up agy."""
    if _native_osc_7501_enabled():
        return 0
    try:
        frame = classify_agy_boot_args(agy_args)
        if frame is not None:
            emit_osc_7501(frame, boot=True)
    except Exception as exc:
        log_event("osc_boot_failed", error=repr(exc))
    return 0


@cache
def _running_script_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _sync_and_maybe_reexec(
    event: str, payload: dict[str, Any], *, host: str = "agy",
) -> dict[str, Any] | None:
    # The supervised child uses the updated engine without starting another
    # repair that its parent could interrupt when the re-exec times out.
    if _env_value("THE_PILOT_REEXEC", "ORCA_AUTOPILOT_REEXEC") == "1":
        return None
    updated_engine = PILOT_DIR / "runtime.py"
    try:
        # Capture the running script before the updater can replace it.
        running_sha256 = _running_script_sha256()
        if not maybe_sync_local_engine():
            return None
        if not updated_engine.is_file():
            return None
        if hashlib.sha256(updated_engine.read_bytes()).hexdigest() == running_sha256:
            return None
        command = [sys.executable, str(updated_engine), "hook", "--event", event]
        if host != "agy":
            command.extend(["--host", host])
        result = subprocess.run(
            command,
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=10,
            env={**os.environ, "THE_PILOT_REEXEC": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log_event("engine_reexec_failed", error=str(exc))
        raise HookExecutionError("engine_reexec_failed", str(exc)) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-300:]
        log_event("engine_reexec_failed", returncode=result.returncode, error=detail)
        raise HookExecutionError("engine_reexec_failed", detail)
    try:
        output = json.loads(result.stdout)
    except ValueError as exc:
        log_event("engine_reexec_failed", error=str(exc))
        raise HookExecutionError("engine_reexec_invalid_output", str(exc)) from exc
    if not isinstance(output, dict):
        log_event("engine_reexec_failed", error="output_not_object")
        raise HookExecutionError("engine_reexec_invalid_output", "hook output must be a JSON object")
    return output


def _codex_prompt_entry_user_turn(
    steps: list[dict[str, Any]], text: str, payload: Mapping[str, Any],
) -> str:
    """Compute the Codex user-turn identity before UserMessage is flushed."""
    entries = _user_turn_entries(steps, host="codex")
    payload_turn_id = str(payload.get("turn_id") or "")
    if (
        entries
        and payload_turn_id
        and str(entries[-1][1].get("turn_id") or "") == payload_turn_id
        and extract_user_text(str(entries[-1][1].get("content") or "")) == text
    ):
        ordinal = entries[-1][0]
    else:
        ordinal = len(entries)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"{ordinal}:{digest}"


def handle_prompt_entry(payload: dict[str, Any], *, host: str = "agy") -> dict[str, Any]:
    if host == "codex":
        conversation_id = str(payload.get("session_id") or "")
        text = str(payload.get("prompt") or "").strip()
        transcript_path = payload.get("transcript_path")
        hook_event = "UserPromptSubmit"
    else:
        conversation_id = str(payload.get("conversationId") or "")
        text = extract_user_text(str(payload.get("lastUserInput") or ""))
        transcript_path = payload.get("transcriptPath")
        hook_event = "PreInvocation"
    if not conversation_id or not text:
        return {}
    steps, complete = read_steps(transcript_path, host=host)
    if not complete:
        log_event("pre_invocation_transcript_incomplete", cid=conversation_id)
    if is_dispatched_worker(steps, text):
        return {}
    if host == "agy" and not is_first_invocation_of_turn(steps):
        return {}

    reexec_output = _sync_and_maybe_reexec(hook_event, payload, host=host)
    if reexec_output is not None:
        return reexec_output
    worker_target, mode_target, (is_rr, rr_focus), loop_cmd = _parse_control_commands(text)
    is_control_cmd = bool(worker_target or mode_target or is_rr or loop_cmd is not None)
    config, config_status, config_err = load_config()
    profile, profile_status, profile_err = load_profile()
    if config is not None and profile is not None:
        config = workspace_config(config, profile, payload)
    scenes, scene_errors = scan_scenes()
    if host == "codex":
        user_turn = _codex_prompt_entry_user_turn(steps, text, payload)
    else:
        user_turn = turn_user_identity(steps, host="agy")
    recovery_requested = bool(_named_command(text, {"pilot", "autopilot"}, {"recover"}))
    with state_lock(conversation_id):
        state = load_state(conversation_id)
        failure = _installed_config_failure(
            profile_status,
            profile_err,
            config_status=config_status,
            config_err=config_err,
            scene_errors=scene_errors,
        )
        if failure is not None:
            # Installed inputs must be usable before any recovery or delivery
            # decision. Only touch an existing readable session; a corrupt or
            # absent session file stays exactly as it is.
            code, detail = failure
            if isinstance(state, dict) and session_path(conversation_id).is_file():
                state["auto_submitted_text"] = ""
                state["candidates"] = []
                state["candidate_turn_id"] = ""
                _clear_delivery_confirmation(state)
                if not save_state(conversation_id, state):
                    log_event("pre_state_save_failed", cid=conversation_id)
            log_event(f"pre_invocation_{code}", cid=conversation_id, error=detail)
            raise HookExecutionError(code, detail)
        if state is None:
            # A corrupt file is never rebuilt from an ordinary or auto-continued
            # turn: without the lost state those are indistinguishable. Only an
            # explicit recovery command on a complete transcript proves the user
            # asked for it; every other input merely pauses the pilot.
            if not (recovery_requested and complete and user_turn):
                log_event(
                    "state_recovery_blocked",
                    cid=conversation_id,
                    transcript_complete=complete,
                    user_turn=bool(user_turn),
                )
                return {}
            if not backup_state(conversation_id):
                return _format_injection(RECOVERY_FAILED_MESSAGE, host)
            if not save_state(conversation_id, {"current_user_turn_id": user_turn}):
                log_event("state_recovery_failed", cid=conversation_id)
                return _format_injection(RECOVERY_FAILED_MESSAGE, host)
            log_event("state_recovered", cid=conversation_id)
            return _format_injection(
                "【Pilot 会话状态已恢复】原状态文件已备份留证并重建；"
                "自动投递恢复正常。请用一句话告知用户，无需执行其他操作。",
                host,
            )
        worker_reload_msg = ""
        prev_workers = state.get("loaded_worker_agents")
        prev_models = state.get("loaded_worker_models", {})
        cur_workers = current_worker_agents(profile)
        cur_models = current_worker_models(profile)
        unversioned_existing = bool(state) and not isinstance(prev_workers, list)
        if not state:
            state.update(initial_worker_agents=cur_workers, initial_worker_models=cur_models)
        else:
            state.setdefault("initial_worker_agents", [])
            state.setdefault("initial_worker_models", {})
        last_checkpoint = max(
            (index for index, step in enumerate(steps) if step.get("type") == "CHECKPOINT"),
            default=-1,
        )
        initial_worker_config = state["initial_worker_agents"], state["initial_worker_models"]
        worker_config = cur_workers, cur_models
        if (unversioned_existing
                or isinstance(prev_workers, list) and (prev_workers, prev_models) != worker_config
                or initial_worker_config != worker_config
                and last_checkpoint > state.get("worker_reload_checkpoint", -1)):
            worker_reload_msg = compile_worker_hot_reload(cur_workers, cur_models)
            state["worker_reload_checkpoint"] = last_checkpoint
        state.update(loaded_worker_agents=cur_workers, loaded_worker_models=cur_models)
        candidates, candidate_turn, candidate, note, advanced_wave = _apply_turn_entry(
            conversation_id,
            state,
            user_turn=user_turn,
            text=text,
            is_control_cmd=is_control_cmd,
        )
        loop_mutated = advanced_wave is not None

        if worker_target:
            if worker_target == "status":
                message = worker_priority(cur_workers, cur_models)
            else:
                success, workers, _, models = set_worker_agents(worker_target)
                if success:
                    message = compile_worker_hot_reload(workers, models)
                    worker_reload_msg = ""
                    state.update(
                        loaded_worker_agents=workers, loaded_worker_models=models,
                        worker_reload_checkpoint=last_checkpoint,
                    )
                else:
                    message = "Worker 切换失败，请检查 profile.json 与派生规则文件。"
            if not save_state(conversation_id, state):
                log_event("pre_state_save_failed", cid=conversation_id)
            message = "\n\n".join(p for p in (worker_reload_msg, message) if p)
            return _format_injection(
                message + " 请仅用一句话回复，并以 <!-- pilot: scene=NONE --> 结尾。",
                host,
            )

        if mode_target:
            target = mode_target
            if target == "status":
                scene_count = len(scenes)
                message = (
                    f"【Pilot 状态】当前模式为 `{current_mode(profile)}`，"
                    f"已加载 {scene_count} 个场景文件。{worker_priority(cur_workers, cur_models)}。请用一句话告知用户，无需调用工具。"
                )
            elif not set_mode(target):
                message = "【Pilot】模式切换失败：profile.json 不可读或不可写。"
            else:
                message = (
                    f"【Pilot 模式已切换】当前模式为 `{target}`。"
                    "请用一句话简短告知用户，无需执行其他操作。"
                )
            if not save_state(conversation_id, state):
                log_event("pre_state_save_failed", cid=conversation_id)
            return _format_injection(
                "\n\n".join(p for p in (worker_reload_msg, message) if p),
                host,
            )

        if is_rr:
            had_loop = state.pop("loop", None) is not None
            if had_loop:
                _commit_loop_state(conversation_id, state, "rr_clear")
                log_event("loop_cleared_by_rr", cid=conversation_id)
            elif not save_state(conversation_id, state):
                log_event("pre_state_save_failed", cid=conversation_id)
            message = _render_re_review_prompt(rr_focus)
            log_event("rr_expanded", cid=conversation_id, has_focus=bool(rr_focus))
            return _format_injection(
                "\n\n".join(p for p in (worker_reload_msg, message) if p),
                host,
            )

        if loop_cmd is not None:
            action = loop_cmd["action"]
            committed = False
            if action == "invalid":
                message = (
                    f"【Pilot 循环命令无效】{loop_cmd['error']}"
                    ' 请仅用一句话告知用户，无需调用工具，并以 <!-- pilot: {"scene": "NONE"} --> 结尾。'
                )
            elif action == "status":
                active_loop = _active_loop(state)
                mode_now = current_mode(profile)
                if active_loop is None:
                    status_text = f"当前会话未开启多波收敛循环（可用 `,loop [1-{MAX_LOOP_WAVES}] [目标]` 启动）。"
                else:
                    goal_text = str(active_loop.get("goal") or "").strip() or "沿用本会话原始主题与 Anchor 0"
                    paused_note = (
                        "；当前 Pilot 模式为 `off`，循环已暂停（请先 `,mode gate` 或 `,mode confirm`）"
                        if mode_now == "off"
                        else ""
                    )
                    status_text = (
                        f"当前处于第 {active_loop['wave']}/{active_loop['max_waves']} 波，"
                        f"锚定目标：{goal_text}{paused_note}。"
                    )
                message = (
                    f"【Pilot 多波收敛状态】{status_text}"
                    ' 请仅用一句话告知用户，无需调用工具，并以 <!-- pilot: {"scene": "NONE"} --> 结尾。'
                )
            elif action == "off":
                had_loop = state.pop("loop", None) is not None
                if had_loop:
                    _commit_loop_state(conversation_id, state, "loop_off")
                    committed = True
                log_event("loop_stopped", cid=conversation_id, had_loop=had_loop)
                status_text = (
                    "已关闭当前会话的多波收敛循环。"
                    if had_loop
                    else "当前会话原本未开启多波收敛循环。"
                )
                message = (
                    f"【Pilot 多波收敛已关闭】{status_text}"
                    ' 请仅用一句话告知用户，无需调用工具，并以 <!-- pilot: {"scene": "NONE"} --> 结尾。'
                )
            else:
                mode_now = current_mode(profile)
                if mode_now == "off" or "plan-and-orchestrate" not in scenes:
                    reasons: list[str] = []
                    if mode_now == "off":
                        reasons.append("当前模式为 `off`（请先执行 `,mode gate` 或 `,mode confirm`）")
                    if "plan-and-orchestrate" not in scenes:
                        reasons.append("未启用 `plan-and-orchestrate` 场景")
                    log_event(
                        "loop_start_rejected",
                        cid=conversation_id,
                        mode=mode_now,
                        has_plan_scene="plan-and-orchestrate" in scenes,
                    )
                    message = (
                        f"【Pilot 多波收敛未启动】{'且'.join(reasons)}，已拒绝武装循环。"
                        ' 请仅用一句话告知用户，无需调用工具，并以 <!-- pilot: {"scene": "NONE"} --> 结尾。'
                    )
                else:
                    max_waves = int(loop_cmd["max_waves"])
                    goal = str(loop_cmd["goal"] or "")
                    state["loop"] = {
                        "wave": 1,
                        "max_waves": max_waves,
                        "goal": goal,
                        "announced_wave": 1,
                        "context_checkpoint": last_checkpoint,
                    }
                    _commit_loop_state(conversation_id, state, "loop_start")
                    committed = True
                    log_event(
                        "loop_started",
                        cid=conversation_id,
                        max_waves=max_waves,
                        has_goal=bool(goal),
                    )
                    message = _render_loop_start_prompt(max_waves, goal, host=host)
            if not committed and not save_state(conversation_id, state):
                log_event("pre_state_save_failed", cid=conversation_id)
            return _format_injection(
                "\n\n".join(p for p in (worker_reload_msg, message) if p),
                host,
            )

        loop_context_msg = ""
        active_loop = _active_loop(state)
        if active_loop is not None:
            announced_wave = active_loop.get("announced_wave")
            context_checkpoint = active_loop.get("context_checkpoint", -1)
            if not isinstance(context_checkpoint, int) or isinstance(context_checkpoint, bool):
                context_checkpoint = -1
            if active_loop["wave"] != announced_wave or last_checkpoint > context_checkpoint:
                loop_context_msg = _render_loop_context(active_loop)
                active_loop["announced_wave"] = active_loop["wave"]
                active_loop["context_checkpoint"] = last_checkpoint
                loop_mutated = True

        message = ""
        if candidate in {"1", "2", "3"}:
            selected = int(candidate)
            chosen = next(
                (
                    item
                    for item in candidates
                    if isinstance(item, dict) and item.get("index") == selected
                ),
                None,
            )
            if chosen:
                expanded = render_template(str(chosen.get("prompt") or ""), note=note)
                if expanded:
                    state["last_scene"] = str(chosen.get("scene") or "")
                    message = (
                        f"【Pilot 候选指令 #{selected} 展开】用户选择了第 {selected} 条"
                        f"候选回应，请严格按以下要求执行：\n\n{expanded}"
                    )
                    log_event(
                        "candidate_expanded",
                        cid=conversation_id,
                        index=selected,
                        candidate_turn=candidate_turn,
                    )

        if not message:
            alias, arg = _shortcut_parts(text, comma=True)
            if alias:
                command = find_comma_command(config, alias)
                if command:
                    template = adapt_guidance_for_host(str(command.get("template") or ""), host)
                    expanded = render_template(template, arg=arg)
                    if expanded:
                        state["last_scene"] = str(command.get("scene") or "")
                        state["workflow_type"] = str(command.get("workflow_type") or "")
                        message = (
                            f"【Pilot 快捷命令 `{alias}` 展开】"
                            f"请严格按以下完整要求执行：\n\n{expanded}"
                        )

        if not message:
            key, arg = _shortcut_parts(text)
            if key:
                spec = (config.get("entry_shortcuts") or {}).get(key)
                if isinstance(spec, dict):
                    requires_arg = bool(spec.get("requires_arg", False))
                    if not requires_arg or arg:
                        template = adapt_guidance_for_host(str(spec.get("template") or ""), host)
                        expanded = render_template(template, arg=arg)
                        if expanded:
                            state["workflow_type"] = str(spec.get("workflow_type") or "")
                            message = (
                                f"【Pilot 启动口令 `{key}` 展开】"
                                f"请严格按以下完整要求执行：\n\n{expanded}"
                            )

        if loop_mutated:
            _commit_loop_state(
                conversation_id,
                state,
                "loop_advance" if advanced_wave is not None else "loop_context",
            )
            if advanced_wave is not None:
                log_event(
                    "loop_wave_advanced",
                    cid=conversation_id,
                    wave=advanced_wave[0],
                    max_waves=advanced_wave[1],
                )
        elif not save_state(conversation_id, state):
            log_event("pre_state_save_failed", cid=conversation_id)
        message = "\n\n".join(p for p in (worker_reload_msg, loop_context_msg, message) if p)
        return _format_injection(message, host) if message else {}


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    return handle_prompt_entry(payload, host="agy")


def find_comma_command(config: dict[str, Any], alias: str) -> dict[str, Any] | None:
    commands = config.get("comma_commands")
    if not isinstance(commands, dict):
        return None
    for command in commands.values():
        if not isinstance(command, dict):
            continue
        aliases = [str(item).lower() for item in command.get("aliases") or []]
        if alias in aliases:
            return command
    return None


def _has_unasked_question_lead_in(planner_step: dict[str, Any]) -> bool:
    """Return whether a final planner reply stops at a question lead-in.

    Long Antigravity answers can end right after `请确认以下 2 个问题：`
    without ever emitting the question tool call. Both `content` and
    `tool_calls` must be complete (`TRUNCATING_STEP_FIELDS` must not intersect
    the step) and `tool_calls`, when present, must be a real list; only then
    does a last non-code-fence line ending with a colon prove that shape. A
    truncated prefix ending in a colon is never evidence.
    """
    if planner_step.get("type") != "PLANNER_RESPONSE":
        return False
    if planner_step.get("tool_calls"):
        return False
    if TRUNCATING_STEP_FIELDS.intersection(_truncated_fields(planner_step)):
        return False
    if "tool_calls" in planner_step and not isinstance(planner_step.get("tool_calls"), list):
        return False
    content = planner_step.get("content")
    if not isinstance(content, str):
        return False
    trimmed = content.rstrip()
    if not trimmed:
        return False
    if sum(1 for line in trimmed.splitlines() if line.lstrip().startswith("```")) % 2 == 1:
        return False
    last_line = trimmed.splitlines()[-1].strip()
    if not last_line or last_line.startswith("```") or last_line.endswith("```"):
        return False
    return last_line.endswith(("：", ":"))


def _osc_frame_for_delivery_status(state: dict[str, Any]) -> str:
    """Keep mail out of the composer until delivery is settled."""
    status = str(state.get("delivery_status") or "")
    if status == "accepted":
        return ""
    if status in {"pending", "unknown", "prefilled", "prefill_unknown"}:
        return OSC_7501_WAITING_QUESTION
    if status == "rejected" and state.get("rejected_reason") == "permission":
        return OSC_7501_WAITING_QUESTION
    return OSC_7501_DONE


def _load_stop_settings(
    conversation_id: str, state: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Read installed Stop settings while the caller holds the profile lock."""
    profile, profile_status, profile_err = load_profile()
    scenes, scene_errors = scan_scenes()
    failure = _installed_config_failure(profile_status, profile_err, scene_errors=scene_errors)
    if failure is not None:
        code, detail = failure
        if state is not None and session_path(conversation_id).is_file():
            clear_suggestion(state)
            save_state(conversation_id, state)
        log_event(f"stop_{code}", cid=conversation_id, error=detail)
        raise HookExecutionError(code, detail)
    return profile or {}, scenes


def _admit_auto_submit_policy(
    profile: dict[str, Any],
    scenes: dict[str, dict[str, Any]],
    *,
    scene: str,
    gate_action: str,
    previous_count: int,
) -> tuple[str, str, bool]:
    mode = current_mode(profile)
    gate = resolve_gate(scene, gate_action, scenes)
    auto_submit = (
        scene in scenes and mode == "gate" and gate == "auto"
        and previous_count < max_consecutive_turns(profile)
    )
    return mode, gate, auto_submit


def _rollback_auto_submit(state: dict[str, Any], previous_count: int, previous_text: str) -> None:
    state["consecutive_auto_turns"] = previous_count
    state["auto_submitted_text"] = previous_text
    state["last_settled_turn_id"] = ""
    _clear_delivery_confirmation(state)


def _record_unconfirmed_delivery(
    conversation_id: str, state: dict[str, Any], request_id: str, reason: str,
) -> bool:
    _clear_delivery_request(state)
    state.update(delivery_status="unknown", unconfirmed_request_id=request_id)
    if not save_state(conversation_id, state):
        log_event("auto_submit_state_failed", cid=conversation_id, request_id=request_id, reason=reason)
        return False
    log_event(
        "auto_submit_unconfirmed", cid=conversation_id, scene=str(state.get("scene") or ""),
        request_id=request_id, reason=reason,
    )
    return True


def _delivery_confirmation_env(
    *, host: str = "agy", target_kind: str = "terminal",
) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("THE_PILOT_REEXEC", None)
    env.pop("ORCA_AUTOPILOT_REEXEC", None)
    if host == "codex" or target_kind == "chat":
        env["THE_PILOT_OSC_TARGET"] = "none"
        return env
    if "THE_PILOT_OSC_TARGET" in env:
        return env
    env["THE_PILOT_OSC_TARGET"] = "none"
    resolved = _resolve_osc_target()
    if resolved is not None:
        pane, _ = resolved
        try:
            status = os.stat(pane)
        except OSError:
            return env
        if _is_owned_character_device(status):
            env.update(
                THE_PILOT_OSC_TARGET=str(pane),
                THE_PILOT_OSC_TARGET_IS_PANE="1",
                THE_PILOT_OSC_DEV=str(status.st_dev),
                THE_PILOT_OSC_INO=str(status.st_ino),
            )
    return env


def _current_stop_pid() -> int:
    reexecuted = _env_value("THE_PILOT_REEXEC", "ORCA_AUTOPILOT_REEXEC") == "1"
    return os.getppid() if reexecuted else os.getpid()


def _spawn_detached(
    subcommand: str, argv: list[str], *, host: str, target_kind: str = "terminal",
) -> None:
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), subcommand, "--host", host, *argv],
        env=_delivery_confirmation_env(host=host, target_kind=target_kind),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


def _persist_delivery_state(
    conversation_id: str, state: dict[str, Any], *, loop_next: bool, action: str,
) -> bool:
    if loop_next:
        _commit_loop_state(conversation_id, state, action)
        return True
    return save_state(conversation_id, state)


def _receipt_outcome(outcome: str, receipt: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    prompt = receipt.get("prompt") if isinstance(receipt.get("prompt"), dict) else {}
    observation = prompt.get("observation")
    if outcome == "accepted" and observation in ("permission", "incarnation_replaced"):
        return "rejected", prompt, str(observation)
    return outcome, prompt, ""


def _settle_accepted_auto_submit(
    conversation_id: str, state: dict[str, Any], prompt: dict[str, Any],
    *, transcript_path: str, handle: str, host: str = "agy", target_kind: str = "terminal",
) -> tuple[str, dict[str, str] | None, bool]:
    scene = str(state.get("scene") or "")
    request_id = str(prompt.get("requestId") or "").strip()
    observation = prompt.get("observation")
    stages = prompt.get("stages")
    verified = bool(
        request_id and observation != "unsupported"
        and isinstance(stages, list) and "turn_started" in stages
    )
    confirm = observation == "supported" and bool(request_id) and not verified
    state["delivery_status"] = "accepted"
    if confirm:
        state.update(delivery_request_id=request_id, delivery_deadline_at=time.time() + CONFIRM_DEADLINE_SECONDS)
    if not save_state(conversation_id, state):
        log_event("auto_submit_state_failed", cid=conversation_id, scene=scene, request_id=request_id)
        return (OSC_7501_WAITING_QUESTION if (host == "agy" and target_kind == "terminal") else ""), None, False
    if not confirm:
        details = {"request_id": request_id} if verified else {}
        log_event("auto_submitted", cid=conversation_id, scene=scene, verified=verified, **details)
        return "", None, True

    incarnation = str(prompt.get("processIncarnation") or "")
    if host == "codex":
        log_event("auto_submit_accepted", cid=conversation_id, scene=scene, request_id=request_id)
        return "", {"request_id": request_id, "incarnation": incarnation}, True

    try:
        _spawn_detached(
            "confirm-delivery",
            [
                "--cid", conversation_id, "--user-turn", state["current_user_turn_id"],
                "--turn-id", state["last_settled_turn_id"], "--request-id", request_id,
                "--target-kind", target_kind,
                "--terminal", handle, "--incarnation", incarnation,
                "--transcript", transcript_path, "--parent-pid", str(_current_stop_pid()),
            ],
            host=host,
            target_kind=target_kind,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        persisted = _record_unconfirmed_delivery(conversation_id, state, request_id, "confirm_spawn_failed")
        return (OSC_7501_WAITING_QUESTION if target_kind == "terminal" else ""), None, persisted
    log_event("auto_submit_accepted", cid=conversation_id, scene=scene, request_id=request_id)
    return "", None, True


def _settle_chat_prefill_unsupported(
    conversation_id: str, state: dict[str, Any], *, gate: str, mode: str,
    turn_id: str, loop_next: bool, previous_count: int | None = None,
) -> bool:
    scene = str(state.get("scene") or "")
    if previous_count is not None:
        state["consecutive_auto_turns"] = previous_count
    state.update(gate_action=gate, last_settled_turn_id=turn_id, auto_submitted_text="", delivery_status="none")
    _clear_delivery_confirmation(state)
    if not _persist_delivery_state(conversation_id, state, loop_next=loop_next, action="chat_prefill_unsupported"):
        log_event("stop_state_save_failed", cid=conversation_id, scene=scene)
        return False
    log_event("chat_prefill_unsupported", cid=conversation_id, scene=scene, gate=gate, mode=mode)
    return True


def _settle_send_outcome(
    conversation_id: str, state: dict[str, Any], *, auto_submit: bool, outcome: str,
    receipt: dict[str, Any], handle: str, gate: str, mode: str, turn_id: str,
    previous_count: int, previous_text: str, transcript_path: str, host: str, loop_next: bool,
    target_kind: str = "terminal",
) -> tuple[str, dict[str, str] | None, bool]:
    scene = str(state.get("scene") or "")
    if outcome == "none" or not auto_submit:
        state.update(gate_action=gate, last_settled_turn_id=turn_id, auto_submitted_text="")
    if auto_submit:
        outcome, prompt, rejected_reason = _receipt_outcome(outcome, receipt)
        details: dict[str, Any] = {"reason": rejected_reason} if rejected_reason else {}
        if outcome == "accepted":
            return _settle_accepted_auto_submit(
                conversation_id, state, prompt, transcript_path=transcript_path,
                handle=handle, host=host, target_kind=target_kind,
            )
        if outcome == "rejected":
            _rollback_auto_submit(state, previous_count, previous_text)
            if rejected_reason == "permission":
                state["rejected_reason"] = "permission"
        state["delivery_status"] = outcome
        no_target_event = "auto_submit_no_chat" if target_kind == "chat" else "auto_submit_no_terminal"
        event = {"none": no_target_event, "rejected": "auto_submit_rejected", "unknown": "auto_submit_unknown"}[outcome]
    else:
        if handle and outcome != "accepted":
            log_event("prefill_not_accepted", cid=conversation_id, scene=scene)
        state["delivery_status"] = {"accepted": "prefilled", "unknown": "prefill_unknown", "rejected": "rejected", "none": "none"}[outcome]
        event, details = "prefilled_only", {"gate": gate, "mode": mode}
    emit_osc = host == "agy" and target_kind == "terminal"
    if not _persist_delivery_state(conversation_id, state, loop_next=loop_next, action="loop_next_settle"):
        log_event("auto_submit_state_failed" if auto_submit else "stop_state_save_failed", cid=conversation_id, scene=scene)
        return (_osc_frame_for_delivery_status(state) if emit_osc else ""), None, False
    log_event(event, cid=conversation_id, scene=scene, **details)
    return (_osc_frame_for_delivery_status(state) if emit_osc else ""), None, True


def _abort_pending_delivery(
    conversation_id: str, state: dict[str, Any], *, enter: bool, previous_count: int,
    reason: str, previous_text: str = "", clear_candidates: bool = False,
    rejected_if_enter: bool = False, loop_next: bool = False, gate: str = "", mode: str = "",
) -> bool:
    scene = str(state.get("scene") or "")
    if enter:
        _rollback_auto_submit(state, previous_count, previous_text)
    else:
        state.update(last_settled_turn_id="", auto_submitted_text="")
        _clear_delivery_confirmation(state)
    state["delivery_status"] = "rejected" if (enter and rejected_if_enter) else "none"
    if clear_candidates:
        clear_suggestion(state)
    try:
        persisted = _persist_delivery_state(conversation_id, state, loop_next=loop_next, action=f"deliver_abort_{reason}")
    except HookExecutionError:
        persisted = False
    if not persisted:
        log_event("auto_submit_state_failed" if enter else "stop_state_save_failed", cid=conversation_id, scene=scene, reason=reason)
        return False
    if reason in ("stop_mode_off", "stop_without_suggestion"):
        log_event(reason, cid=conversation_id, scene=scene)
    elif reason in ("stop_turn_aborted", "stop_transcript_incomplete", "stop_transcript_changed", "stop_turn_incomplete"):
        log_event(reason, cid=conversation_id, turn_id=str(state.get("candidate_turn_id") or ""))
    elif rejected_if_enter and enter:
        log_event("auto_submit_rejected", cid=conversation_id, scene=scene, reason=reason)
    elif rejected_if_enter:
        log_event("prefill_not_accepted", cid=conversation_id, scene=scene, reason=reason)
        log_event("prefilled_only", cid=conversation_id, scene=scene, gate=gate or str(state.get("gate_action") or "pause"), mode=mode)
    return True


def _transcript_abort_reason(
    transcript_path: str | None, *, host: str, user_turn: str, turn_id: str, require_completed: bool = False,
) -> str:
    if host == "codex":
        steps, complete, aborted, completed, next_started = _read_codex_rollout(transcript_path)
        if aborted:
            return "stop_turn_aborted"
    else:
        steps, complete = read_steps(transcript_path, host=host)
        completed, next_started = True, False
    if not complete:
        return "stop_transcript_incomplete"
    if next_started or turn_user_identity(steps, host=host) != user_turn or turn_identity(steps) != turn_id:
        return "stop_transcript_changed"
    if require_completed and not completed:
        return "stop_turn_incomplete"
    return ""


def _evaluate_stop(payload: dict[str, Any], *, host: str = "agy") -> tuple[dict[str, Any], str]:
    """Decide the Stop hook action and the OSC 7501 frame it implies.

    The frame is emitted only after the hook prints its decision: ``""`` keeps
    Orca treating the agent as working (the turn continues or a new turn was
    already submitted), `done` releases orchestration mail, and
    `blocked:kind=question` makes Orca hold mail while the agent waits behind a
    picker or an unconfirmed prefilled draft. That hold decides mail delivery
    only while this hook is the pane's sole OSC 7501 emitter. Agy's built-in
    emitter can supersede the hook's frame after Stop returns. Codex hooks
    never emit OSC frames.
    """
    allow_response: dict[str, Any] = {"decision": "allow"} if host == "agy" else {}
    is_chat = _is_structured_chat_env(str(payload.get("terminalHandle") or ""))

    def osc(frame: str) -> str:
        return frame if (host == "agy" and not is_chat) else ""

    if host == "codex":
        conversation_id = str(payload.get("session_id") or "")
        if not conversation_id:
            return allow_response, ""
        transcript_path = payload.get("transcript_path")
        continuation_active = bool(payload.get("stop_hook_active"))
        steps, complete, turn_aborted = _read_codex_steps(transcript_path)
        if turn_aborted:
            log_event("stop_turn_aborted", cid=conversation_id)
            return allow_response, ""
    else:
        termination = str(payload.get("terminationReason") or "")
        fully_idle = payload.get("fullyIdle")
        if fully_idle is None:
            fully_idle = payload.get("fully_idle")
        error = str(payload.get("error") or "").strip()
        conversation_id = str(payload.get("conversationId") or "")
        if termination != "NO_TOOL_CALL" or fully_idle is not True:
            # A tool call is running, background work is still active, or the stop
            # is synthetic: the turn has not reached rest, so no status is claimed.
            return allow_response, ""
        if error or not conversation_id:
            return allow_response, osc(OSC_7501_DONE)
        transcript_path = payload.get("transcriptPath")
        continuation_active = bool(payload.get("continuationActive"))
        steps, complete = read_steps(transcript_path, host="agy")

    user_turn = turn_user_identity(steps, host=host)
    worker_turn = is_dispatched_worker(steps)
    turn_steps = current_turn_steps(steps) if steps else []
    unsettled_reason, picker_open = (
        _inspect_turn_questions(turn_steps) if turn_steps else (None, False)
    )
    if picker_open and (not complete or worker_turn):
        # A synchronous question picker is still open without a terminal tool
        # response. Pressing Enter from an orchestration delivery would answer
        # it by accident.
        if _stop_turn_is_stale_in_session(conversation_id, user_turn):
            return allow_response, ""
        return allow_response, osc(OSC_7501_WAITING_QUESTION)
    if not complete:
        if _stop_turn_is_stale_in_session(conversation_id, user_turn):
            return allow_response, ""
        log_event("stop_transcript_incomplete", cid=conversation_id)
        return allow_response, osc(OSC_7501_DONE)
    if not steps or worker_turn:
        if _stop_turn_is_stale_in_session(conversation_id, user_turn):
            return allow_response, ""
        return allow_response, osc(OSC_7501_DONE)

    turn_id = turn_identity(steps)
    if not user_turn:
        log_event("stop_turn_identity_missing", cid=conversation_id)
        return allow_response, osc(OSC_7501_DONE)

    reexec_output = _sync_and_maybe_reexec("Stop", payload, host=host)
    if reexec_output is not None:
        result = reexec_output.get("result")
        osc_frame = reexec_output.get("osc_frame")
        if not isinstance(result, dict) or not isinstance(osc_frame, str):
            raise HookExecutionError(
                "engine_reexec_invalid_output", "Stop re-exec must return a hook result and OSC frame"
            )
        return result, osc(osc_frame)
    with state_lock(conversation_id):
        state = load_state(conversation_id)
        with _file_lock(PILOT_DIR / ".pilot.lock"):
            profile, scenes = _load_stop_settings(conversation_id, state)
        if state is None:
            log_event("stop_state_corrupt", cid=conversation_id)
            return allow_response, osc(OSC_7501_DONE)
        current_user_turn = str(state.get("current_user_turn_id") or "")
        if _reject_stale_stop_turn(conversation_id, current_user_turn, user_turn):
            # A newer PreInvocation already claimed this pane as working; an
            # obsolete Stop must never overwrite that active turn's status.
            return allow_response, ""
        if current_user_turn and current_user_turn != user_turn:
            _reconcile_stop_catch_up(
                conversation_id,
                state,
                steps=steps,
                previous_user_turn=current_user_turn,
                user_turn=user_turn,
                host=host,
            )
        else:
            state["current_user_turn_id"] = user_turn
        if unsettled_reason:
            if (
                host == "codex"
                and unsettled_reason == "async_question"
                and current_mode(profile) != "off"
                and not continuation_active
                and state.get("waited_async_question_turn_id") != user_turn
                and not _async_question_waited_in_turn(turn_steps)
            ):
                clear_suggestion(state)
                state["waited_async_question_turn_id"] = user_turn
                if not save_state(conversation_id, state):
                    log_event(
                        "stop_hold_async_state_failed",
                        cid=conversation_id,
                        turn_id=turn_id,
                    )
                    return allow_response, osc(OSC_7501_DONE)
                log_event(
                    "stop_hold_async_question",
                    cid=conversation_id,
                    turn_id=turn_id,
                )
                return (
                    {
                        "decision": "block",
                        "reason": (
                            "本回合已调用 request_user_input_async 但尚未等待用户通过底部选单作答；"
                            "立即结束回合会导致 Codex TUI 关闭交互选单。请不要重复提问或重复已输出的正文，"
                            "若当前环境提供 `clock.sleep`，立即直接调用 `clock.sleep`（如 `duration_ms: 300000`，"
                            "用户点选会立刻唤醒）保持回合与选单开启；若无该工具或等待超时仍未收到回复，"
                            '再输出 <!-- pilot: {"scene": "NONE"} --> 结束回合。'
                        ),
                    },
                    "",
                )
            clear_suggestion(state)
            save_state(conversation_id, state)
            log_event(
                "stop_waiting_ask_question",
                cid=conversation_id,
                reason=unsettled_reason,
                picker_open=picker_open,
            )
            return (
                allow_response,
                osc(OSC_7501_WAITING_QUESTION if picker_open else OSC_7501_DONE),
            )
        status = str(state.get("delivery_status") or "")
        request_id = str(state.get("delivery_request_id") or "")
        if (
            state.get("last_settled_turn_id") == turn_id
            and status == "accepted"
            and request_id
            and time.time() >= float(state.get("delivery_deadline_at") or 0.0)
        ):
            _record_unconfirmed_delivery(conversation_id, state, request_id, "confirm_abandoned")
            return allow_response, osc(OSC_7501_WAITING_QUESTION)
        if (
            state.get("last_settled_turn_id") == turn_id
            or status in {"pending", "unknown"}
            or status == "rejected" and state.get("candidate_turn_id") == turn_id
        ):
            log_event(
                "stop_delivery_frozen",
                cid=conversation_id,
                turn_id=turn_id,
                status=status,
            )
            return (
                allow_response,
                osc(_osc_frame_for_delivery_status(state)),
            )
        _clear_delivery_confirmation(state)

        planners = [step for step in turn_steps if step.get("type") == "PLANNER_RESPONSE"]
        if not planners:
            clear_suggestion(state)
            save_state(conversation_id, state)
            return allow_response, osc(OSC_7501_DONE)

        parsed = parse_suggestion(str(planners[-1].get("content") or ""))
        if parsed["invalid"]:
            last_planner = planners[-1]
            if (
                parsed["invalid"] == "missing_tag"
                and current_mode(profile) != "off"
                and not continuation_active
                and state.get("continued_unasked_turn_id") != user_turn
                and turn_steps[-1] is last_planner
                and _has_unasked_question_lead_in(last_planner)
            ):
                clear_suggestion(state)
                state["continued_unasked_turn_id"] = user_turn
                if not save_state(conversation_id, state):
                    log_event(
                        "stop_continue_state_failed",
                        cid=conversation_id,
                        turn_id=turn_id,
                    )
                    return allow_response, osc(OSC_7501_DONE)
                log_event(
                    "stop_continue_unasked_question",
                    cid=conversation_id,
                    turn_id=turn_id,
                )
                tool_label = host_question_tool(host).replace("`", "")
                reason = (
                    f"上一条回复在冒号引导语处提前结束，既未发出 {tool_label} 工具调用，"
                    f"也未输出回合结束标签。若需向用户确认问题，请立即直接调用 {tool_label} "
                    "工具（不要重复已输出的正文，同一步不写 pilot 标签）；若无需提问，"
                    "请补齐收束结论与末尾 <!-- pilot: ... --> 标签。"
                )
                return (
                    {
                        "decision": "block" if host == "codex" else "continue",
                        "reason": reason,
                    },
                    "",
                )
            clear_suggestion(state)
            save_state(conversation_id, state)
            log_event(
                "stop_invalid_tag",
                cid=conversation_id,
                reason=str(parsed["invalid"]),
            )
            return allow_response, osc(OSC_7501_DONE)

        scene = str(parsed["scene"])
        primary = str(parsed["prompt"])
        loop_signal = str(parsed.get("loop") or "")
        if loop_signal == "done":
            had_loop = state.pop("loop", None) is not None
            clear_suggestion(state)
            if had_loop:
                _commit_loop_state(conversation_id, state, "loop_done")
            elif not save_state(conversation_id, state):
                log_event("stop_state_save_failed", cid=conversation_id, action="loop_done")
            log_event("loop_completed", cid=conversation_id, had_loop=had_loop)
            return allow_response, osc(OSC_7501_DONE)
        if not primary or scene == "NONE":
            clear_suggestion(state)
            save_state(conversation_id, state)
            log_event("stop_without_suggestion", cid=conversation_id, scene=scene or "")
            return allow_response, osc(OSC_7501_DONE)

        workspaces = payload.get("workspacePaths") or []
        workspace_path = (
            (str(workspaces[0]) if isinstance(workspaces, list) and workspaces else "")
            or str(payload.get("cwd") or "")
        )
        explicit_handle = str(payload.get("terminalHandle") or "")
        previous_count = int(state.get("consecutive_auto_turns") or 0)
        gate_action = str(parsed["gate"])
        mode, gate, auto_submit = _admit_auto_submit_policy(
            profile, scenes, scene=scene, gate_action=gate_action, previous_count=previous_count,
        )
        if scene not in scenes or mode == "off":
            clear_suggestion(state)
            save_state(conversation_id, state)
            event = "stop_without_suggestion" if scene not in scenes else "stop_mode_off"
            log_event(event, cid=conversation_id, scene=scene)
            return allow_response, osc(OSC_7501_DONE)

        if loop_signal == "next":
            active_loop = _active_loop(state)
            if active_loop is None:
                had_corrupt_loop = state.pop("loop", None) is not None
                clear_suggestion(state)
                if had_corrupt_loop:
                    _commit_loop_state(conversation_id, state, "loop_inactive")
                else:
                    save_state(conversation_id, state)
                log_event("loop_inactive", cid=conversation_id, scene=scene)
                return allow_response, osc(OSC_7501_DONE)
            if active_loop["wave"] >= active_loop["max_waves"]:
                wave = active_loop["wave"]
                max_waves = active_loop["max_waves"]
                state.pop("loop", None)
                clear_suggestion(state)
                _commit_loop_state(conversation_id, state, "loop_budget_exhausted")
                log_event(
                    "loop_budget_exhausted",
                    cid=conversation_id,
                    scene=scene,
                    wave=wave,
                    max_waves=max_waves,
                )
                return allow_response, osc(OSC_7501_DONE)

        loop_flag = {"loop_next": True} if loop_signal == "next" else {}
        candidates = [
            {"index": 1, "scene": scene, "prompt": primary, **loop_flag},
            *(
                {
                    "index": int(item["index"]),
                    "scene": scene,
                    "prompt": item["prompt"],
                    **loop_flag,
                }
                for item in parsed["alternatives"]
            ),
        ]
        state.update(
            {
                "scene": scene,
                "primary_text": primary,
                "candidates": candidates,
                "candidate_turn_id": turn_id,
            }
        )
        if is_chat and not auto_submit:
            _settle_chat_prefill_unsupported(
                conversation_id, state, gate=gate, mode=mode, turn_id=turn_id, loop_next=(loop_signal == "next"),
            )
            return allow_response, ""

        agent_identity = _agent_identity_for_host(host)
        expected_incarnation = str(payload.get("terminalIncarnation") or "")
        target_kind, target_id, incarnation = _resolve_delivery_binding(
            workspace_path, explicit_handle, agent_identity=agent_identity, expected_incarnation=expected_incarnation,
        )

        process = None
        launch_error = None
        previous_text = str(state.get("auto_submitted_text") or "")
        if target_id:
            # Lookup and receipt waiting stay outside the profile lock. Both
            # kinds of send launch against the installed policy under the lock.
            with _file_lock(PILOT_DIR / ".pilot.lock"):
                profile, scenes = _load_stop_settings(conversation_id, state)
                mode, gate, still_admitted = _admit_auto_submit_policy(
                    profile, scenes, scene=scene, gate_action=gate_action, previous_count=previous_count,
                )
                auto_submit = auto_submit and still_admitted
                if scene in scenes and mode != "off":
                    # The host writes the transcript independently of both locks.
                    abort_reason = _transcript_abort_reason(
                        transcript_path, host=host, user_turn=user_turn, turn_id=turn_id,
                    )
                    if abort_reason:
                        log_event(
                            abort_reason, cid=conversation_id,
                            **({"turn_id": turn_id} if abort_reason == "stop_transcript_changed" else {}),
                        )
                        return allow_response, ""
                    if target_kind == "chat" and not auto_submit:
                        _settle_chat_prefill_unsupported(
                            conversation_id, state, gate=gate, mode=mode, turn_id=turn_id, loop_next=(loop_signal == "next"),
                        )
                        return allow_response, ""
                    if auto_submit or host == "codex":
                        state.update(
                            gate_action=gate,
                            last_settled_turn_id=turn_id,
                            delivery_status="pending",
                            auto_submitted_text=primary if auto_submit else "",
                        )
                        if auto_submit:
                            state["consecutive_auto_turns"] = previous_count + 1
                        action = "loop_next_auto_submit" if auto_submit else "loop_next_prefill"
                        if not _persist_delivery_state(
                            conversation_id, state, loop_next=(loop_signal == "next"), action=action,
                        ):
                            log_event("auto_submit_state_failed" if auto_submit else "stop_state_save_failed", cid=conversation_id, scene=scene)
                            return allow_response, osc(OSC_7501_DONE)
                    elif loop_signal == "next":
                        _commit_loop_state(conversation_id, state, "loop_next_prefill")
                    if host == "codex":
                        deliver_argv = [
                            "--cid", conversation_id, "--user-turn", user_turn, "--turn-id", turn_id,
                            "--target-kind", target_kind,
                            "--terminal", target_id, "--incarnation", incarnation,
                            "--transcript", str(transcript_path or ""), "--parent-pid", str(_current_stop_pid()),
                            "--gate", gate_action, "--cwd", workspace_path,
                            *(["--enter"] if auto_submit else []),
                            *(["--loop-next"] if loop_signal == "next" else []),
                        ]
                        try:
                            _spawn_detached("deliver", deliver_argv, host="codex", target_kind=target_kind)
                        except (OSError, ValueError, subprocess.SubprocessError) as exc:
                            log_event("send_start_failed", handle=target_id, enter=auto_submit, error=str(exc), **({"target_kind": target_kind} if target_kind != "terminal" else {}))
                            persisted = _abort_pending_delivery(
                                conversation_id, state, enter=auto_submit, previous_count=previous_count,
                                previous_text=previous_text, reason="send_start_failed",
                                rejected_if_enter=True, loop_next=(loop_signal == "next"), gate=gate, mode=mode,
                            )
                            if not persisted:
                                raise HookExecutionError("state_save_failed", "failed to persist delivery rollback")
                        return allow_response, ""
                    try:
                        process = _start_delivery_send(target_kind, target_id, primary, enter=auto_submit)
                    except (OSError, ValueError, subprocess.SubprocessError) as exc:
                        launch_error = str(exc)

        if scene not in scenes or mode == "off":
            clear_suggestion(state)
            save_state(conversation_id, state)
            event = "stop_without_suggestion" if scene not in scenes else "stop_mode_off"
            log_event(event, cid=conversation_id, scene=scene)
            return allow_response, osc(OSC_7501_DONE)

        outcome = "none"
        receipt = {}
        if process is not None:
            outcome, receipt = _wait_for_delivery_receipt(
                process, target_id, enter=auto_submit, target_kind=target_kind,
            )
        elif launch_error is not None:
            outcome = "rejected" if auto_submit else "unknown"
            log_event("send_start_failed", handle=target_id, enter=auto_submit, error=launch_error, **({"target_kind": target_kind} if target_kind != "terminal" else {}))

        frame, _, _ = _settle_send_outcome(
            conversation_id, state, auto_submit=auto_submit, outcome=outcome, receipt=receipt,
            handle=target_id, gate=gate, mode=mode, turn_id=turn_id, previous_count=previous_count,
            previous_text=previous_text, transcript_path=str(transcript_path or ""),
            host=host, loop_next=(loop_signal == "next"), target_kind=target_kind,
        )
        return allow_response, osc(frame)


def handle_stop(payload: dict[str, Any], *, host: str = "agy") -> dict[str, Any]:
    """Return only the Stop hook decision for direct callers."""
    return _evaluate_stop(payload, host=host)[0]


def _timeout_seconds(variable: str, default: float, *, minimum: float = 0.0) -> float:
    try:
        milliseconds = int(os.environ.get(variable, ""))
    except ValueError:
        return default
    return min(max(milliseconds, int(minimum * 1000)), int(default * 1000)) / 1000


def _wait_for_stop_exit(parent_pid: int) -> bool:
    timeout = _timeout_seconds("THE_PILOT_STOP_EXIT_TIMEOUT_MS", STOP_EXIT_TIMEOUT_SECONDS)
    deadline = time.monotonic() + timeout
    while parent_pid > 1:
        try:
            os.kill(parent_pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.01, remaining))
    return False


def _owns_delivery(
    state: dict[str, Any], args: argparse.Namespace, status: str, request_id: str | None = None,
) -> bool:
    return (
        state.get("current_user_turn_id") == args.user_turn
        and state.get("last_settled_turn_id") == args.turn_id
        and state.get("delivery_status") == status
        and (request_id is None or state.get("delivery_request_id") == request_id)
    )


def _new_transcript_input(
    steps: list[dict[str, Any]], expected_user_turn: str, *, host: str = "agy",
) -> dict[str, Any] | None:
    user_turn = turn_user_identity(steps, host=host)
    if not user_turn or user_turn == expected_user_turn:
        return None
    entries = _user_turn_entries(steps, host=host)
    if not entries:
        return None
    latest_user = entries[-1][1]
    if (
        "content" in _truncated_fields(latest_user)
        and user_turn.partition(":")[0] == expected_user_turn.partition(":")[0]
    ):
        # The hook may have hydrated this input. The compact text at the same
        # position cannot prove that a new turn started.
        return None
    return latest_user


def _poll_turn_start(args: argparse.Namespace, request_id: str) -> None:
    # Polling is advisory. Repeat all decision reads after taking the session lock.
    host = getattr(args, "host", "agy")
    timeout = _timeout_seconds("THE_PILOT_CONFIRM_TIMEOUT_MS", CONFIRM_TIMEOUT_SECONDS)
    deadline = time.monotonic() + timeout
    while True:
        state = load_state(args.cid)
        if state is None or not _owns_delivery(state, args, "accepted", request_id):
            return
        steps, _ = read_steps(args.transcript, hydrate=False, host=host)
        if _new_transcript_input(steps, args.user_turn, host=host) is not None:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.05, remaining))


def _confirm_accepted_delivery(
    args: argparse.Namespace, *, request_id: str, incarnation: str = "", stop_exited: bool = True,
) -> int:
    host = getattr(args, "host", "agy")
    if stop_exited:
        _poll_turn_start(args, request_id)
    cid = args.cid
    with state_lock(cid):
        state = load_state(cid)
        if state is not None and state.get("last_confirmed_request_id") == request_id:
            state["last_confirmed_request_id"] = ""
            if save_state(cid, state):
                log_event(
                    "auto_submitted", cid=cid, scene=str(state.get("scene") or ""),
                    request_id=request_id, verified=True,
                )
            return 0
        if state is None or not _owns_delivery(state, args, "accepted", request_id):
            log_event("auto_submit_superseded", cid=cid, request_id=request_id)
            return 0

        steps, complete = read_steps(args.transcript, hydrate=False, host=host)
        latest_user = _new_transcript_input(steps, args.user_turn, host=host)
        if latest_user is not None:
            _clear_delivery_request(state)
            if save_state(cid, state):
                if extract_user_text(latest_user.get("content")) == state.get("auto_submitted_text"):
                    log_event(
                        "auto_submitted", cid=cid, scene=str(state.get("scene") or ""),
                        request_id=request_id, verified=True,
                    )
                else:
                    log_event("auto_submit_superseded", cid=cid, request_id=request_id)
            return 0

        if not stop_exited:
            reason = "stop_still_running"
        elif not complete:
            reason = "transcript_incomplete"
        elif turn_identity(steps) != args.turn_id:
            reason = "transcript_changed"
        else:
            reason = "turn_start_timeout"
        target_kind = getattr(args, "target_kind", "terminal")
        agent_identity = _agent_identity_for_host(host)
        if (
            _record_unconfirmed_delivery(cid, state, request_id, reason)
            and host == "agy"
            and target_kind == "terminal"
            and _terminal_incarnation_matches(
                args.terminal, incarnation or args.incarnation, agent_identity=agent_identity,
            )
        ):
            emit_osc_7501(OSC_7501_WAITING_QUESTION)
    return 0


def command_confirm_delivery(args: argparse.Namespace) -> int:
    return _confirm_accepted_delivery(
        args, request_id=args.request_id, stop_exited=_wait_for_stop_exit(args.parent_pid),
    )


def _wait_for_codex_turn_settle(args: argparse.Namespace) -> None:
    timeout = _timeout_seconds("THE_PILOT_POST_STOP_SETTLE_MS", CODEX_POST_STOP_SETTLE_SECONDS)
    deadline = time.monotonic() + timeout
    while True:
        state = load_state(args.cid)
        if state is None or not _owns_delivery(state, args, "pending"):
            return
        steps, complete, aborted, completed, next_started = _read_codex_rollout(args.transcript)
        if (
            completed or aborted or next_started
            or (complete and (turn_user_identity(steps, host="codex") != args.user_turn or turn_identity(steps) != args.turn_id))
        ):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.025, remaining))


def _run_codex_deliver(args: argparse.Namespace) -> int:
    cid = args.cid
    target_kind = getattr(args, "target_kind", "terminal")

    def abort_pending(state: dict[str, Any], *, enter: bool, previous_count: int, reason: str, **kw: Any) -> int:
        return 0 if _abort_pending_delivery(
            cid, state, enter=enter, previous_count=previous_count, reason=reason, loop_next=args.loop_next, **kw,
        ) else 2

    def abort_outside(reason: str) -> int:
        with state_lock(cid):
            state = load_state(cid)
            if state is None or not _owns_delivery(state, args, "pending"):
                return 0
            prev = max(int(state.get("consecutive_auto_turns") or 0) - 1, 0) if args.enter else int(state.get("consecutive_auto_turns") or 0)
            return abort_pending(state, enter=args.enter, previous_count=prev, reason=reason, rejected_if_enter=True)

    if not _wait_for_stop_exit(args.parent_pid):
        return abort_outside("stop_still_running")
    _wait_for_codex_turn_settle(args)
    if target_kind == "terminal" and args.incarnation and not _terminal_incarnation_matches(
        args.terminal, args.incarnation, agent_identity=_agent_identity_for_host(args.host),
    ):
        return abort_outside("incarnation_replaced")

    process: subprocess.Popen[str] | None = None
    enter, gate, mode, previous_count, primary = args.enter, args.gate, "", 0, ""
    with state_lock(cid), _file_lock(PILOT_DIR / ".pilot.lock"):
        state = load_state(cid)
        if state is None or not _owns_delivery(state, args, "pending"):
            return 0
        previous_count = max(int(state.get("consecutive_auto_turns") or 0) - 1, 0) if args.enter else int(state.get("consecutive_auto_turns") or 0)
        scene, primary = str(state.get("scene") or ""), str(state.get("primary_text") or "")
        abort_reason, clear_candidates, still_admitted = "", False, False
        try:
            profile, scenes = _load_stop_settings(cid, None)
        except HookExecutionError as exc:
            abort_reason, clear_candidates = exc.code, True
        else:
            mode, gate, still_admitted = _admit_auto_submit_policy(
                profile, scenes, scene=scene, gate_action=args.gate, previous_count=previous_count,
            )
            if not primary or scene not in scenes or mode == "off":
                abort_reason = "stop_mode_off" if (primary and scene in scenes and mode == "off") else "stop_without_suggestion"
                clear_candidates = True
            else:
                abort_reason = _transcript_abort_reason(
                    args.transcript, host=args.host, user_turn=args.user_turn, turn_id=args.turn_id, require_completed=True,
                )
        if abort_reason:
            return abort_pending(
                state, enter=args.enter, previous_count=previous_count,
                reason=abort_reason, clear_candidates=clear_candidates,
            )
        enter = args.enter and still_admitted
        if target_kind == "chat" and not enter:
            return 0 if _settle_chat_prefill_unsupported(
                cid, state, gate=gate, mode=mode, turn_id=args.turn_id,
                loop_next=args.loop_next, previous_count=previous_count,
            ) else 2
        if args.enter and not enter:
            state.update(consecutive_auto_turns=previous_count, auto_submitted_text="", gate_action=gate)
            try:
                downgraded = _persist_delivery_state(cid, state, loop_next=args.loop_next, action="deliver_downgrade_prefill")
            except HookExecutionError:
                downgraded = False
            if not downgraded:
                log_event("auto_submit_state_failed", cid=cid, scene=scene, reason="downgrade_prefill")
                abort_pending(state, enter=args.enter, previous_count=previous_count, reason="state_save_failed")
                return 2
        try:
            process = _start_delivery_send(target_kind, args.terminal, primary, enter=enter)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log_event("send_start_failed", handle=args.terminal, enter=enter, error=str(exc), **({"target_kind": target_kind} if target_kind != "terminal" else {}))
            return abort_pending(
                state, enter=enter, previous_count=previous_count, reason="send_start_failed",
                rejected_if_enter=True, gate=gate, mode=mode,
            )

    send_timeout = _timeout_seconds("THE_PILOT_SEND_TIMEOUT_MS", POST_STOP_SEND_TIMEOUT_SECONDS, minimum=0.05)
    outcome, receipt = _wait_for_delivery_receipt(
        process, args.terminal, enter=enter, target_kind=target_kind, timeout=send_timeout,
    )

    pending_confirm: dict[str, str] | None = None
    settle_completed_turn = ""
    expected_settled_turn = args.turn_id
    with state_lock(cid):
        state = load_state(cid)
        if state is None:
            return 0
        if state.get("current_user_turn_id") != args.user_turn:
            effective, prompt, rejected_reason = _receipt_outcome(outcome, receipt)
            req_id = str(prompt.get("requestId") or "").strip()
            details = {"request_id": req_id} if req_id else {}
            new_user_turn = str(state.get("current_user_turn_id") or "")
            expected_digest = hashlib.sha256(primary.encode("utf-8")).hexdigest()[:16]
            matched_new_turn = new_user_turn.partition(":")[2] == expected_digest
            same_pending = state.get("last_settled_turn_id") == args.turn_id and state.get("delivery_status") == "pending"
            if enter and same_pending and effective in {"accepted", "unknown"} and matched_new_turn:
                state["delivery_status"] = "none"
                if not _persist_delivery_state(cid, state, loop_next=args.loop_next, action="deliver_inflight_confirmed"):
                    log_event("auto_submit_state_failed", cid=cid, scene=str(state.get("scene") or ""))
                    return 2
                log_event("auto_submitted", cid=cid, scene=str(state.get("scene") or ""), verified=True, **details)
                settle_completed_turn = new_user_turn
            elif enter and same_pending and effective == "rejected":
                state.update(
                    delivery_status="none",
                    last_settled_turn_id="",
                    consecutive_auto_turns=0 if matched_new_turn else previous_count,
                )
                _clear_delivery_confirmation(state)
                if not _persist_delivery_state(cid, state, loop_next=args.loop_next, action="deliver_inflight_rejected"):
                    log_event("auto_submit_state_failed", cid=cid, scene=str(state.get("scene") or ""))
                    return 2
                if rejected_reason:
                    details["reason"] = rejected_reason
                log_event("auto_submit_rejected", cid=cid, scene=str(state.get("scene") or ""), **details)
                if matched_new_turn and rejected_reason not in ("permission", "incarnation_replaced"):
                    settle_completed_turn = new_user_turn
                    expected_settled_turn = ""
            elif enter and not same_pending:
                log_event("auto_submit_superseded", cid=cid, **details)
        elif not _owns_delivery(state, args, "pending"):
            if enter:
                log_event("auto_submit_superseded", cid=cid)
        else:
            _, pending_confirm, persisted = _settle_send_outcome(
                cid, state, auto_submit=enter, outcome=outcome, receipt=receipt, handle=args.terminal,
                target_kind=target_kind,
                gate=gate, mode=mode, turn_id=args.turn_id, previous_count=previous_count,
                previous_text="", transcript_path=args.transcript, host=args.host, loop_next=args.loop_next,
            )
            if not persisted:
                return 2

    if settle_completed_turn:
        deadline = time.monotonic() + _timeout_seconds("THE_PILOT_POST_STOP_SETTLE_MS", CODEX_POST_STOP_SETTLE_SECONDS)
        while True:
            state = load_state(cid)
            if (
                state is None
                or state.get("delivery_status") != "none"
                or state.get("last_settled_turn_id") != expected_settled_turn
                or state.get("current_user_turn_id") != settle_completed_turn
            ):
                return 0
            steps, complete, aborted, completed, next_started = _read_codex_rollout(args.transcript)
            rollout_user = turn_user_identity(steps, host="codex") if complete else ""
            if (
                aborted
                or (complete and rollout_user not in ("", args.user_turn, settle_completed_turn))
                or (rollout_user == settle_completed_turn and next_started)
            ):
                return 0
            if complete and completed and rollout_user == settle_completed_turn:
                followup_payload: dict[str, Any] = {
                    "session_id": cid,
                    "transcript_path": args.transcript,
                    "cwd": args.cwd,
                    "stop_hook_active": True,
                }
                if target_kind == "terminal":
                    followup_payload["terminalHandle"] = args.terminal
                    followup_payload["terminalIncarnation"] = args.incarnation
                _evaluate_stop(followup_payload, host="codex")
                return 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 0
            time.sleep(min(0.025, remaining))
    if pending_confirm is not None:
        return _confirm_accepted_delivery(
            args, request_id=pending_confirm["request_id"],
            incarnation=pending_confirm["incarnation"], stop_exited=True,
        )
    return 0


def command_deliver(args: argparse.Namespace) -> int:
    try:
        return _run_codex_deliver(args)
    except HookExecutionError:
        return 2


def render_scenes_block(scenes: dict[str, dict[str, Any]]) -> str:
    entries: list[tuple[int, str, str]] = []
    for name, entry in scenes.items():
        meta = entry["meta"]
        order = int(meta.get("order") or 0)
        gate = scene_gate_default(name, scenes)
        heading = (
            f"### 场景 `{name}` — {meta.get('title') or name}\n"
            f"- 触发：{meta.get('description') or ''}\n"
            f"- 门禁：{gate}\n\n"
            f"{str(entry['body']).strip()}"
        )
        entries.append((order, name, heading))
    if not entries:
        return "（未启用场景：本机只使用 Orca 编排规则，不做回合结束预填。）"
    entries.sort(key=lambda item: (item[0], item[1]))
    return "\n\n".join(item[2] for item in entries)


def _scenes_marker_bounds(text: str) -> tuple[str, str, int, int] | None:
    """Return one managed scenes marker pair, canonical or legacy."""
    pairs: list[tuple[str, str, int, int]] = []
    for begin_marker, end_marker in (
        (SCENES_BEGIN, SCENES_END),
        (LEGACY_SCENES_BEGIN, LEGACY_SCENES_END),
    ):
        starts = _find_all_positions(text, begin_marker)
        ends = _find_all_positions(text, end_marker)
        if not starts and not ends:
            continue
        if len(starts) != 1 or len(ends) != 1 or starts[0] > ends[0]:
            return None
        pairs.append((begin_marker, end_marker, starts[0], ends[0]))
    if len(pairs) != 1:
        return None
    return pairs[0]


def command_sync() -> int:
    # Serialize with apply/uninstall and re-read every input under the lock so a
    # sync that started before an uninstall cannot write the managed block back.
    with _file_lock(PILOT_DIR / ".pilot.lock"):
        profile, profile_status, profile_err = load_profile()
        scenes, scene_errors = scan_scenes()
        if profile_status == "missing":
            print(
                "未安装（缺少 profile.json）；请先运行 pilot apply。",
                file=sys.stderr,
            )
            return 2
        if profile_status == "corrupt" or not profile:
            print(
                f"profile.json 损坏：{profile_err or 'empty profile object'}",
                file=sys.stderr,
            )
            return 2
        if scene_errors:
            print("场景文件不可读：" + "; ".join(scene_errors), file=sys.stderr)
            return 2
        try:
            text = GEMINI_MD_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"无法读取 GEMINI.md：{exc}", file=sys.stderr)
            return 2
        bounds = _scenes_marker_bounds(text)
        if bounds is None:
            print("GEMINI.md 的场景托管标记缺失、重复或顺序错误。", file=sys.stderr)
            return 2
        begin_marker, end_marker, start, end = bounds
        rendered_scenes = render_scenes_block(scenes)
        inner = f"{begin_marker}\n\n{rendered_scenes}\n\n{end_marker}"
        merged = text[:start] + inner + text[end + len(end_marker):]

        codex_update: tuple[Path, str] | None = None
        if GEMINI_DIR.resolve() == (Path.home() / ".gemini").resolve():
            codex_agents_path = Path.home() / ".codex" / "AGENTS.md"
            if codex_agents_path.is_file():
                try:
                    codex_text = codex_agents_path.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as exc:
                    print(f"无法读取 .codex/AGENTS.md：{exc}", file=sys.stderr)
                    return 2
                if any(
                    marker in codex_text
                    for marker in (SCENES_BEGIN, SCENES_END, LEGACY_SCENES_BEGIN, LEGACY_SCENES_END)
                ):
                    codex_bounds = _scenes_marker_bounds(codex_text)
                    if codex_bounds is None:
                        print(".codex/AGENTS.md 的场景托管标记缺失、重复或顺序错误。", file=sys.stderr)
                        return 2
                    c_begin, c_end_marker, c_start, c_end = codex_bounds
                    codex_scenes = adapt_guidance_for_host(rendered_scenes, "codex")
                    c_inner = f"{c_begin}\n\n{codex_scenes}\n\n{c_end_marker}"
                    codex_merged = codex_text[:c_start] + c_inner + codex_text[c_end + len(c_end_marker):]
                    if codex_merged != codex_text:
                        codex_update = (codex_agents_path, codex_merged)

        if not save_text(GEMINI_MD_PATH, merged):
            print("无法写入 GEMINI.md。", file=sys.stderr)
            return 2
        if codex_update is not None and not save_user_text(codex_update[0], codex_update[1]):
            print("无法写入 .codex/AGENTS.md。", file=sys.stderr)
            return 2
    log_event("scenes_synced")
    print("已按 scenes/*.md 刷新 GEMINI.md 场景段。")
    request_background_update()
    return 0


def _inspect_codex_hooks_status() -> tuple[dict[str, Any] | None, str]:
    """Inspect ``~/.codex/hooks.json`` on the default install when ``~/.codex`` exists."""
    home = Path.home().resolve()
    if GEMINI_DIR.resolve() != (home / ".gemini").resolve():
        return None, ""
    codex_dir = home / ".codex"
    if not codex_dir.is_dir():
        return None, ""
    codex_hooks_path = codex_dir / "hooks.json"
    if not codex_hooks_path.exists() and not codex_hooks_path.is_symlink():
        return {"path": str(codex_hooks_path), "installed": False}, ""
    raw, status, detail = load_json(codex_hooks_path)
    if status != "ok" or raw is None:
        return {"path": str(codex_hooks_path), "installed": False}, detail
    try:
        installed, _ = has_codex_pilot_hooks(raw, str(Path(__file__).resolve()))
    except ValueError as exc:
        return {"path": str(codex_hooks_path), "installed": False}, f"{codex_hooks_path}: {exc}"
    return {"path": str(codex_hooks_path), "installed": installed}, ""


def command_status(as_json: bool) -> int:
    profile, profile_status, profile_err = load_profile()
    scenes, scene_errors = scan_scenes()
    config, config_status, config_err = load_config()
    hooks, hooks_status, hooks_err = load_json(GEMINI_DIR / "config" / "hooks.json")
    codex_hooks, codex_hooks_err = _inspect_codex_hooks_status()
    errors = []
    for status, error in (
        (profile_status, profile_err),
        (config_status, config_err),
        (hooks_status, hooks_err),
    ):
        if status != "ok":
            errors.append(error)
    if codex_hooks_err:
        errors.append(codex_hooks_err)
    errors.extend(scene_errors)
    profile_data = profile or {}
    config_data = config or {}
    report = {
        "ok": not errors,
        "errors": errors,
        "installed": (
            profile_status == "ok"
            and config_status == "ok"
            and hooks_status == "ok"
            and "the-pilot" in (hooks or {})
        ),
        "profile_status": profile_status,
        "config_status": config_status,
        "hooks_status": hooks_status,
        "gemini_dir": str(GEMINI_DIR),
        "mode": current_mode(profile_data) if profile is not None else None,
        "worker_agents": current_worker_agents(profile_data) if profile is not None else [],
        "max_consecutive_auto_turns": (
            max_consecutive_turns(profile_data) if profile is not None else None
        ),
        "scenes": sorted(scenes),
        "entry_shortcuts": sorted((config_data.get("entry_shortcuts") or {})),
        "comma_commands": sorted(
            {
                alias
                for command in (config_data.get("comma_commands") or {}).values()
                if isinstance(command, dict)
                for alias in (command.get("aliases") or [])
            }
        ),
        "hooks_group": "the-pilot" in (hooks or {}),
        "engine": str(Path(__file__).resolve()),
        "profile": str(PROFILE_PATH),
    }
    if codex_hooks is not None:
        report["codex_hooks"] = codex_hooks
    if models := current_worker_models(profile_data):
        report["worker_models"] = models
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        print(f"mode: {report['mode']}  max_turns: {report['max_consecutive_auto_turns']}")
        print("scenes: " + (", ".join(report["scenes"]) or "（无）"))
        print("entry: " + (", ".join(report["entry_shortcuts"]) or "（无）"))
        print("hooks_group: " + ("yes" if report["hooks_group"] else "no"))
        if codex_hooks is not None:
            print("codex_hooks: " + ("yes" if codex_hooks["installed"] else "no"))
    return 2 if errors else 0


def _command_identity(
    config: dict[str, Any], target: str
) -> tuple[str, str] | None:
    entry_shortcuts = config.get("entry_shortcuts")
    entry_shortcuts = entry_shortcuts if isinstance(entry_shortcuts, dict) else {}
    commands = config.get("comma_commands")
    commands = commands if isinstance(commands, dict) else {}
    bare = target.strip()
    if bare in entry_shortcuts and isinstance(entry_shortcuts[bare], dict):
        entry = entry_shortcuts[bare]
        return str(entry.get("canonical_key") or bare), str(entry.get("command_id") or "")
    alias = (bare if bare.startswith(",") else f",{bare}").lower()
    for key, command in commands.items():
        if not isinstance(command, dict):
            continue
        aliases = [str(item).lower() for item in command.get("aliases") or []]
        if alias not in aliases:
            continue
        canonical = str(
            command.get("canonical_key")
            or (aliases[0].lstrip(",") if aliases else alias.lstrip(","))
        )
        return canonical, str(command.get("command_id") or key)
    return None


def _update_config_template(
    config: dict[str, Any], canonical: str, command_id: str, template: str,
) -> bool:
    entry_shortcuts = config.get("entry_shortcuts")
    entry_shortcuts = entry_shortcuts if isinstance(entry_shortcuts, dict) else {}
    commands = config.get("comma_commands")
    commands = commands if isinstance(commands, dict) else {}
    updated = False
    for key, entry in entry_shortcuts.items():
        if not isinstance(entry, dict):
            continue
        if key == canonical or (command_id and entry.get("command_id") == command_id):
            entry["template"] = template
            updated = True
    for key, command in commands.items():
        if not isinstance(command, dict):
            continue
        aliases = [str(item).lower() for item in command.get("aliases") or []]
        if (
            key == command_id
            or command.get("command_id") == command_id
            or f",{canonical}".lower() in aliases
        ):
            command["template"] = template
            updated = True
    return updated


def command_set(target: str, template: str) -> int:
    template = template.strip()
    if not template:
        print("模板不能为空。", file=sys.stderr)
        return 2
    with _file_lock(PILOT_DIR / ".pilot.lock"):
        profile, profile_status, profile_err = load_profile()
        config, config_status, config_err = load_config()
        if profile_status == "missing" or config_status == "missing":
            print(
                "未安装（缺少 profile.json 或 config.json）；请先运行 pilot apply。",
                file=sys.stderr,
            )
            return 2
        if profile_status == "corrupt" or profile is None:
            print(f"profile.json 损坏：{profile_err}", file=sys.stderr)
            return 2
        if config_status == "corrupt" or config is None:
            print(f"config.json 损坏：{config_err}", file=sys.stderr)
            return 2
        if not profile or not config:
            print(
                "profile.json 或 config.json 为空；请先运行 pilot apply。",
                file=sys.stderr,
            )
            return 2
        if not _prepare_profile_for_write(profile):
            print(
                "profile.json 同时包含 pilot 与旧版 autopilot 段；请只保留 pilot。",
                file=sys.stderr,
            )
            return 2
        workspace_catalog = None
        identity = _command_identity(config, target)
        if identity is None:
            workspace_catalog = workspace_config(config, profile, {})
            identity = _command_identity(workspace_catalog, target)
        if identity is None:
            print(f"未知口令 {target!r}；请用 status 查看可用口令。", file=sys.stderr)
            return 2
        canonical, command_id = identity
        if workspace_catalog is None and not _update_config_template(config, canonical, command_id, template):
            print(f"未知口令 {target!r}；请用 status 查看可用口令。", file=sys.stderr)
            return 2
        shortcuts = profile.setdefault("shortcuts", {})
        overrides = shortcuts.setdefault("template_overrides", {})
        if workspace_catalog is not None:
            installed_entries = config.get("entry_shortcuts") or {}
            enabled_entry = shortcuts.setdefault(
                "enabled_entry", [key for key in UNIVERSAL_ENTRY_KEYS if key in installed_entries],
            )
            if not isinstance(enabled_entry, list):
                print("profile.json 的 shortcuts.enabled_entry 必须是列表。", file=sys.stderr)
                return 2
            if canonical not in enabled_entry:
                enabled_entry.append(canonical)
            owners, _ = shortcut_override_owners(
                enabled_entry, workspace_catalog["entry_shortcuts"], workspace_catalog["comma_commands"],
            )
            for alias in list(overrides):
                if owners.get(shortcut_override_name(alias)) == canonical:
                    del overrides[alias]
        overrides[canonical] = template
        if not save_json(PROFILE_PATH, profile):
            print("profile.json 写入失败。", file=sys.stderr)
            return 2
        if workspace_catalog is None and not save_json(CONFIG_PATH, config):
            print("config.json 写入失败；下次 apply --upgrade 会重新编译。", file=sys.stderr)
            return 2
        log_event("template_set", target=target, key=canonical, command_id=command_id)
        print(f"已更新 `{canonical}` 的模板；下一次 apply/upgrade 会保留该覆盖。")
    request_background_update()
    return 0


def command_log(limit: int) -> int:
    try:
        lines = LOG_PATH.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        print("（暂无 pilot 日志）")
        return 0
    except OSError as exc:
        print(f"无法读取日志：{exc}", file=sys.stderr)
        return 2
    for line in lines[-limit:]:
        print(line)
    return 0


def _hook_failure(event: str, error: str, detail: str) -> int:
    """Report a refused hook as structured JSON on stderr with exit code 2."""
    print(
        json.dumps(
            {"ok": False, "event": event, "error": error, "detail": detail},
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )
    return 2


def run_hook(event: str, *, host: str = "agy") -> int:
    if host not in PILOT_HOSTS:
        return _hook_failure(event, "unsupported_host", f"unsupported host: {host}")
    payload, payload_err = read_payload()
    if payload is None:
        return _hook_failure(event, "invalid_payload", payload_err)
    try:
        if host == "codex":
            if event == "UserPromptSubmit":
                result = handle_prompt_entry(payload, host="codex")
                osc_frame = ""
            elif event == "Stop":
                result, _ = _evaluate_stop(payload, host="codex")
                osc_frame = ""
            else:
                raise HookExecutionError(
                    "unsupported_event",
                    f"Codex host does not support hook event {event!r}",
                )
        else:
            if event == "SessionStart":
                initial_input = extract_user_text(str(payload.get("lastUserInput") or ""))
                emit_osc_7501(OSC_7501_WORKING if initial_input else OSC_7501_DONE)
                _prune_stale_state_files()
                print("{}", flush=True)
                return 0
            if event in ("PreToolUse", "PostToolUse"):
                return _handle_picker_tool_hook(event, payload)
            if event == "PreInvocation":
                result = handle_pre_invocation(payload)
                osc_frame = OSC_7501_WORKING
            elif event == "Stop":
                result, osc_frame = _evaluate_stop(payload, host="agy")
            else:
                raise HookExecutionError(
                    "unsupported_event",
                    f"AGY host does not support hook event {event!r}",
                )
    except HookExecutionError as exc:
        return _hook_failure(event, exc.code, exc.detail)
    except Exception as exc:
        log_event("hook_failed", hook_event=event, host=host, error=repr(exc))
        return _hook_failure(event, "internal_error", repr(exc))
    reexecuted = _env_value("THE_PILOT_REEXEC", "ORCA_AUTOPILOT_REEXEC") == "1"
    # The parent publishes the decision and writes the child's exact frame
    # using its connection to the pane. Only the private Stop pipe gets this receipt.
    output = {"result": result, "osc_frame": osc_frame} if reexecuted and event == "Stop" else result
    print(json.dumps(output, ensure_ascii=False), flush=True)
    if host == "agy" and not reexecuted and osc_frame:
        emit_osc_7501(osc_frame)
    return 0


def command_worker(target: str, as_json: bool) -> int:
    profile, profile_status, profile_err = load_profile()
    if profile_status != "ok" or profile is None:
        report = {
            "ok": False,
            "status": profile_status,
            "error": profile_err,
            "worker_agents": [],
            "updated_files": [],
        }
        if as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        elif profile_status == "missing":
            print(f"未安装（缺少 profile.json）：{profile_err}", file=sys.stderr)
        else:
            print(f"profile.json 损坏：{profile_err}", file=sys.stderr)
        return 2
    if target == "status":
        success, workers, updated = True, current_worker_agents(profile), []
        models = current_worker_models(profile)
    else:
        success, workers, updated, models = set_worker_agents(target)
        if success:
            request_background_update()
    report = {"ok": success, "worker_agents": workers, "updated_files": updated}
    if models:
        report["worker_models"] = models
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if workers:
            print(worker_priority(workers, models))
        if not success:
            print("Worker switch failed: check profile.json and derived guidance files.", file=sys.stderr)
        for path in updated:
            print(f"updated: {path}")
    return 0 if success else 2


def command_mode(target: str) -> int:
    profile, profile_status, profile_err = load_profile()
    if profile_status == "missing":
        print(f"未安装（缺少 profile.json）：{profile_err}", file=sys.stderr)
        return 2
    if profile_status == "corrupt" or profile is None:
        print(f"profile.json 损坏：{profile_err}", file=sys.stderr)
        return 2
    if target != "status":
        if not set_mode(target):
            print("Mode switch failed: profile.json is missing or unwritable.", file=sys.stderr)
            return 2
        profile, profile_status, profile_err = load_profile()
        if profile_status != "ok" or profile is None:
            print(f"profile.json 损坏：{profile_err}", file=sys.stderr)
            return 2
        request_background_update()
    print(f"Pilot mode: {current_mode(profile)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="runtime.py")
    subparsers = parser.add_subparsers(dest="command", required=True)
    worker = subparsers.add_parser("worker", help="切换或查看 Worker 执行器优先级")
    worker.add_argument("target", nargs="?", default="status", choices=WORKER_TARGETS)
    worker.add_argument("--json", action="store_true")
    mode = subparsers.add_parser("mode", help="切换或查看 Pilot 模式")
    mode.add_argument("target", nargs="?", default="status", choices=(*MODES, "status"))
    hook = subparsers.add_parser("hook", help="运行宿主 Agent 生命周期 Hook")
    hook.add_argument(
        "--host",
        choices=PILOT_HOSTS,
        default="agy",
        help="宿主 Agent 运行时（agy 或 codex，默认 agy）",
    )
    hook.add_argument(
        "--event",
        required=True,
        choices=(
            "SessionStart",
            "PreInvocation",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Stop",
        ),
    )
    status = subparsers.add_parser("status", help="查看模式、场景与 Hook 状态")
    status.add_argument("--json", action="store_true")
    subparsers.add_parser("sync", help="按 scenes/*.md 刷新 GEMINI.md 与 Codex AGENTS.md 场景段")
    setter = subparsers.add_parser("set", help="修改开局/逗号口令模板")
    setter.add_argument("target")
    setter.add_argument("template")
    logger = subparsers.add_parser("log", help="查看最近事件")
    logger.add_argument("--limit", type=int, default=30)
    # argparse includes suppressed subparsers in usage and the help table.
    subparsers.metavar = "{" + ",".join(subparsers.choices) + "}"
    for name, default_host, extra_opts in (
        ("confirm-delivery", "agy", ("request-id",)),
        ("deliver", "codex", ("gate", "cwd")),
    ):
        sub = subparsers.add_parser(name, help=argparse.SUPPRESS)
        subparsers._choices_actions.pop()
        sub.add_argument("--host", choices=PILOT_HOSTS, default=default_host)
        sub.add_argument("--target-kind", choices=DELIVERY_TARGET_KINDS, default="terminal")
        for option in ("cid", "user-turn", "turn-id", "terminal", "incarnation", "transcript", *extra_opts):
            sub.add_argument(f"--{option}", required=True)
        sub.add_argument("--parent-pid", required=True, type=int)
        if name == "deliver":
            sub.add_argument("--enter", action="store_true")
            sub.add_argument("--loop-next", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    if raw_args and raw_args[0] == "announce-boot":
        agy_args = raw_args[1:]
        return command_announce_boot(agy_args[1:] if agy_args[:1] == ["--"] else agy_args)
    args = build_parser().parse_args(raw_args)
    if args.command == "worker":
        return command_worker(args.target, args.json)
    if args.command == "mode":
        return command_mode(args.target)
    if args.command == "hook":
        return run_hook(args.event, host=args.host)
    if args.command == "confirm-delivery":
        return command_confirm_delivery(args)
    if args.command == "deliver":
        return command_deliver(args)
    if args.command == "status":
        return command_status(args.json)
    if args.command == "sync":
        return command_sync()
    if args.command == "set":
        return command_set(args.target, args.template)
    return command_log(args.limit)


if __name__ == "__main__":
    raise SystemExit(main())
