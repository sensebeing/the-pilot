"""Sandboxed tests for The Pilot.

Every test runs inside a ``tempfile.TemporaryDirectory`` and passes an explicit
``--gemini-dir`` or ``THE_PILOT_GEMINI_DIR``; the real ``~/.gemini`` is
never read or written.

resident-fact: settlement: profile 是唯一安装真源，安装/卸载只改托管项；自动投递只在 gate=auto 且未达轮数上限时回车。
resident-fact: admission: 只有同回合已回答的同步提问才放行预填，题数只由提问工具声明（截断的调用一律等待）；异步提问与未回执/失败/空答案一律等待用户。
"""
from __future__ import annotations

import copy
import errno
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from functools import partial
from unittest import mock

from the_pilot import compiler as profile_compiler
from the_pilot import installer
from the_pilot.assets import runtime
from the_pilot.distill import distill_chat_history
from the_pilot.profile import resolve_profile as resolve_user_profile, normalize_comma_alias
from the_pilot.defaults import (
    DEFAULT_SPECS,
    DELIVER_STRATEGIES,
    HARNESS_ORCHESTRATION_SENTENCE,
    PIPELINE_STAGE_CONTRACTS,
    coordinator_cli_names,
)
from the_pilot.project import ProfileError

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "src/the_pilot"
SETUP_SCRIPT = REPO_ROOT / "bin/pilot"
DEFAULT_PROFILE_PATH = SCRIPTS_DIR / "assets/profile.default.json"
PROJECT_PATH = REPO_ROOT / "tests/fixtures/alter-service.json"
PROJECT = json.loads(PROJECT_PATH.read_text(encoding="utf-8"))
resolve_profile = partial(resolve_user_profile, project=PROJECT)
compile_bundle = partial(profile_compiler.compile_bundle, project=PROJECT)
ENGINE_REL = Path("config/the-pilot/runtime.py")
SHELL_ENV_BLOCK = profile_compiler.render_shell_env_block()
LEGACY_SHELL_ENV_BLOCK = (
    '# BEGIN THE_PILOT_SHELL_ENV\n'
    'export AGY_CLI_OSC7501="${AGY_CLI_OSC7501:-off}"\n'
    '# END THE_PILOT_SHELL_ENV\n'
)
SCENES_REL = Path("config/the-pilot/scenes")
GEMINI_REL = Path("config/GEMINI.md")
HOOKS_REL = Path("config/hooks.json")
PROFILE_REL = Path("config/the-pilot/profile.json")
CONFIG_REL = Path("config/the-pilot/config.json")


FAKE_ORCA = """#!__PYTHON__
import json
import os
from pathlib import Path
import subprocess
import sys
import time

root = Path(__ROOT__)
with (root / "orca-calls.jsonl").open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\\n")
args = sys.argv[1:]
if args[:2] == ["terminal", "list"]:
    stop_pid = root / "stop-pid"
    if os.environ.get("FAKE_REQUIRE_SAME_HOOK") == "1" and not stop_pid.exists():
        stop_pid.write_text(str(os.getppid()), encoding="utf-8")
    mutation = os.environ.get("FAKE_LIST_MUTATION")
    if mutation:
        subprocess.run(
            json.loads(mutation),
            stdout=subprocess.DEVNULL, check=True, timeout=2,
        )
    transcript = os.environ.get("FAKE_LIST_TRANSCRIPT")
    if transcript:
        with Path(transcript).open("a", encoding="utf-8") as handle:
            step_type = os.environ["FAKE_LIST_STEP"]
            if step_type == "incomplete":
                handle.write('{"type":')
            else:
                handle.write(json.dumps({"type": step_type, "content": "another step"}) + "\\n")
    worktree = os.environ.get("FAKE_WORKTREE_PATH", str(root / "ws"))
    if "FAKE_TERMINALS_JSON" in os.environ:
        terminals = json.loads(os.environ["FAKE_TERMINALS_JSON"])
    else:
        count = int(os.environ.get("FAKE_TERMINAL_COUNT", "1"))
        agent_identity = os.environ.get("FAKE_AGENT_IDENTITY", "antigravity")
        incarnation_file = os.environ.get("FAKE_TERMINAL_INCARNATION_FILE")
        if incarnation_file and Path(incarnation_file).is_file():
            incarnation = Path(incarnation_file).read_text(encoding="utf-8").strip()
        else:
            incarnation = os.environ.get("FAKE_TERMINAL_INCARNATION", "agy-1")
        terminals = [
            {
                "handle": "term_test" if index == 0 else f"term_test_{index}",
                "agentIdentity": agent_identity,
                "connected": True,
                "writable": True,
                "worktreePath": worktree,
                "incarnationId": incarnation,
            }
            for index in range(count)
        ]
    print(json.dumps({"ok": True, "result": {"terminals": terminals}}, ensure_ascii=False))
elif args[:2] in (["terminal", "send"], ["agent", "send"]):
    if args[0] == "terminal" and os.environ.get("FAKE_REQUIRE_SAME_HOOK") == "1":
        if (root / "stop-pid").read_text(encoding="utf-8") != str(os.getppid()):
            sys.exit("Enter was sent by a different process than Stop's terminal lookup")
    send_mutation = os.environ.get("FAKE_SEND_MUTATION")
    if send_mutation:
        subprocess.run(
            json.loads(send_mutation),
            input=os.environ.get("FAKE_SEND_MUTATION_STDIN", ""),
            text=True,
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=5,
        )
    sleep_ms = os.environ.get("FAKE_SEND_SLEEP_MS")
    if sleep_ms:
        time.sleep(int(sleep_ms) / 1000)
    if args[0] == "terminal":
        result = os.environ.get("FAKE_SEND_RESULT")
        if result == "refused":
            print(json.dumps({
                "ok": False,
                "error": {"code": "agent_prompt_blocked"},
                "result": {"send": {"accepted": False, "refusedReason": "permission"}},
            }))
            sys.exit(1)
        if result == "invalid":
            print("not-json")
        else:
            receipt = {"accepted": os.environ.get("FAKE_SEND_ACCEPTED", "1") != "0"}
            if "FAKE_SEND_PROMPT" in os.environ:
                receipt["prompt"] = json.loads(os.environ["FAKE_SEND_PROMPT"])
            print(json.dumps({"ok": True, "result": {"send": receipt}}, ensure_ascii=False))
    else:
        result = os.environ.get("FAKE_CHAT_SEND_RESULT") or os.environ.get("FAKE_SEND_RESULT")
        if result == "agent_unknown":
            print(json.dumps({"ok": False, "error": {"code": "agent_unknown"}}))
            sys.exit(1)
        if result == "refused":
            print(json.dumps({"ok": True, "result": {"status": "refused"}}))
        elif result == "invalid":
            print("not-json")
        else:
            session_id = (args[args.index("--id") + 1] if "--id" in args else "").removeprefix("orca_session_id:")
            receipt = {"v": 1, "kind": "chat", "orcaSessionId": session_id, "delivery": os.environ.get("FAKE_CHAT_DELIVERY", "admitted_queued")}
            req_id = os.environ.get("FAKE_CHAT_REQUEST_ID", "req-chat-1")
            if req_id:
                receipt["requestId"] = req_id
            print(json.dumps({"ok": True, "result": {"status": "accepted", "receipt": receipt}}, ensure_ascii=False))
elif args[:2] == ["agent", "show"]:
    show_mutation = os.environ.get("FAKE_SHOW_MUTATION")
    if show_mutation:
        subprocess.run(json.loads(show_mutation), stdout=subprocess.DEVNULL, check=True, timeout=5)
    if os.environ.get("FAKE_CHAT_SHOW_EXIT"):
        print(json.dumps({"ok": False, "error": {"code": "agent_unknown"}}))
        sys.exit(int(os.environ["FAKE_CHAT_SHOW_EXIT"]))
    if "FAKE_CHAT_SHOW_JSON" in os.environ:
        print(os.environ["FAKE_CHAT_SHOW_JSON"])
    else:
        session_id = (args[2] if len(args) > 2 else "").removeprefix("orca_session_id:")
        agent = os.environ.get("FAKE_CHAT_AGENT") or os.environ.get("FAKE_AGENT_IDENTITY", "antigravity")
        print(json.dumps({
            "ok": True,
            "result": {"orcaSessionId": session_id, "kind": "chat", "places": [{"kind": "chat", "agent": agent, "worktreeId": "folder:test-folder-1"}]},
        }, ensure_ascii=False))
else:
    print(json.dumps({"ok": False}))
"""


def load_default_profile() -> dict:
    return json.loads(DEFAULT_PROFILE_PATH.read_text(encoding="utf-8"))


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def base_env(root: Path) -> dict[str, str]:
    return {
        "HOME": str(root / "home"),
        "PATH": f"{root / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": str(root / "tmp"),
        "THE_PILOT_DISABLE_AUTO_UPDATE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "en_US.UTF-8",
    }


def fake_orca(root: Path) -> Path:
    (root / "bin").mkdir(parents=True, exist_ok=True)
    path = root / "bin" / "orca"
    script = FAKE_ORCA.replace("__PYTHON__", sys.executable).replace(
        "__ROOT__", repr(str(root))
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def run_setup(root: Path, gemini: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(SETUP_SCRIPT),
            *args,
            "--project",
            str(PROJECT_PATH),
            "--gemini-dir",
            str(gemini),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=base_env(root),
        timeout=60,
    )


def apply_profile(root: Path, gemini: Path, *args: str) -> dict:
    result = run_setup(root, gemini, "apply", *args)
    if result.returncode != 0:
        raise AssertionError(f"apply failed: {result.stderr}\n{result.stdout}")
    return json.loads(result.stdout)


def run_setup_default(root: Path, *args: str) -> subprocess.CompletedProcess:
    """Run a default HOME install without redirecting ``~/.gemini``."""
    return subprocess.run(
        [
            sys.executable,
            str(SETUP_SCRIPT),
            *args,
            "--project",
            str(PROJECT_PATH),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=base_env(root),
        timeout=60,
    )


def engine_env(root: Path, gemini: Path, state: Path, extra: dict | None = None) -> dict[str, str]:
    env = base_env(root)
    env["THE_PILOT_GEMINI_DIR"] = str(gemini)
    env["THE_PILOT_STATE_DIR"] = str(state)
    for key, value in (extra or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def run_engine(
    root: Path,
    gemini: Path,
    state: Path,
    *args: str,
    stdin: str = "",
    extra_env: dict | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(gemini / ENGINE_REL), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=engine_env(root, gemini, state, extra_env),
        timeout=30,
    )


def run_default_engine(
    root: Path, gemini: Path, state: Path, *args: str
) -> subprocess.CompletedProcess:
    """Run the installed engine where ``~/.gemini`` is the default install."""
    env = engine_env(root, gemini, state)
    env.pop("THE_PILOT_GEMINI_DIR", None)
    return subprocess.run(
        [sys.executable, str(gemini / ENGINE_REL), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def write_transcript(
    root: Path, name: str, steps: list[dict], *, append: bool = False
) -> Path:
    path = root / name
    with path.open("a" if append else "w", encoding="utf-8") as handle:
        for step in steps:
            handle.write(json.dumps(step, ensure_ascii=False) + "\n")
    return path


def payload(conversation_id: str, **fields) -> str:
    body = {"conversationId": conversation_id}
    body.update(fields)
    return json.dumps(body, ensure_ascii=False)


def suggestion(
    prompt: str,
    *,
    alt: str = "",
    scene: str = "plan-and-orchestrate",
    gate: str = "auto",
) -> str:
    lines = [
        "方案已就绪。",
        "",
        f"> 💡 **下一步建议（已自动预填，按 Enter 发送）**：{prompt}",
    ]
    if alt:
        lines.append(f"↳ 备选 ,2：{alt}")
    tag = {"scene": scene, "gate": gate, "1": prompt}
    if alt:
        tag["2"] = alt
    lines.append(f"<!-- pilot: {json.dumps(tag, ensure_ascii=False)} -->")
    return "\n".join(lines)


ANSWER_HEADER = (
    "Created At: 2026-11-10 10:00:02\n"
    "Completed At: 2026-11-10 10:00:03\n\n"
)


def ask_args(count: int) -> dict:
    """Return a question call's `args` carrying `count` questions."""
    return {
        "args": {
            "questions": json.dumps(
                [{"question": f"Q{index}"} for index in range(1, count + 1)],
                ensure_ascii=False,
            )
        }
    }


def calls(root: Path) -> list[list[str]]:
    log = root / "orca-calls.jsonl"
    if not log.is_file():
        return []
    return [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def send_calls(root: Path) -> list[list[str]]:
    return [item for item in calls(root) if item[:2] == ["terminal", "send"]]


def terminal_list_calls(root: Path) -> list[list[str]]:
    return [item for item in calls(root) if item[:2] == ["terminal", "list"]]


def agent_show_calls(root: Path) -> list[list[str]]:
    return [item for item in calls(root) if item[:2] == ["agent", "show"]]


def agent_send_calls(root: Path) -> list[list[str]]:
    return [item for item in calls(root) if item[:2] == ["agent", "send"]]


def text_argument(argv: list[str]) -> str:
    try:
        return argv[argv.index("--text") + 1]
    except (ValueError, IndexError):
        return ""


def state_path(state: Path, conversation_id: str) -> Path:
    digest = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()[:24]
    return state / f"session-{digest}.json"


def read_state(state: Path, conversation_id: str) -> dict:
    path = state_path(state, conversation_id)
    return read_json(path) if path.is_file() else {}


class CompilerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enterContext(mock.patch.dict(
            os.environ, {"THE_PILOT_GEMINI_DIR": self.temp.name}
        ))
        self.base = load_default_profile()

    def test_render_and_merge_default_block(self) -> None:
        """The managed export must preserve explicit values and stay idempotent."""
        original = "# user shell settings\nalias ls='ls -h'\n"
        merged = profile_compiler.merge_shell_env(original)
        self.assertEqual(merged, original + "\n" + SHELL_ENV_BLOCK)
        self.assertEqual(profile_compiler.merge_shell_env(merged), merged)

        suffix = "export USER_SETTING=1\n\n"
        stale = LEGACY_SHELL_ENV_BLOCK
        self.assertEqual(
            profile_compiler.merge_shell_env(original + stale + suffix),
            original + SHELL_ENV_BLOCK + suffix,
        )
        self.assertEqual(profile_compiler.merge_shell_env(merged, stale), original + "\n" + stale)

    def test_strip_preserves_user_content_and_tidies_seam(self) -> None:
        """Uninstall must remove only the block and excess blank lines at its seam."""
        before = "# user shell settings\r\nexport BEFORE=1\r\n"
        after = "export AFTER=1\r\n\r\n"
        strip = profile_compiler.strip_shell_env
        self.assertEqual(strip(SHELL_ENV_BLOCK), "")
        self.assertEqual(strip(before + "\r\n" + SHELL_ENV_BLOCK), before)
        self.assertEqual(
            strip(before + "\r\n\r\n" + SHELL_ENV_BLOCK + "\r\n" + after),
            before + "\r\n" + after,
        )
        self.assertEqual(strip(after), after)

    def test_malformed_markers_fail_closed(self) -> None:
        """An ambiguous marker range must never cause user shell text to be removed."""
        begin, *_, end = SHELL_ENV_BLOCK.splitlines(keepends=True)
        for malformed in (
            begin, end, end + begin, begin + SHELL_ENV_BLOCK, SHELL_ENV_BLOCK * 2,
            "echo " + SHELL_ENV_BLOCK, SHELL_ENV_BLOCK.rstrip("\n") + " user comment\n",
        ):
            with self.subTest(malformed=malformed):
                for transform in (profile_compiler.merge_shell_env, profile_compiler.strip_shell_env):
                    with self.assertRaises(ValueError):
                        transform(malformed)

    def test_presets_cover_the_three_supported_profiles(self) -> None:
        self.assertEqual(
            set(DEFAULT_SPECS["presets"]),
            {"recommended", "conservative", "orchestration-only"},
        )
        recommended = resolve_profile(self.base, preset="recommended")
        self.assertEqual(recommended["pilot"]["mode"], "gate")
        self.assertEqual(recommended["pilot"]["max_consecutive_auto_turns"], 8)
        self.assertEqual(len(recommended["scenes"]["enabled_scenes"]), 4)
        self.assertEqual(len(recommended["shortcuts"]["enabled_entry"]), 7)
        config = compile_bundle(recommended).config_json
        feedback = config["entry_shortcuts"]["fb"]["template"]
        comma_feedback = next(command["template"] for command in config["comma_commands"].values() if ",fb" in command["aliases"])
        self.assertEqual(feedback, comma_feedback)
        for clause in ("$alter-feedback", "$debug", "直接执行 claim", "无需再询问", "端到端调用拓扑", "{arg}"):
            self.assertIn(clause, feedback)

        conservative = resolve_profile(self.base, preset="conservative")
        # resident-fact: admission: default delivery runs targeted dev E2E, retaining prod/suite gates.
        for preset in ("recommended", "conservative", "orchestration-only"):
            self.assertEqual(resolve_profile(self.base, preset=preset)["scenes"]["deliver_strategy"], "merge_dev_e2e")
        scene = compile_bundle(resolve_profile(self.base)).scenes["03-deliver-and-verify.md"]
        self.assertIn("部署后默认执行受影响链路的定向 dev E2E", scene)
        self.assertIn("当前环境不具备执行条件", scene)
        self.assertIn("全量/批量套件", scene)
        self.assertEqual(conservative["pilot"]["mode"], "confirm")
        self.assertEqual(conservative["pilot"]["max_consecutive_auto_turns"], 4)
        self.assertEqual(conservative["shortcuts"]["enabled_entry"], ["r", "rt", "d", "pull"])

        orchestration = resolve_profile(
            self.base, preset="orchestration-only"
        )
        self.assertEqual(orchestration["pilot"]["mode"], "off")
        self.assertEqual(orchestration["scenes"]["enabled_scenes"], [])
        self.assertEqual(orchestration["shortcuts"]["enabled_entry"], [])
        bundle = compile_bundle(orchestration)
        self.assertEqual(bundle.scenes, {})

    def test_legacy_profile_section_normalizes_once_and_dual_owners_fail(self) -> None:
        """Failure means an old profile keeps a second owner for mode and turn cap."""
        legacy = dict(self.base)
        legacy["schema"] = "orca-autopilot-profile/v1"
        legacy["autopilot"] = legacy.pop("pilot")
        legacy["orchestration"] = dict(self.base["orchestration"])
        normalized = resolve_profile(legacy, preset=None)
        self.assertEqual(normalized["schema"], "the-pilot-profile/v1")
        self.assertIn("pilot", normalized)
        self.assertNotIn("autopilot", normalized)
        self.assertEqual(normalized["pilot"], self.base["pilot"])

        ambiguous = dict(legacy)
        ambiguous["pilot"] = dict(self.base["pilot"])
        with self.assertRaises(ProfileError) as caught:
            resolve_profile(ambiguous, preset=None)
        self.assertIn("pilot", str(caught.exception))
        self.assertIn("autopilot", str(caught.exception))

    def test_four_dimension_profile_compiles_into_config_scenes_and_block(self) -> None:
        profile = resolve_profile(
            self.base,
            preset="recommended",
            overrides={
                "orchestration": {"worker_agents": ["codex"], "review_agents": ["agy", "codex"]},
                "pilot": {"mode": "confirm", "max_consecutive_auto_turns": 12},
                "scenes": {
                    "enabled_scenes": ["deliver-and-verify", "plan-and-orchestrate"],
                    "deliver_strategy": "merge_dev_e2e",
                    "enable_feedback_email": True,
                    "guardrails": ["必须补测试", "不得新增账本"],
                },
                "shortcuts": {
                    "enabled_entry": ["r", "d"],
                    "custom_entry": {
                        "go": {"template": "按 {arg} 推进", "requires_arg": True}
                    },
                    "custom_comma": {
                        "ts": {
                            "template": "先跑最小定向测试",
                            "aliases": [",t1"],
                            "scene": "deliver-and-verify",
                        }
                    },
                    "template_overrides": {
                        "r": "审查 {arg} 并报告",
                        ",ts": "覆盖后的测试模板",
                    },
                },
            },
        )
        self.assertEqual(profile["orchestration"]["worker_agents"], ["codex"])
        self.assertEqual(profile["orchestration"]["review_agents"], ["agy", "codex"])
        self.assertEqual(profile["pilot"]["mode"], "confirm")
        self.assertEqual(profile["pilot"]["max_consecutive_auto_turns"], 12)
        self.assertEqual(
            profile["scenes"]["enabled_scenes"],
            ["plan-and-orchestrate", "deliver-and-verify"],
        )
        bundle = compile_bundle(profile)
        self.assertEqual(
            sorted(bundle.scenes),
            ["01-plan-and-orchestrate.md", "03-deliver-and-verify.md"],
        )
        self.assertIn("merge_dev_e2e", bundle.scenes["03-deliver-and-verify.md"])
        self.assertIn("E2E", bundle.scenes["03-deliver-and-verify.md"])
        self.assertEqual(
            bundle.config_json["entry_shortcuts"]["r"]["template"], "审查 {arg} 并报告"
        )
        self.assertEqual(
            bundle.config_json["entry_shortcuts"]["go"]["template"], "按 {arg} 推进"
        )
        comma_templates = {
            alias: command["template"]
            for command in bundle.config_json["comma_commands"].values()
            for alias in command["aliases"]
        }
        self.assertEqual(comma_templates[",r"], "审查 {arg} 并报告")
        self.assertEqual(comma_templates[",go"], "按 {arg} 推进")
        self.assertEqual(comma_templates[",ts"], "覆盖后的测试模板")
        self.assertEqual(comma_templates[",t1"], "覆盖后的测试模板")
        self.assertEqual(
            bundle.config_json["entry_shortcuts"]["r"]["canonical_key"], "r"
        )
        ts_command = next(
            command
            for command in bundle.config_json["comma_commands"].values()
            if ",ts" in command["aliases"]
        )
        self.assertEqual(ts_command["canonical_key"], "ts")
        self.assertTrue(ts_command["command_id"].startswith("CMD_CUSTOM_COMMA_"))
        self.assertIn("必须补测试", bundle.gemini_block)
        self.assertIn("不得新增账本", bundle.gemini_block)

    def test_delivery_and_closeout_follow_the_active_repository_workflows(self) -> None:
        """Global scenes follow local repository rules and current authorization."""
        bundle = profile_compiler.compile_bundle(resolve_user_profile(self.base))
        delivery = bundle.scenes["03-deliver-and-verify.md"]
        closeout = bundle.scenes["04-closeout-and-sync.md"]
        for scene in (delivery, closeout):
            self.assertIn("AGENTS.md", scene)
            self.assertIn("CLAUDE.md", scene)
            self.assertIn("runbook", scene)
        self.assertIn("scenes.deliver_strategy", delivery)
        self.assertIn("发布交接", delivery)
        self.assertIn("台账", closeout)
        self.assertIn("当尚有已授权的结案", closeout)
        self.assertIn("外部发送仍遵循当前授权", closeout)
        self.assertIn("已授权的领域技能", closeout)
        self.assertIn("工作区生命周期脚本", closeout)

    def test_orchestration_text_carries_required_rules(self) -> None:
        bundle = compile_bundle(
            resolve_profile(self.base, preset="recommended")
        )
        text = bundle.gemini_block
        self.assertIn(HARNESS_ORCHESTRATION_SENTENCE, text)
        self.assertIn("Agent 单一语义 Owner 三步判断模型", text)
        self.assertIn("仅文件组织可调整，理由在 worker_done 汇报", text)
        self.assertIn("worker_done", text)
        self.assertIn("未经确认改变安全门禁、内部跨模块/外部合同及状态机边界", text)
        self.assertIn("不改变未获授权的安全门禁或跨模块/外部合同边界", text)
        self.assertNotIn("文件行数上限", text)
        self.assertIn("提问未答", text)
        self.assertNotIn("调用 `ask_question` 并输出 `scene=NONE`", text)
        self.assertNotIn("调用 `ask_question` 时必须 `gate=pause`", text)
        self.assertTrue(text.startswith(profile_compiler.GEMINI_BEGIN))
        self.assertLess(len(bundle.gemini_block.encode("utf-8")), 20000)
        self.assertIn("- **,1（主推）**：", bundle.gemini_block)
        self.assertNotIn("\n- 主推：", bundle.gemini_block)
        self.assertEqual(len(bundle.scenes), 4)
        for scene in bundle.scenes.values():
            self.assertIn("auto_in_gate_mode: true", scene)
        closeout = bundle.scenes["04-closeout-and-sync.md"]
        self.assertIn("alert_transition.py close", closeout)
        self.assertIn("prod 无需发版已核验", closeout)
        self.assertIn("gate=auto", closeout)
        for obligation in (
            "pending-prod-publish.md", "WORKING.md", "worker-release",
            "terminal-state reclaimable", "cleanup-stale-worktrees.py",
            "origin/main", "session.py release", "不删目录分支",
            "docs/backlog/*-complete.md", "scene=NONE",
        ):
            self.assertIn(obligation, closeout)
        self.assertEqual(
            text.index(profile_compiler.SCENES_BEGIN)
            < text.index(profile_compiler.SCENES_END)
            < text.index(profile_compiler.GEMINI_END),
            True,
        )

    def test_coordinator_agent_normalizes_and_legacy_profiles_default_to_agy(self) -> None:
        # Failure means an installed profile without coordinator_agent stops
        # validating, codex/agy aliases fail to normalize, or an unsupported
        # agent silently becomes the Tier-1 primary.
        legacy = copy.deepcopy(self.base)
        legacy["orchestration"].pop("coordinator_agent", None)
        normalized = resolve_profile(legacy, preset=None)
        self.assertEqual(normalized["orchestration"]["coordinator_agent"], "agy")
        for value, expected in (
            ("agy", "agy"),
            ("antigravity", "agy"),
            (" Antigravity ", "agy"),
            ("codex", "codex"),
            (" Codex ", "codex"),
            ("both", "both"),
            (" BOTH ", "both"),
            ("agy,codex", "both"),
            ("codex,agy", "both"),
            (" Agy , Codex ", "both"),
            ("antigravity,codex", "both"),
            ("codex,antigravity", "both"),
            (" Codex , Antigravity ", "both"),
        ):
            with self.subTest(value=value):
                profile = resolve_profile(
                    self.base,
                    preset=None,
                    overrides={"orchestration": {"coordinator_agent": value}},
                )
                self.assertEqual(
                    profile["orchestration"]["coordinator_agent"], expected
                )
        for value in ("claude", "gemini", "", "agy,claude", "agy,agy", "agy,"):
            with self.subTest(value=value):
                with self.assertRaises(ProfileError):
                    resolve_profile(
                        self.base,
                        preset=None,
                        overrides={"orchestration": {"coordinator_agent": value}},
                    )

    def test_worker_model_preferences_normalize_and_clear_by_agent(self) -> None:
        """Aliases must share one preference, even when the agent leaves the active order."""
        profile = resolve_profile(self.base, preset=None, overrides={"orchestration": {
            "worker_agents": ["codex", "cc"],
            "worker_models": {"antigravity": {"model": "gemini-4-neon-high", "effort": " HIGH "}},
        }})
        self.assertEqual(profile["orchestration"]["worker_agents"], ["codex", "claude"])
        self.assertEqual(profile["orchestration"]["worker_models"], {
            "agy": {"model": "gemini-4-neon-high", "effort": "high"},
        })
        cleared = resolve_profile(profile, preset=None, overrides={"orchestration": {
            "worker_agents": ["antigravity", "codex"],
            "worker_models": {"antigravity": None},
        }})
        self.assertEqual(cleared["orchestration"]["worker_agents"], ["agy", "codex"])
        self.assertNotIn("worker_models", cleared["orchestration"])

    def test_invalid_worker_preferences_are_rejected(self) -> None:
        """Invalid identities or flag values must fail before they become guidance."""
        valid = {"model": "gemini-4-neon-high"}
        invalid = [
            {"worker_agents": ["agy", "antigravity"]},
            {"worker_agents": ["unknown"]},
            {"worker_models": {"agy": valid, "antigravity": None}},
            {"worker_models": {"unknown": valid}},
            *({"worker_models": {"agy": spec}} for spec in (
                {"effort": "high"}, {**valid, "effort": "extreme"}, {**valid, "extra": True},
                *({"model": model} for model in ("", "two words", "line\nbreak", "back`tick", "control\x00")),
            )),
        ]
        for orchestration in invalid:
            with self.subTest(orchestration=orchestration), self.assertRaises(ProfileError):
                resolve_profile(self.base, preset=None, overrides={"orchestration": orchestration})

    def test_worker_launch_guidance_matches_for_each_order_size(self) -> None:
        """Each dispatch example and fallback hint must carry the selected agent's flags."""
        model = {"agy": {"model": "gemini-4-neon-high", "effort": "high"}}
        flags = "--agent antigravity --model gemini-4-neon-high --effort high"
        claude = profile_compiler.render_orchestration_block(resolve_profile(self.base, preset=None))
        for workers, hint, suffix in (
            (["agy"], "", ""),
            (["agy", "codex"], "次选 `--agent codex`；", "，其次使用 Codex（`--agent codex`）"),
            (["agy", "codex", "claude"], "次选 `--agent codex` / `--agent claude`；",
             "，其次使用 Codex（`--agent codex`），备选 Claude Code（`--agent claude`）"),
        ):
            with self.subTest(workers=workers):
                profile = resolve_profile(self.base, preset=None, overrides={"orchestration": {
                    "worker_agents": workers, "worker_models": model,
                }})
                block = profile_compiler.render_orchestration_block(profile)
                self.assertIn(f"优先使用 AGY（`{flags}`）{suffix}。", block)
                self.assertIn(f"--worktree current {flags} --json`（{hint}或 `task-create`", block)
                self.assertEqual(block.count(f"{flags} --setup run --json"), 2)
                self.assertEqual(runtime.update_orchestration_guidance(claude, workers, model), block)
                self.assertEqual(runtime.update_orchestration_guidance(block, ["claude", "codex"]), claude)

    def test_worker_model_fast_tier_normalization_rendering_and_invalid_specs(self) -> None:
        # Failure means per-agent fast-tier worker model config breaks zero-migration
        # single-owner normalization, fast-only rendering, tier fallback, or fail-closed
        # rejection of invalid model/effort/fast structures.
        fast_only = resolve_profile(self.base, preset=None, overrides={"orchestration": {
            "worker_agents": ["agy", "codex", "claude"],
            "worker_models": {
                "antigravity": {
                    "model": "gemini-4-neon-high",
                    "fast": {"model": "gemini-helium-high"},
                },
                "codex": {
                    "fast": {"model": "gpt-6.2-sol", "effort": " MEDIUM "},
                },
            },
        }})
        models = fast_only["orchestration"]["worker_models"]
        self.assertEqual(models, {
            "agy": {
                "model": "gemini-4-neon-high",
                "fast": {"model": "gemini-helium-high"},
            },
            "codex": {
                "fast": {"model": "gpt-6.2-sol", "effort": "medium"},
            },
        })
        self.assertEqual(
            runtime.format_worker_launch_flags("agy", models),
            "--agent antigravity --model gemini-4-neon-high",
        )
        self.assertEqual(
            runtime.format_worker_launch_flags("agy", models, tier="fast"),
            "--agent antigravity --model gemini-helium-high",
        )
        self.assertEqual(
            runtime.format_worker_fast_flags("agy", models),
            "--model gemini-helium-high",
        )
        self.assertEqual(
            runtime.format_worker_launch_flags("codex", models),
            "--agent codex",
        )
        self.assertEqual(
            runtime.format_worker_launch_flags("codex", models, tier="fast"),
            "--agent codex --model gpt-6.2-sol --effort medium",
        )
        self.assertEqual(
            runtime.format_worker_fast_flags("codex", models),
            "--model gpt-6.2-sol --effort medium",
        )
        # Agent without configured fast tier falls back to default flags.
        self.assertEqual(runtime.format_worker_fast_flags("claude", models), "")
        self.assertEqual(
            runtime.format_worker_launch_flags("claude", models, tier="fast"),
            "--agent claude",
        )
        default_only = {"agy": {"model": "gemini-4-neon-high"}}
        self.assertEqual(
            runtime.format_worker_launch_flags("agy", default_only, tier="fast"),
            "--agent antigravity --model gemini-4-neon-high",
        )
        with self.assertRaises(ValueError):
            runtime.format_worker_launch_flags("agy", models, tier="turbo")  # type: ignore[arg-type]

        block = profile_compiler.render_orchestration_block(fast_only)
        self.assertIn(
            "优先使用 AGY（`--agent antigravity --model gemini-4-neon-high`；快 `--model gemini-helium-high`），"
            "其次使用 Codex（`--agent codex`；快 `--model gpt-6.2-sol --effort medium`），"
            "备选 Claude Code（`--agent claude`）。",
            block,
        )
        self.assertIn(
            "primary: --agent antigravity --model gemini-4-neon-high (fast: --model gemini-helium-high)",
            runtime.worker_priority(["agy", "codex", "claude"], models),
        )
        self.assertIn(
            "secondary: --agent codex (fast: --model gpt-6.2-sol --effort medium) / --agent claude",
            runtime.worker_priority(["agy", "codex", "claude"], models),
        )
        reload_msg = runtime.compile_worker_hot_reload(["agy", "codex"], models)
        self.assertIn("--agent antigravity --model gemini-4-neon-high", reload_msg)
        self.assertIn("--agent antigravity --model gemini-helium-high", reload_msg)
        self.assertIn("(fast: --model gemini-helium-high)", reload_msg)

        # Merge/clear isolation via resolve_profile.
        cleared_fast = resolve_profile(fast_only, preset=None, overrides={"orchestration": {
            "worker_models": {"agy": {"fast": None}, "codex": {"fast": None}},
        }})
        self.assertEqual(
            cleared_fast["orchestration"]["worker_models"],
            {"agy": {"model": "gemini-4-neon-high"}},
        )
        updated_default = resolve_profile(fast_only, preset=None, overrides={"orchestration": {
            "worker_models": {"agy": {"model": "gemini-4-neon-xhigh"}},
        }})
        self.assertEqual(
            updated_default["orchestration"]["worker_models"]["agy"],
            {"model": "gemini-4-neon-xhigh", "fast": {"model": "gemini-helium-high"}},
        )

        # Fail-closed invalid specs for default + fast slots.
        for bad_spec in (
            {},
            {"effort": "high"},
            {"effort": "high", "fast": {"model": "gemini-helium-high"}},
            {"model": None, "fast": {"model": "gemini-helium-high"}},
            {"fast": "gemini-helium-high"},
            {"fast": {}},
            {"fast": {"effort": "low"}},
            {"fast": {"model": "bad space"}},
            {"fast": {"model": "gemini-helium-high", "effort": "extreme"}},
            {"fast": {"model": "gemini-helium-high", "extra": True}},
            {"turbo": {"model": "gemini-helium-high"}},
        ):
            with self.subTest(bad_spec=bad_spec), self.assertRaises(ProfileError):
                resolve_profile(
                    self.base,
                    preset=None,
                    overrides={"orchestration": {"worker_models": {"agy": bad_spec}}},
                )

    def test_two_tier_guidance_survives_worker_hot_switch(self) -> None:
        # Failure means generated guidance can send coordinators down an invalid
        # dispatch path, take mail before Orca wakes them, or drift on `,worker`.
        profile = resolve_profile(self.base, preset="recommended")
        section = profile_compiler.render_orchestration_section(profile)
        for required in (
            "Tier-1 主会话",
            "Tier-2 子会话",
            "agy --dangerously-skip-permissions",
            "agy-switch",
            "magpie agy",
            "trustedWorkspaces",
            "严禁以 `claude`/`codex` 启动或降级充当 Tier-1 主会话",
            'worker-start --spec "<任务契约>" --worktree current --agent claude --json',
            'worker-start --spec "<任务契约>" --worktree new-child --name <name> --agent claude --setup run --json',
            'worker-start --spec "<任务契约>" --worktree new-child --repo path:<目标仓库根> --name <name> --agent claude --setup run --json',
            "--spec-file <路径>",
            "--setup skip",
            "scene=NONE",
            "Orca 原生唤醒",
            "orca orchestration check --environment local --json",
            "自动标记已处理",
            "reply --id <msg_id>",
            'orca orchestration send --environment local --to dispatch:<dispatch_id> --subject "<主题>" --body-file <路径> --json',
            "worker_done",
            "仅文件组织可调整",
            "不得降低最简领域模型",
            "orca orchestration ask",
            "`reply` 不得默许",
            "双表/双状态机",
            "Python 封装或排版",
            "旁路表或状态机",
            "领域入口与核心实体真值",
            "对照业务目标与 Anchor 0 蓝图",
            "真实 diff 与改动后模块全貌",
            "重读起点、盘点现状、零基对账",
        ):
            self.assertIn(required, section)
        self.assertNotIn("check --wait", section)
        self.assertNotIn("--ack", section)
        self.assertNotIn(
            "worker-start --worktree path:<子工作区路径> --terminal <handle>", section
        )
        for initial, target in (
            (["claude", "codex"], ["codex", "claude"]),
            (["claude"], ["claude", "codex"]),
            (["codex"], ["codex", "claude"]),
        ):
            with self.subTest(initial=initial, target=target):
                block = profile_compiler.render_orchestration_block(
                    resolve_profile(
                        self.base,
                        preset=None,
                        overrides={"orchestration": {"worker_agents": initial}},
                    )
                )
                expected = profile_compiler.render_orchestration_block(
                    resolve_profile(
                        self.base,
                        preset=None,
                        overrides={"orchestration": {"worker_agents": target}},
                    )
                )
                self.assertEqual(
                    runtime.update_orchestration_guidance(block, target), expected
                )

    def test_codex_coordinator_guidance_omits_agy_directives_and_survives_worker_switch(self) -> None:
        # Failure means selecting codex as Tier-1 coordinator leaks AGY-only
        # launch instructions into guidance or drifts when `,worker` hot-switches.
        codex_profile = resolve_profile(
            self.base,
            preset="recommended",
            overrides={"orchestration": {"coordinator_agent": "codex"}},
        )
        section = profile_compiler.render_orchestration_section(codex_profile)
        for required in (
            "Tier-1 主会话",
            "原生 **Codex**（`codex`，默认模型与账号由本机 `~/.codex/config.toml` / Magpie 配置管理）。",
            "**严禁以 `claude`/`agy` 启动或降级充当 Tier-1 主会话**。",
            "主会话从业务目标零基推导最简领域模型并严格评审",
        ):
            self.assertIn(required, section)
        for forbidden in (
            "agy --dangerously-skip-permissions",
            "agy-switch",
            "trustedWorkspaces",
            "magpie agy",
            "严禁以 `claude`/`codex` 启动或降级充当 Tier-1 主会话",
        ):
            self.assertNotIn(forbidden, section)

        for initial, target in (
            (["claude", "codex"], ["codex", "claude"]),
            (["claude", "codex"], ["agy", "codex", "claude"]),
        ):
            with self.subTest(initial=initial, target=target):
                block = profile_compiler.render_orchestration_block(
                    resolve_profile(
                        self.base,
                        preset=None,
                        overrides={
                            "orchestration": {
                                "coordinator_agent": "codex",
                                "worker_agents": initial,
                            }
                        },
                    )
                )
                expected = profile_compiler.render_orchestration_block(
                    resolve_profile(
                        self.base,
                        preset=None,
                        overrides={
                            "orchestration": {
                                "coordinator_agent": "codex",
                                "worker_agents": target,
                            }
                        },
                    )
                )
                self.assertEqual(
                    runtime.update_orchestration_guidance(block, target), expected
                )

    def test_dual_coordinator_both_renders_agy_and_codex_and_expands_cli_checks(self) -> None:
        # Failure means coordinator_agent="both" contradicts either AGY or Codex
        # Tier-1 rules, drifts across `,worker` hot-switch, or checks literal
        # "both" instead of ("agy", "codex") in missing_cli_warnings.
        both_profile = resolve_user_profile(
            self.base,
            preset="recommended",
            overrides={
                "orchestration": {
                    "coordinator_agent": "codex,antigravity",
                    "worker_agents": ["claude"],
                    "review_agents": ["claude"],
                }
            },
        )
        self.assertEqual(both_profile["orchestration"]["coordinator_agent"], "both")
        self.assertEqual(coordinator_cli_names("both"), ("agy", "codex"))
        section = profile_compiler.render_orchestration_section(both_profile)
        for required in (
            "原生 **AGY**（`antigravity`，直接 `agy --dangerously-skip-permissions`",
            "或 **Codex**（`codex`，默认模型与账号由本机 `~/.codex/config.toml` / Magpie 配置管理）",
            "两者均为合法 Tier-1 主会话按任务切换。",
            "**严禁以 `claude` 启动或降级充当 Tier-1 主会话**。",
        ):
            self.assertIn(required, section)
        for forbidden in (
            "严禁以 `claude`/`codex` 启动或降级充当 Tier-1 主会话",
            "严禁以 `claude`/`agy` 启动或降级充当 Tier-1 主会话",
        ):
            self.assertNotIn(forbidden, section)

        bundle = profile_compiler.compile_bundle(both_profile)
        codex_doc = profile_compiler.merge_codex_agents_md("", bundle.gemini_block)
        self.assertIn("两者均为合法 Tier-1 主会话按任务切换。", codex_doc)
        self.assertIn("**严禁以 `claude` 启动或降级充当 Tier-1 主会话**。", codex_doc)
        self.assertNotIn("ask_question", codex_doc)

        block_before = profile_compiler.render_orchestration_block(both_profile)
        target_profile = resolve_user_profile(
            self.base,
            preset="recommended",
            overrides={
                "orchestration": {
                    "coordinator_agent": "both",
                    "worker_agents": ["agy", "codex"],
                    "review_agents": ["claude"],
                }
            },
        )
        self.assertEqual(
            runtime.update_orchestration_guidance(block_before, ["agy", "codex"]),
            profile_compiler.render_orchestration_block(target_profile),
        )

        checked: list[str] = []

        def fake_which(name: str) -> str:
            checked.append(name)
            return "" if name in {"agy", "codex"} else f"/usr/bin/{name}"

        with mock.patch.object(installer.shutil, "which", side_effect=fake_which):
            warnings = installer.missing_cli_warnings(both_profile)
        self.assertNotIn("both", checked)
        self.assertIn("agy", checked)
        self.assertIn("codex", checked)
        self.assertTrue(any("`agy`" in item for item in warnings), warnings)
        self.assertTrue(any("`codex`" in item for item in warnings), warnings)

    def test_orchestration_delegates_heavy_verification_and_bounds_reader_load(self) -> None:
        # Failure means Tier-1 Coordinators regain ownership of heavy
        # verification and long waits, short Orca messages pay a draft-file
        # turn tax, or unbounded repo/Orca reads and inline Python bloat the
        # main-session context.
        profile = resolve_profile(self.base, preset="recommended")
        section = profile_compiler.render_orchestration_section(profile)

        for clause in (
            "独立分支完成修改、定向测试与秒级本地静态门禁",
            "待主会话零基复审",
            "worker 执行模型级 `guard review`、仓库原子合入流程",
            "长构建/部署/探测等待",
            "不挂后台 `guard review`、测试套件/构建轮询",
        ):
            self.assertIn(clause, section)
        for repository_specific in (
            "check-doc-structure", "product-quality", "git-land.py",
        ):
            self.assertNotIn(repository_specific, section)

        for clause in (
            '单段契约用 `--spec "<任务契约>"` 一轮发出',
            '单段正文用 `--body "<正文>"` 一轮发出',
            "多段才用 `--spec-file <路径>`",
            "多段才用 `--body-file <路径>`",
            "与最终只读核查同轮写入，不单独起草",
        ):
            self.assertIn(clause, section)
        self.assertNotIn("多行正文统一用 `--body-file`", section)
        self.assertNotIn("多行契约用 `--spec-file <路径>`", section)

        for clause in (
            "主会话并行批量执行只读核查",
            "查 diff 先 `git diff --stat` 再按 `-- <paths>` 限定",
            "禁用整分支无界 `git show`/`git diff`",
            "Orca 查询用有界选择器（`--terminal-state reclaimable`、`--worktree path:<路径>`）",
            "多行 Python 用 `uv run --project ...`/`.py`",
            "禁嵌套引号 `python3 -c`",
            "不挂后台 `guard review`、测试套件/构建轮询",
        ):
            self.assertIn(clause, section)

    def test_orchestration_block_merge_preserves_prose_and_strips_cleanly(self) -> None:
        # Failure means install/uninstall rewrites unrelated global agent
        # prose, appends a second managed block, or guesses at malformed markers.
        block = profile_compiler.render_orchestration_block(
            resolve_profile(self.base, preset=None)
        )
        existing = "# 我的全局规则\n\n始终使用中文。\n"
        merged = profile_compiler.merge_orchestration_md(existing, block)
        self.assertTrue(merged.startswith(existing))
        self.assertIn(profile_compiler.ORCHESTRATION_BEGIN, merged)
        self.assertIn(profile_compiler.ORCHESTRATION_END, merged)
        self.assertEqual(profile_compiler.merge_orchestration_md(merged, block), merged)
        self.assertEqual(profile_compiler.strip_orchestration_md(merged), existing)
        self.assertEqual(profile_compiler.merge_orchestration_md("", block), block)
        embedded = "before\n\n" + block + "\nafter\n"
        self.assertEqual(
            profile_compiler.merge_orchestration_md(embedded, block), embedded
        )
        self.assertEqual(
            profile_compiler.strip_orchestration_md(embedded), "before\n\nafter\n"
        )
        for malformed in (
            profile_compiler.ORCHESTRATION_BEGIN + "\n",
            profile_compiler.ORCHESTRATION_END + "\n",
            profile_compiler.ORCHESTRATION_END
            + "\n"
            + profile_compiler.ORCHESTRATION_BEGIN
            + "\n",
            block + block,
        ):
            with self.subTest(malformed=malformed[:40]):
                with self.assertRaises(ValueError):
                    profile_compiler.merge_orchestration_md(malformed, block)
                with self.assertRaises(ValueError):
                    profile_compiler.strip_orchestration_md(malformed)

    def test_orchestration_merge_migrates_one_legacy_section(self) -> None:
        # Failure means an upgrade keeps the pre-managed orchestration section
        # beside the managed block, so `,worker` updates one copy while the
        # stale priority (including trailing item 6 prose) survives unnoticed.
        block = profile_compiler.render_orchestration_block(
            resolve_profile(self.base, preset=None)
        )
        heading = profile_compiler.LEGACY_ORCHESTRATION_HEADING
        legacy = (
            "# 我的全局规则\n\n始终使用中文。\n\n"
            f"{heading}AGY > Claude Code）\n\n"
            "5. 旧的交互闭环说明。\n\n"
            "6. 旧版收尾说明必须被迁移掉。\n\n"
            "## 其他章节\n\n这一段必须保留。\n"
        )
        merged = profile_compiler.merge_orchestration_md(legacy, block)
        self.assertEqual(merged.count(profile_compiler.ORCHESTRATION_BEGIN), 1)
        self.assertEqual(merged.count(profile_compiler.ORCHESTRATION_END), 1)
        self.assertEqual(merged.count(heading), 1)
        self.assertNotIn("6. 旧版收尾说明", merged)
        self.assertIn("始终使用中文。", merged)
        self.assertIn("## 其他章节\n\n这一段必须保留。", merged)
        self.assertEqual(profile_compiler.merge_orchestration_md(merged, block), merged)
        self.assertEqual(
            profile_compiler.strip_orchestration_md(merged),
            "# 我的全局规则\n\n始终使用中文。\n\n## 其他章节\n\n这一段必须保留。\n",
        )

        duplicated = legacy + "\n" + f"{heading}Codex > Claude Code）\n旧规则二。\n"
        with self.assertRaises(ValueError):
            profile_compiler.merge_orchestration_md(duplicated, block)

        fenced = (
            "# 我的全局规则\n\n```markdown\n"
            f"{heading}AGY > Claude Code）\n```\n"
        )
        merged_fenced = profile_compiler.merge_orchestration_md(fenced, block)
        self.assertIn(f"```markdown\n{heading}AGY > Claude Code）\n```", merged_fenced)
        self.assertEqual(merged_fenced.count(profile_compiler.ORCHESTRATION_BEGIN), 1)

    def test_compiled_guidance_separates_synchronous_and_async_questions(self) -> None:
        # Failure means the guidance again conflates an in-turn synchronous
        # question tool call with ending the turn to await an external answer,
        # or the universal block stops being project-neutral or exceeds the
        # byte budget the installed GEMINI.md must respect.
        profile = resolve_profile(self.base, preset="recommended")
        universal = profile_compiler.render_pilot_section(
            resolve_user_profile(self.base, preset="recommended"), 4
        )
        self.assertEqual(
            universal, profile_compiler.render_pilot_section(profile, 4)
        )
        self.assertNotIn("alter", universal.lower())
        self.assertNotIn("seabass", universal.lower())
        for clause in (
            "提问未答",
            "，同步澄清直接调 `ask_question`（同一步不写标签，禁止停在悬空 `：`），异步`提问未答`输出 `scene=NONE`；",
            '异步提问未答、纯问答或结案回合均须以唯一 `<!-- pilot: {"scene": "NONE"} -->` 结尾',
        ):
            self.assertIn(clause, universal)

        bundle = compile_bundle(profile)
        plan_scene = bundle.scenes["01-plan-and-orchestrate.md"]
        self.assertIn(
            "同步提问直接调 `ask_question`（不写标签），异步待答输出 `scene=NONE`",
            plan_scene,
        )
        # Failure means diagnosis can skip design/review and trigger coding;
        # both universal and project guidance must preserve lightweight/heavyweight
        # pacing and the same authorization boundary at every stage.
        for scene in (plan_scene, profile_compiler.compile_bundle(
            resolve_user_profile(self.base, preset="recommended")
        ).scenes["01-plan-and-orchestrate.md"]):
            steps = [scene.index(f"**进度 {step}") for step in ("①", "②", "③")]
            self.assertEqual(steps, sorted(steps))
            for clause in (
                "按体量分级递进",
                "轻量级",
                "重量级",
                "严禁跳步合并",
                "严禁直接编排子工作区改代码",
                "产出详细的工程架构修复/收敛方案",
                "严禁未经方案 review 直接启动实施",
                "方案级最简架构 Review",
                "按已审定方案通过 Orca 编排子工作区推进实施",
                "进度 ① → ② → ③ 均按",
                "A 类及已确认边界内的 B 类 `gate=auto` 单步递进",
                "B 类方案/裁决未确认 `gate=pause`",
                "对方案做最简架构 review 后先停下等我确认再进入实施",
            ):
                self.assertIn(clause, scene)
            self.assertNotIn("跳过方案复审", scene)
            self.assertNotIn("进度 ①、② 默认 `gate=auto`", scene)
        self.assertIn("B 类方案/裁决未确认标 `gate=pause`", universal)
        self.assertIn("已确认边界内 `gate=auto` 单步递进", universal)
        self.assertIn("轻量局部修复定位后同轮完成方案与自审定稿，重量改动分步完成方案与复审", universal)
        self.assertIn("均不得跳过方案设计或方案复审", universal)
        self.assertLess(len(bundle.gemini_block.encode("utf-8")), 20000)

    def test_compiled_scenes_require_zero_based_design_and_whole_module_review(self) -> None:
        # Failure means the agent can miss the domain model or skip whole-module
        # reconciliation, including when a project supplies its own scene prose.
        for project in (None, PROJECT):
            with self.subTest(project=(project or {}).get("projectId")):
                profile = resolve_user_profile(self.base, preset="recommended", project=project)
                bundle = profile_compiler.compile_bundle(profile, project=project)
                plan = bundle.scenes["01-plan-and-orchestrate.md"]
                review = bundle.scenes["02-architecture-re-review.md"]
                self.assertEqual(review.count("## 场景判断与构造说明"), 1)
                self.assertEqual(review.count("复审范围与治本判断"), 1)
                self.assertIn("1. **复审范围与治本判断**", review)
                for clause in (
                    "从业务目标零基推导改动后最简领域模型",
                    "唯一 owner、核心实体与状态机",
                    "写入原子收敛、读取直接投影",
                    "权威实体生命周期或读投影",
                    "不得新增平行状态机或旁路流程表",
                    "消除冗余表、拆分状态机与跨表副作用",
                ):
                    self.assertIn(clause, plan)
                    self.assertIn(clause, bundle.gemini_block)
                steps = (
                    "① 显式重读起点文档（Anchor 0",
                    "② 盘点改动后受影响模块全貌（Whole-Module Reality",
                    "③ 从业务目标做零基对账",
                )
                offsets = [review.index(step) for step in steps]
                self.assertEqual(offsets, sorted(offsets))
                for clause in (
                    "最初审查报告、原始业务需求或初版架构设计",
                    "严禁仅看子计划、指标表或凭记忆",
                    "存活表/Schema、状态机、子包职责、触发器、读写主链",
                    "严禁只看本轮 diff",
                    "每张表、每个状态机和调用链是否最简",
                    "扩展另起旁路表/平行状态机",
                    "只合函数不合表",
                    "压代码排版凑数",
                    "判未达标并打回源头重构",
                    "三步复审通过且架构与质量问题清零后才可进入交付（含 `,2`）",
                ):
                    self.assertIn(clause, review)
                    self.assertIn(clause, bundle.gemini_block)
                if project is not None:
                    self.assertIn("Dev 反馈/线上报警等修复任务", review)

    def test_upgraded_four_scenes_and_pipeline_stage_contracts(self) -> None:
        # Failure means upgraded scene pacing, dynamic {{REVIEW_PRIORITY}}
        # injection, retired re_review_* keys, Stage 3->4 handoff, or Stage 4
        # exit checklist regressed or diverged from PIPELINE_STAGE_CONTRACTS.
        for strategy, entry in DEFAULT_SPECS["deliver_content"].items():
            with self.subTest(strategy=strategy):
                self.assertNotIn("re_review_alt", entry)
                self.assertNotIn("re_review_progress", entry)
                for field, value in entry.items():
                    self.assertNotIn("最后给我整体报告", value, f"{strategy}.{field}")
                    if field in {"guidance", "examples", "fallback"}:
                        self.assertIn("完成后汇报验证证据并转入收尾同步", value)

        custom_profile = resolve_user_profile(
            self.base,
            preset="recommended",
            overrides={"orchestration": {"review_agents": ["claude", "codex"]}},
        )
        bundle = profile_compiler.compile_bundle(custom_profile)
        plan = bundle.scenes["01-plan-and-orchestrate.md"]
        review = bundle.scenes["02-architecture-re-review.md"]
        delivery = bundle.scenes["03-deliver-and-verify.md"]
        closeout = bundle.scenes["04-closeout-and-sync.md"]
        for name, text in bundle.scenes.items():
            self.assertNotIn("{{", text, name)

        self.assertIn("非实施边界", plan)
        self.assertIn("纯研究", plan)
        self.assertIn("Claude Code > Codex", review)
        self.assertIn("未清零禁跳过审查直接合入", review)
        self.assertNotIn("合入 main 并发 dev，然后执行相关链路的定向 E2E", review)

        self.assertIn("发布 prod 前必须 `gate=pause`，人工确认一次", delivery)
        self.assertNotIn("告警/反馈通道除外", delivery)
        self.assertIn("强制交接", delivery)
        self.assertIn("严禁输出 `scene=NONE`，必须路由到 `closeout-and-sync`（`gate=auto`）", delivery)
        self.assertNotIn("最后给我整体报告", delivery)

        for clause in (
            "## 四项退出清单",
            "1. **文档与台账同步**",
            "2. **已授权结案与回执**",
            "3. **协作资源回收**",
            "worker-release",
            "worker-list --terminal-state reclaimable",
            "session-owned",
            "4. **最终报告与退出**",
            "最终整体报告",
            '<!-- pilot: {"scene": "NONE"} -->',
        ):
            self.assertIn(clause, closeout)

        self.assertIn("轻量单模块修复", PIPELINE_STAGE_CONTRACTS["plan-and-orchestrate"]["deliverable"])
        self.assertIn("独立架构审查", PIPELINE_STAGE_CONTRACTS["architecture-re-review"]["quality_bar"])
        self.assertIn("closeout-and-sync", PIPELINE_STAGE_CONTRACTS["deliver-and-verify"]["quality_bar"])
        self.assertIn("四项退出清单", PIPELINE_STAGE_CONTRACTS["closeout-and-sync"]["deliverable"])

    def test_first_principles_pre_gate_and_dual_anchor_review_contracts(self) -> None:
        # Failure means planning or post-implementation review stopped
        # enforcing goals/non-goals, scoped repeat-fix A/B routing,
        # structural-simplicity blocking, positive Tech Lead autonomy vs
        # user-decision boundaries, project neutrality, or byte budgets.
        profile = resolve_user_profile(self.base, preset="recommended")
        bundle = profile_compiler.compile_bundle(profile)
        pilot_section = profile_compiler.render_pilot_section(profile, 4)
        orch_section = profile_compiler.render_orchestration_section(profile)
        plan = bundle.scenes["01-plan-and-orchestrate.md"]
        review = bundle.scenes["02-architecture-re-review.md"]
        closeout = bundle.scenes["04-closeout-and-sync.md"]
        plan_meta, _ = profile_compiler.split_frontmatter(plan)
        review_meta, _ = profile_compiler.split_frontmatter(review)

        for marker in ("alter-service", "seabass", "peq."):
            self.assertNotIn(marker, bundle.gemini_block.lower())
        for scene_text in (plan, review, closeout):
            self.assertNotIn("dealer", scene_text.lower())

        for phrase in (
            "产品/业务目标与架构规则真源",
            "≥2 次",
            "旧范式失效",
            "当前模块与授权内直接根治按 A 类收敛",
            "需跨边界重构或产品取舍升 B 类",
            "故障/反馈/告警需突破授权做跨边界重构或涉「止血 vs 范式根治」排期/产品取舍，升 B 类",
        ):
            self.assertIn(phrase, pilot_section)
        for retired_phrase in (
            "复发（≥2 次）或旧范式失效升 B 类",
            "最小止血 vs 范式根治",
        ):
            self.assertNotIn(retired_phrase, pilot_section)

        for phrase in (
            "第一性原理前置门",
            "目标/非目标与架构真源",
            "半年后模型能稳定处理则删",
            "先质疑前提与可删存量或照搬旧范式",
            "反向证伪尝试删减新增实体/状态机/适配层/配置",
            "锁定架构不变量、绑定硬门禁、外部契约与退场目标",
            "无实测依据的次级优化",
            "核对目标/非目标与复发史",
            "审视需求形态与旧范式",
            "先质疑前提与可删存量或照搬旧范式，再反向证伪并尝试删减新增复杂度",
            "直接编排子工作区实施",
            "≤25 生产文件/Wave",
            "Pattern-Wide Sweep",
            "失败反例回归单测",
        ):
            self.assertIn(phrase, plan)
        for retired_phrase in (
            "冻结蓝图与预算",
            "止血/范式取舍调",
            "复发定止血或替换",
            "反复修补先确认止血或根治",
        ):
            self.assertNotIn(retired_phrase, plan)
        self.assertLess(
            plan.index("先质疑前提与可删存量或照搬旧范式"),
            plan.index("反向证伪尝试删减新增实体/状态机/适配层/配置"),
        )
        self.assertIn("第一性原理", str(plan_meta["fallback_prompt"]))
        self.assertIn("可删存量或照搬旧范式", str(plan_meta["fallback_prompt"]))
        self.assertIn("复发问题授权内直接根治、跨边界取舍升 B 类", str(plan_meta["fallback_prompt"]))
        self.assertIn("确保达到设计目标、最简架构设计要求、工程质量要求", str(plan_meta["fallback_prompt"]))

        for phrase in (
            "产品目标/非目标及架构简化真源",
            "对照 Anchor 0 架构不变量、绑定硬门禁、退场目标与 `main`（拒绝未经授权的架构降级、退场取消或放宽硬门禁）",
            "超绑定预算、过度设计与冗余过渡适配层",
            "适配层超过核心底座",
            "复制旧协议模拟/重复投影",
            "无合同预支列/枚举/状态机",
            "禁在 `worker_done` 唤醒未经双锚点三步复审与独立审查直接放行合入",
            "同回合直发并 `scene=NONE` 挂起",
            "非重量级仅在启用 `the-guard` 且引擎满足 `Codex > Claude Code > AGY` 时以 `guard review` 代独立审查并复用 `GO` 回执",
            "否则按 `Codex > Claude Code > AGY` 独立审查",
            "禁无回执同引擎双审",
            "整改轮默认增量禁用 `--force`",
            "先审范式/可删减面再审细节",
            "双锚点（目标/非目标+Anchor 0）",
        ):
            self.assertIn(phrase, review)
        for retired_phrase in (
            "须路由独立 `architecture-re-review`",
            "预算放宽",
            "代码/过渡适配层超预算",
        ):
            self.assertNotIn(retired_phrase, review)
        self.assertIn("双锚点", str(review_meta["fallback_prompt"]))
        self.assertIn("确保达到最简架构与工程质量要求", str(review_meta["fallback_prompt"]))

        for phrase in (
            "主会话守住架构不变量、绑定硬门禁、外部契约与退场目标",
            "自主裁决实施/复审工程调整（修补审查缺陷、代码级约束、非门禁文件与体量微调）",
            "涉产品取舍、架构降级（新增表/状态机/双轨、取消退役项）、放宽硬门禁或外部/安全边界变更时，调 `ask_question` 请用户拍板",
            "architecture-re-review",
            "禁未经复审与独立审查直接放行合入",
            "确定性 `gate=auto` 派发",
            "同回合直发并 `scene=NONE` 挂起",
            "非重量级仅在启用 `the-guard` 且引擎满足 `Codex > Claude Code > AGY` 时以 `guard review` 代独立审查并复用 `GO` 回执",
            "否则按 `Codex > Claude Code > AGY` 独立审查",
            "整改轮默认增量禁用 `--force`",
            "先审范式与可删减面",
            "（文档/方案阶段在当前主会话内完成，不拉起单独审查子会话）",
        ):
            self.assertIn(phrase, orch_section)
        for retired_phrase in (
            "严禁主/子会话擅自改写已审定蓝图或调松门禁指标",
            "遇到新的物理约束，须由主会话调",
            "过渡适配层未超预算或复制旧协议模拟",
            "重量与故障/协作修复须路由独立复审回合",
        ):
            self.assertNotIn(retired_phrase, orch_section)

        # Verify orchestration-only blocks (e.g., ~/.claude/CLAUDE.md) keep the
        # enabled-the-guard and matching review_agents qualification even when
        # the scene text is omitted and review_agents differs from Codex.
        claude_review_profile = resolve_user_profile(
            self.base,
            preset="recommended",
            overrides={"orchestration": {"review_agents": ["claude"]}},
        )
        orch_only_block = profile_compiler.render_orchestration_block(claude_review_profile)
        self.assertIn(
            "非重量级仅在启用 `the-guard` 且引擎满足 `Claude Code` 时以 `guard review` 代独立审查并复用 `GO` 回执，否则按 `Claude Code` 独立审查",
            orch_only_block,
        )

        # Verify delivery and closeout consistently distinguish waiting on an
        # in-flight worker (scene=NONE permitted) from completed delivery with
        # remaining closeout obligations (scene=NONE forbidden).
        delivery = bundle.scenes["03-deliver-and-verify.md"]
        self.assertIn("`worker_done` 唤醒直派 worker 落地并 `scene=NONE` 挂起待返回", delivery)
        self.assertIn("交付完成且无在途 worker 等待时", delivery)
        self.assertIn("（且无在途 worker 待唤醒）", closeout)
        self.assertIn("可删存量或照搬旧范式", PIPELINE_STAGE_CONTRACTS["plan-and-orchestrate"]["deliverable"])
        self.assertIn("≤25 个生产文件/Wave", PIPELINE_STAGE_CONTRACTS["plan-and-orchestrate"]["deliverable"])
        self.assertIn("Pattern-Wide Sweep", PIPELINE_STAGE_CONTRACTS["plan-and-orchestrate"]["deliverable"])
        self.assertIn("同回合直发并 scene=NONE 挂起", PIPELINE_STAGE_CONTRACTS["architecture-re-review"]["quality_bar"])
        self.assertIn("非重量级仅在启用 the-guard 且引擎满足 review_agents 优先级时直接以 guard review 作独立审查主体并复用 GO 回执，否则仍按 review_agents 独立审查", PIPELINE_STAGE_CONTRACTS["architecture-re-review"]["quality_bar"])
        self.assertIn("整改轮默认增量禁用 --force", PIPELINE_STAGE_CONTRACTS["architecture-re-review"]["quality_bar"])
        self.assertIn("worker_done 唤醒回合可直接通知 worker 落地并 scene=NONE 挂起等待返回", PIPELINE_STAGE_CONTRACTS["deliver-and-verify"]["quality_bar"])
        self.assertIn("交付完成且无在途 worker 等待时", PIPELINE_STAGE_CONTRACTS["deliver-and-verify"]["quality_bar"])
        self.assertIn("等待已派发 worker 唤醒期间仍用 scene=NONE", PIPELINE_STAGE_CONTRACTS["closeout-and-sync"]["quality_bar"])

        for phrase in (
            "第一性原理收口判读",
            "禁以「本轮未引入补丁」替代",
            "跳出本轮改动",
            "反复修补",
            "语义过载",
            "可整块退役旧机制",
            '<!-- pilot: {"scene": "NONE"} -->',
            "`,loop`",
            '"loop":"next"',
            '"scene":"NONE","loop":"done"',
            "明确范式债务",
            "`plan-and-orchestrate`（`gate=pause`）",
        ):
            self.assertIn(phrase, closeout)
        self.assertIn("第一性原理收口判读", PIPELINE_STAGE_CONTRACTS["closeout-and-sync"]["deliverable"])
        for phrase in (
            "禁以「本轮未引入补丁」替代",
            "跳出本轮改动",
            "反复修补",
            "语义过载",
            "可整块退役旧机制",
            "明确范式债务",
            "plan-and-orchestrate（gate=pause）",
        ):
            self.assertIn(phrase, PIPELINE_STAGE_CONTRACTS["closeout-and-sync"]["quality_bar"])
        self.assertIn("反证式收口判读", PIPELINE_STAGE_CONTRACTS["closeout-and-sync"]["simplicity_rule"])
        self.assertIn("「本轮未引入补丁」", PIPELINE_STAGE_CONTRACTS["closeout-and-sync"]["simplicity_rule"])
        for contract in (
            PIPELINE_STAGE_CONTRACTS["plan-and-orchestrate"],
            PIPELINE_STAGE_CONTRACTS["closeout-and-sync"],
        ):
            for field_value in contract.values():
                self.assertNotIn("dealer", field_value.lower())

        self.assertLessEqual(len(bundle.gemini_block.encode("utf-8")), 17_900)
        both_profile = resolve_user_profile(
            self.base,
            preset="recommended",
            overrides={
                "orchestration": {"coordinator_agent": "both"},
                "scenes": {
                    "guardrails": [
                        "若当前仓库在 CLAUDE.md / AGENTS.md 声明了前端设计审查或 UI E2E 门禁，则触及前端改动时须在方案收敛、实施复审与交付验证阶段按仓库契约一并闭环"
                    ]
                },
            },
        )
        both_bundle = profile_compiler.compile_bundle(both_profile)
        self.assertEqual(both_bundle.gemini_block.count("## 自定义质量底线"), 1)
        self.assertLessEqual(len(both_bundle.gemini_block.encode("utf-8")), 18_700)
        codex_both = profile_compiler.merge_codex_agents_md("", both_bundle.gemini_block)
        self.assertEqual(codex_both.count("## 自定义质量底线"), 1)
        self.assertLessEqual(len(codex_both.encode("utf-8")), 19_400)
        # Pre-Mortem regression: Codex host output must adapt every question
        # tool mention in both orchestration and Turn Pilot sections with zero
        # literal `ask_question` leaks.
        self.assertNotIn("ask_question", codex_both)
        self.assertIn(
            "调 `request_user_input` / `request_user_input_async` 请用户拍板",
            codex_both,
        )
        self.assertIn(
            "同步澄清直接调 `request_user_input` / `request_user_input_async`",
            codex_both,
        )
        self.assertLess(
            codex_both.index("Codex 异步选单保活"),
            codex_both.index("## 自定义质量底线"),
        )

    def test_parallel_orchestration_pipeline_and_tiered_model_contracts(self) -> None:
        # Failure means compiled guidance drops parallel read-only diagnosis
        # probes, Contract-First cross-module parallel worktrees, Pre-Mortem
        # regression test requirements, pipeline overlap, or tiered model
        # selection, leaks project-specific names, or gets corrupted by `,worker`.
        profile = resolve_user_profile(self.base, preset="recommended")
        bundle = profile_compiler.compile_bundle(profile)
        orch_section = profile_compiler.render_orchestration_section(profile)
        plan = bundle.scenes["01-plan-and-orchestrate.md"]
        delivery = bundle.scenes["03-deliver-and-verify.md"]

        for forbidden in ("alter-service", "mora-darkroom", "seabass", "peq."):
            self.assertNotIn(forbidden, bundle.gemini_block.lower())
            for contract in PIPELINE_STAGE_CONTRACTS.values():
                for field_value in contract.values():
                    self.assertNotIn(forbidden, field_value.lower())

        # 1. Cross-module parallel read-only diagnosis probes (evidence-only acceptance).
        for phrase in (
            "纯文档/只读/跨模块探针用 `--setup skip`",
            "跨模块/复杂定位并发派 2–4 个只读探针（按证据面切片，只交取证结论不改代码/单测，禁单线程串行翻 30+ 文件）",
        ):
            self.assertIn(phrase, orch_section)
            self.assertIn(phrase, bundle.gemini_block)
        self.assertIn("跨模块定位并发派 2–4 只读探针", plan)
        self.assertIn("`--setup skip` 按证据面切片、只取证不改代码，禁串行翻 30+ 文件", plan)
        self.assertIn(
            "跨模块/复杂定位并发派发 2–4 个只读探针（--setup skip，按证据面切片，只交取证结论不改代码/单测",
            PIPELINE_STAGE_CONTRACTS["plan-and-orchestrate"]["deliverable"],
        )

        # 2. Contract-First cross-module parallel implementation.
        for phrase in (
            "跨服务/跨端大特性先落 ≤10 文件共享契约/Schema PR 至 `main`",
            "基于新 `origin/main` 并行拉起 2–4 个隔离 `new-child` 按模块实施（每片 ≤25 生产文件）",
        ):
            self.assertIn(phrase, orch_section)
            self.assertIn(phrase, bundle.gemini_block)
        self.assertIn("跨服务/跨端先落 ≤10 文件契约 PR 至 `main`", plan)
        self.assertIn("并行拉 2–4 `new-child` 按模块实施", plan)
        self.assertIn(
            "≤10 文件共享契约/Schema PR 至 main",
            PIPELINE_STAGE_CONTRACTS["plan-and-orchestrate"]["deliverable"],
        )

        # 3. Pre-Mortem regression test counterexamples (scoped to implementation/rework) + pipeline overlap.
        for phrase in (
            "实施/整改 Spec 附 3–5 条并发/幂等/失败/边界必过反例（Pre-Mortem，写进回归单测才算完工）",
            "重型构建/集成测试可与只读 `guard review` 并行",
            "Wave 1 合入 `main` 进部署/E2E 时，立即基于新 `main` SHA 拉起 Wave 2",
        ):
            self.assertIn(phrase, orch_section)
            self.assertIn(phrase, bundle.gemini_block)
        self.assertIn("实施/整改 Spec 附 3–5 条 Pre-Mortem 必过反例写进单测", plan)
        self.assertIn("重型构建/集成测试可与只读 `guard review` 并行", delivery)
        self.assertIn("Wave 1 合入 `main` 进部署/E2E 时立即基于新 `main` 拉起 Wave 2", delivery)
        self.assertIn(
            "实施/整改派工 Spec 必附 3–5 条关键并发/幂等/失败/边界必过反例（Pre-Mortem）写进回归单测才算完工",
            PIPELINE_STAGE_CONTRACTS["plan-and-orchestrate"]["deliverable"],
        )
        self.assertIn(
            "重型构建/集成测试可与只读 guard review 并行",
            PIPELINE_STAGE_CONTRACTS["deliver-and-verify"]["quality_bar"],
        )
        self.assertIn(
            "拉起 Wave 2 实施（流水线重叠）",
            PIPELINE_STAGE_CONTRACTS["deliver-and-verify"]["quality_bar"],
        )

        # 4. Complexity-tiered model selection (and `,worker` hot-switch safety).
        tiered_clause = (
            "按复杂度自主选档：复杂架构与并发状态机用默认主力档，"
            "探针/文档/观测/机械补测切已配快模型档（未配沿用默认档）或脚本。"
        )
        self.assertIn(tiered_clause, orch_section)
        self.assertIn(tiered_clause, bundle.gemini_block)

        orch_block = profile_compiler.render_orchestration_block(profile)
        switched_profile = resolve_user_profile(
            self.base,
            preset="recommended",
            overrides={
                "orchestration": {
                    "worker_agents": ["agy", "codex"],
                    "worker_models": {
                        "agy": {
                            "model": "gemini-4-neon-high",
                            "fast": {"model": "gemini-helium-high"},
                        },
                        "codex": {
                            "fast": {"model": "gpt-6.2-sol", "effort": "medium"},
                        },
                    },
                }
            },
        )
        switched = runtime.update_orchestration_guidance(
            orch_block,
            ["agy", "codex"],
            switched_profile["orchestration"]["worker_models"],
        )
        self.assertEqual(
            switched,
            profile_compiler.render_orchestration_block(switched_profile),
        )
        self.assertIn(tiered_clause, switched)

    def test_compiled_byte_budget_across_presets_and_strategies(self) -> None:
        # Failure means generated instructions exceed the reserved GEMINI.md
        # budget once two guardrails and optional feedback guidance are present.
        for project, limit in ((None, 18_200), (PROJECT, 19_600 - 1)):
            for preset in DEFAULT_SPECS["presets"]:
                for strategy in DELIVER_STRATEGIES:
                    for feedback in (False, True):
                        with self.subTest(
                            project=(project or {}).get("projectId"), preset=preset,
                            strategy=strategy, feedback=feedback,
                        ):
                            profile = resolve_user_profile(
                                self.base, preset=preset, project=project,
                                overrides={"scenes": {
                                    "deliver_strategy": strategy,
                                    "enable_feedback_email": feedback,
                                    "guardrails": ["必须补测试", "不得新增账本"],
                                }},
                            )
                            bundle = profile_compiler.compile_bundle(profile, project=project)
                            self.assertLessEqual(len(bundle.gemini_block.encode("utf-8")), limit)

        # Three executors all configured with default + fast tiers must stay <= 18,200B.
        three_tier_profile = resolve_user_profile(
            self.base,
            preset="recommended",
            overrides={
                "orchestration": {
                    "worker_agents": ["agy", "codex", "claude"],
                    "worker_models": {
                        "agy": {
                            "model": "gemini-4-neon-high",
                            "fast": {"model": "gemini-helium-high"},
                        },
                        "codex": {
                            "model": "gpt-6.2-sol",
                            "effort": "medium",
                            "fast": {"model": "gpt-6.2-mini", "effort": "low"},
                        },
                        "claude": {
                            "model": "claude-opus-4-6",
                            "fast": {"model": "claude-haiku-4-5"},
                        },
                    },
                }
            },
        )
        three_tier_bundle = profile_compiler.compile_bundle(three_tier_profile)
        self.assertLessEqual(len(three_tier_bundle.gemini_block.encode("utf-8")), 18_200)
        for forbidden in ("alter-service", "mora-darkroom", "peq."):
            self.assertNotIn(forbidden, three_tier_bundle.gemini_block.lower())

    def test_gemini_merge_is_non_destructive_and_idempotent(self) -> None:
        block = compile_bundle(
            resolve_profile(self.base)
        ).gemini_block
        existing = "# 我的规则\n\n这一段必须保留。\n"
        merged = profile_compiler.merge_gemini_md(existing, block)
        self.assertIn("这一段必须保留。", merged)
        self.assertIn(block, merged)
        self.assertEqual(profile_compiler.merge_gemini_md(merged, block), merged)
        stripped = profile_compiler.strip_gemini_md(merged)
        self.assertIn("这一段必须保留。", stripped)
        self.assertNotIn(profile_compiler.GEMINI_BEGIN, stripped)
        self.assertEqual(profile_compiler.strip_gemini_md(""), "")
        with self.assertRaises(ValueError):
            profile_compiler.merge_gemini_md(merged + merged, block)

    def test_gemini_merge_rejects_scene_markers_outside_the_managed_block(self) -> None:
        # Failure means a legacy manual scenes segment survives next to ours,
        # growing GEMINI.md past the CLI limit and breaking `runtime.py sync`.
        block = compile_bundle(
            resolve_profile(self.base)
        ).gemini_block
        self.assertIn(profile_compiler.SCENES_BEGIN, block)
        merged = profile_compiler.merge_gemini_md("# 用户规则\n", block)
        self.assertEqual(profile_compiler.merge_gemini_md(merged, block), merged)

        legacy = (
            "# 用户规则\n\n旧手工场景段：\n\n"
            f"{profile_compiler.SCENES_BEGIN}\n旧场景\n{profile_compiler.SCENES_END}\n"
        )
        for case, existing in (
            ("fresh", legacy),
            ("already-installed", merged + "\n" + legacy),
        ):
            with self.subTest(case=case):
                with self.assertRaises(ValueError) as caught:
                    profile_compiler.merge_gemini_md(existing, block)
                self.assertIn("未托管的场景标记", str(caught.exception))

    def test_hooks_merge_preserves_other_groups_and_strip_removes_only_ours(self) -> None:
        """Compiler emits 5 events with anchored picker matchers and preserves external groups.

        Failure means interactive picker hooks drift out of hooks.json, match
        non-picker async tools such as request_user_input_async, or clobber
        coexisting hook groups like orca-status.
        """
        existing = {"orca-status": {"Stop": [{"type": "command", "command": "true"}]}}
        merged = profile_compiler.merge_hooks_json(existing, "/tmp/engine/runtime.py")
        self.assertEqual(merged["orca-status"], existing["orca-status"])
        group = merged["the-pilot"]
        self.assertEqual(
            set(group),
            {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"},
        )
        self.assertEqual(
            runtime.INTERACTIVE_PICKER_TOOLS,
            frozenset(
                {
                    "ask_question",
                    "AskUserQuestion",
                    "request_user_input",
                    "ask_permission",
                    "ask_custom_permission",
                }
            ),
        )
        self.assertEqual(
            runtime.INTERACTIVE_PICKER_HOOK_MATCHER,
            "^(AskUserQuestion|ask_custom_permission|ask_permission|ask_question|request_user_input)$",
        )
        for tool in runtime.INTERACTIVE_PICKER_TOOLS:
            self.assertIsNotNone(re.search(runtime.INTERACTIVE_PICKER_HOOK_MATCHER, tool))
        for non_picker in ("request_user_input_async", "run_command", "ask_question_v2", "my_ask_question"):
            self.assertIsNone(re.search(runtime.INTERACTIVE_PICKER_HOOK_MATCHER, non_picker))
        for event in ("SessionStart", "PreInvocation", "Stop"):
            self.assertEqual(group[event][0]["timeout"], 10)
            self.assertIn("/tmp/engine/runtime.py", group[event][0]["command"])
            self.assertIn(f"--event {event}", group[event][0]["command"])
        for event in ("PreToolUse", "PostToolUse"):
            self.assertEqual(len(group[event]), 1)
            entry = group[event][0]
            self.assertEqual(entry["matcher"], runtime.INTERACTIVE_PICKER_HOOK_MATCHER)
            self.assertEqual(len(entry["hooks"]), 1)
            self.assertEqual(entry["hooks"][0]["type"], "command")
            self.assertEqual(entry["hooks"][0]["timeout"], 10)
            self.assertIn("/tmp/engine/runtime.py", entry["hooks"][0]["command"])
            self.assertIn(f"--event {event}", entry["hooks"][0]["command"])
        stripped = profile_compiler.strip_hooks_json(merged)
        self.assertEqual(stripped, existing)

    def test_compile_produces_only_managed_shortcut_config(self) -> None:
        profile = resolve_profile(self.base)
        bundle = compile_bundle(profile)
        self.assertEqual(set(bundle.config_json), {"entry_shortcuts", "comma_commands"})

    def test_validation_rejects_unknown_fields_and_reserved_aliases(self) -> None:
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base, overrides={"pilot": {"mode": "bogus"}}
            )
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base, overrides={"pilot": {"unknown": 1}}
            )
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base, overrides={"shortcuts": {"custom_comma": {"mode": "x"}}}
            )
        for reserved in ("pilot", "autopilot"):
            with self.assertRaises(profile_compiler.ProfileError):
                resolve_profile(
                    self.base,
                    overrides={"shortcuts": {"custom_entry": {reserved: "x"}}},
                )
            with self.assertRaises(profile_compiler.ProfileError):
                resolve_profile(
                    self.base,
                    overrides={
                        "shortcuts": {"custom_comma": {reserved: {"template": "x"}}}
                    },
                )
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base,
                overrides={
                    "shortcuts": {
                        "custom_comma": {
                            "ts": {"template": "x", "aliases": [",t1"]},
                            "t1": {"template": "y"},
                        }
                    }
                },
            )
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base,
                overrides={"shortcuts": {"template_overrides": {"missing": "x"}}},
            )

        # Shortcut identities are ASCII tokens, not Unicode lookalikes or lines.
        for key in ("Ａbc", "a.b", "a\nb", "9entry"):
            with self.assertRaises(profile_compiler.ProfileError):
                resolve_profile(self.base, overrides={"shortcuts": {"custom_entry": {key: "x"}}})
        for alias in (",é", ",a.b", ",a\nb", ",-bad"):
            with self.assertRaises(profile_compiler.ProfileError):
                resolve_profile(self.base, overrides={"shortcuts": {"custom_comma": {"ok": {"template": "x", "aliases": [alias]}}}})

    def test_command_identity_collisions_and_reserved_entry_are_rejected(self) -> None:
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base,
                overrides={
                    "shortcuts": {
                        "custom_entry": {"a-b": "x", "a_b": "y"},
                    }
                },
            )
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base,
                overrides={"shortcuts": {"custom_entry": {"mode": "x"}}},
            )
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base,
                overrides={
                    "shortcuts": {
                        "custom_comma": {"a-b": "x", "a_b": "y"},
                    }
                },
            )

    def test_override_additional_alias_is_canonicalized(self) -> None:
        profile = resolve_profile(
            self.base,
            overrides={
                "shortcuts": {
                    "custom_comma": {
                        "ts": {
                            "template": "默认测试模板",
                            "aliases": [",t1"],
                        }
                    },
                    "template_overrides": {",t1": "别名覆盖"},
                }
            },
        )
        self.assertEqual(
            profile["shortcuts"]["template_overrides"], {"ts": "别名覆盖"}
        )
        bundle = compile_bundle(profile)
        command = next(
            item
            for item in bundle.config_json["comma_commands"].values()
            if ",ts" in item["aliases"]
        )
        self.assertEqual(command["template"], "别名覆盖")
        self.assertEqual(command["aliases"], [",ts", ",t1"])
        with self.assertRaises(profile_compiler.ProfileError):
            resolve_profile(
                self.base,
                overrides={
                    "shortcuts": {
                        "custom_comma": {
                            "ts": {
                                "template": "默认测试模板",
                                "aliases": [",t1"],
                            }
                        },
                        "template_overrides": {",ts": "一", ",t1": "二"},
                    }
                },
            )

    def test_hook_command_shell_quotes_engine_path(self) -> None:
        engine = '/tmp/engine $(touch nope) "quoted"/runtime.py'
        merged = profile_compiler.merge_hooks_json({}, engine)
        expected_path = Path(engine).expanduser().resolve()
        for event in ("SessionStart", "PreInvocation", "Stop"):
            command = merged["the-pilot"][event][0]["command"]
            parts = shlex.split(command)
            self.assertEqual(parts[0], "python3")
            self.assertEqual(Path(parts[1]), expected_path)
            self.assertIn(f"--event {event}", command)
        for event in ("PreToolUse", "PostToolUse"):
            command = merged["the-pilot"][event][0]["hooks"][0]["command"]
            parts = shlex.split(command)
            self.assertEqual(parts[0], "python3")
            self.assertEqual(Path(parts[1]), expected_path)
            self.assertIn(f"--event {event}", command)


class SetupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.gemini = self.root / "gemini"
        fake_orca(self.root)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def seed_user_files(self, gemini: Path | None = None) -> None:
        config_dir = (gemini or self.gemini) / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "GEMINI.md").write_text(
            "# 用户规则\n\n保留这一段。\n", encoding="utf-8"
        )
        write_json(
            config_dir / "hooks.json",
            {"orca-status": {"Stop": [{"type": "command", "command": "true"}]}},
        )

    def seed_legacy_install(self, gemini: Path, *, unmanaged: bool = False) -> Path:
        """Create a populated pre-migration ``config/autopilot`` install."""
        self.seed_user_files(gemini)
        legacy_dir = gemini / "config" / "autopilot"
        (legacy_dir / "state").mkdir(parents=True)
        (legacy_dir / "scenes").mkdir(parents=True)
        (legacy_dir / "__pycache__").mkdir()
        profile = load_default_profile()
        profile["schema"] = "orca-autopilot-profile/v1"
        profile["autopilot"] = profile.pop("pilot")
        profile["orchestration"]["worker_agents"] = ["codex"]
        profile["autopilot"]["mode"] = "confirm"
        profile["autopilot"]["max_consecutive_auto_turns"] = 5
        write_json(legacy_dir / "profile.json", profile)
        write_json(legacy_dir / "config.json", {"entry_shortcuts": {}})
        write_json(legacy_dir / "project.json", PROJECT)
        (legacy_dir / "autopilot.py").write_text("# legacy engine\n", encoding="utf-8")
        (legacy_dir / ".autopilot.lock").write_text("", encoding="utf-8")
        (legacy_dir / "__pycache__" / "autopilot.cpython-311.pyc").write_text("old", encoding="utf-8")
        (legacy_dir / "state" / "autopilot.log").write_text(
            '{"event": "legacy_log"}\n', encoding="utf-8"
        )
        (legacy_dir / "state" / "session-abc.json").write_text(
            '{"conversation_id": "legacy"}\n', encoding="utf-8"
        )
        (legacy_dir / "state" / "session-abc.lock").write_text("", encoding="utf-8")
        (legacy_dir / "scenes" / "01-plan-and-orchestrate.md").write_text(
            "---\nname: plan-and-orchestrate\n---\nlegacy\n", encoding="utf-8"
        )
        (legacy_dir / "scenes" / "05-custom.md").write_text(
            "---\nname: custom\n---\nkeep custom\n", encoding="utf-8"
        )
        gemini_md = gemini / GEMINI_REL
        gemini_md.write_text(
            gemini_md.read_text(encoding="utf-8")
            + "\n"
            + profile_compiler.LEGACY_GEMINI_BEGIN
            + "\n## 个人研发状态机与 Turn Autopilot 规范\n\n旧指引\n\n"
            + profile_compiler.LEGACY_SCENES_BEGIN
            + "\n旧场景\n"
            + profile_compiler.LEGACY_SCENES_END
            + "\n"
            + profile_compiler.LEGACY_GEMINI_END
            + "\n",
            encoding="utf-8",
        )
        hooks_path = gemini / HOOKS_REL
        hooks = read_json(hooks_path)
        hooks["orca-agy-autopilot"] = {
            "Stop": [{"type": "command", "command": "python3 old/autopilot.py hook --event Stop"}]
        }
        write_json(hooks_path, hooks)
        if unmanaged:
            (legacy_dir / "notes.txt").write_text("keep", encoding="utf-8")
        return legacy_dir

    def test_apply_installs_every_artifact_and_preserves_user_files(self) -> None:
        self.seed_user_files()
        result = apply_profile(self.root, self.gemini, "--preset", "recommended")
        self.assertEqual(result["preset"], "recommended")
        engine = self.gemini / ENGINE_REL
        self.assertTrue(engine.is_file())
        self.assertEqual(engine.stat().st_mode & 0o777, 0o755)
        self.assertEqual(len(list((self.gemini / SCENES_REL).glob("*.md"))), 4)
        profile = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(profile["pilot"]["mode"], "gate")
        config = read_json(self.gemini / CONFIG_REL)
        self.assertEqual(
            set(config), {"entry_shortcuts", "comma_commands"}
        )
        gemini_text = (self.gemini / GEMINI_REL).read_text(encoding="utf-8")
        self.assertIn("保留这一段。", gemini_text)
        self.assertIn(profile_compiler.GEMINI_BEGIN, gemini_text)
        hooks = read_json(self.gemini / HOOKS_REL)
        self.assertIn("orca-status", hooks)
        self.assertIn("the-pilot", hooks)
        self.assertIn(str(engine), hooks["the-pilot"]["Stop"][0]["command"])

        status = run_setup(self.root, self.gemini, "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        report = json.loads(status.stdout)
        self.assertTrue(report["installed"])
        self.assertEqual(report["drift"], [])
        self.assertTrue(report["engine"]["up_to_date"])

    def test_apply_custom_profile_writes_selected_options(self) -> None:
        pilot_dir = self.gemini / "config" / "the-pilot"
        pilot_dir.mkdir(parents=True, exist_ok=True)
        write_json(
            pilot_dir / "config.json",
            {"extra": 1},
        )
        custom = json.dumps(
            {
                "orchestration": {
                    "worker_agents": ["codex"],
                    "review_agents": ["agy", "codex"],
                }
            },
            ensure_ascii=False,
        )
        apply_profile(
            self.root,
            self.gemini,
            "--profile",
            custom,
            "--mode",
            "confirm",
            "--max-turns",
            "5",
            "--scenes",
            "plan-and-orchestrate",
            "--entry-shortcuts",
            "r",
            "--deliver-strategy",
            "local_verify_only",
            "--no-feedback-email",
        )
        profile = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(profile["orchestration"]["worker_agents"], ["codex"])
        self.assertEqual(profile["orchestration"]["review_agents"], ["agy", "codex"])
        self.assertEqual(profile["pilot"]["mode"], "confirm")
        self.assertEqual(profile["pilot"]["max_consecutive_auto_turns"], 5)
        self.assertEqual(profile["scenes"]["enabled_scenes"], ["plan-and-orchestrate"])
        self.assertEqual(
            sorted(path.name for path in (self.gemini / SCENES_REL).glob("*.md")),
            ["01-plan-and-orchestrate.md"],
        )
        config = read_json(self.gemini / CONFIG_REL)
        self.assertNotIn("extra", config)
        self.assertEqual(sorted(config["entry_shortcuts"]), ["r"])

    def test_upgrade_reuses_the_installed_profile(self) -> None:
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        profile_path = self.gemini / PROFILE_REL
        profile = read_json(profile_path)
        profile["orchestration"]["worker_agents"] = ["codex"]
        profile["pilot"]["mode"] = "confirm"
        write_json(profile_path, profile)
        engine_before = (self.gemini / ENGINE_REL).read_bytes()

        apply_profile(self.root, self.gemini, "--upgrade")
        upgraded = read_json(profile_path)
        self.assertEqual(upgraded["orchestration"]["worker_agents"], ["codex"])
        self.assertEqual(upgraded["pilot"]["mode"], "confirm")
        self.assertEqual((self.gemini / ENGINE_REL).read_bytes(), engine_before)

        conflict = run_setup(
            self.root, self.gemini, "apply", "--upgrade", "--profile", "{}"
        )
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("--upgrade", conflict.stderr)

        preset_conflict = run_setup(
            self.root, self.gemini, "apply", "--upgrade", "--preset", "conservative"
        )
        self.assertEqual(preset_conflict.returncode, 2)
        self.assertIn("--upgrade", preset_conflict.stderr)
        unchanged = read_json(profile_path)
        self.assertEqual(unchanged["orchestration"]["worker_agents"], ["codex"])
        self.assertEqual(unchanged["pilot"]["mode"], "confirm")

    def test_upgrade_without_installed_profile_fails(self) -> None:
        result = run_setup(self.root, self.gemini, "apply", "--upgrade")
        self.assertEqual(result.returncode, 2)
        self.assertIn("profile.json", result.stderr)
        self.assertFalse((self.gemini / ENGINE_REL).is_file())

    def test_upgrade_migrates_legacy_autopilot_install(self) -> None:
        """Failure means a pre-rename install keeps a second profile, hook group or state tree.

        resident-fact: settlement: one apply --upgrade moves managed legacy
        artifacts and durable state into config/the-pilot without data loss,
        and leaves unknown user files in config/autopilot untouched.
        """
        legacy_dir = self.seed_legacy_install(self.gemini)

        before = json.loads(run_setup(self.root, self.gemini, "status").stdout)
        self.assertTrue(
            any("旧版 config/autopilot" in item for item in before["drift"]),
            before["drift"],
        )

        apply_profile(self.root, self.gemini, "--upgrade")

        profile = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(profile["schema"], "the-pilot-profile/v1")
        self.assertNotIn("autopilot", profile)
        self.assertEqual(profile["pilot"]["mode"], "confirm")
        self.assertEqual(profile["pilot"]["max_consecutive_auto_turns"], 5)
        self.assertTrue((self.gemini / ENGINE_REL).is_file())
        self.assertFalse((legacy_dir / "autopilot.py").exists())

        hooks = read_json(self.gemini / HOOKS_REL)
        self.assertIn("the-pilot", hooks)
        self.assertNotIn("orca-agy-autopilot", hooks)
        self.assertIn("orca-status", hooks)

        gemini_text = (self.gemini / GEMINI_REL).read_text(encoding="utf-8")
        self.assertIn("保留这一段。", gemini_text)
        self.assertEqual(gemini_text.count(profile_compiler.GEMINI_BEGIN), 1)
        self.assertNotIn(profile_compiler.LEGACY_GEMINI_BEGIN, gemini_text)
        self.assertNotIn(profile_compiler.LEGACY_SCENES_BEGIN, gemini_text)

        state_dir = self.gemini / "config/the-pilot/state"
        self.assertIn("legacy_log", (state_dir / "pilot.log").read_text(encoding="utf-8"))
        self.assertEqual(
            read_json(state_dir / "session-abc.json")["conversation_id"], "legacy"
        )
        self.assertFalse((legacy_dir / "state").exists())
        self.assertFalse((legacy_dir / "scenes" / "05-custom.md").exists())
        self.assertTrue((self.gemini / SCENES_REL / "05-custom.md").is_file())
        self.assertFalse(legacy_dir.exists())

        report = json.loads(run_setup(self.root, self.gemini, "status").stdout)
        self.assertEqual(report["drift"], [])

        other = self.root / "gemini-unmanaged"
        unmanaged_dir = self.seed_legacy_install(other, unmanaged=True)
        apply_profile(self.root, other, "--upgrade")
        self.assertEqual((unmanaged_dir / "notes.txt").read_text(encoding="utf-8"), "keep")
        self.assertFalse((unmanaged_dir / "profile.json").exists())
        self.assertFalse((unmanaged_dir / "autopilot.py").exists())
        self.assertEqual(
            json.loads(run_setup(self.root, other, "status").stdout)["drift"], []
        )

    def test_upgrade_mode_override_merges_into_legacy_profile(self) -> None:
        """Failure means apply --upgrade forks a second mode owner or drops the turn cap.

        resident-fact: settlement: overrides merge into a pre-rename profile
        after its autopilot section is normalized, so one canonical pilot
        section carries the new mode and the legacy max_consecutive_auto_turns.
        """
        self.seed_legacy_install(self.gemini)
        apply_profile(self.root, self.gemini, "--upgrade", "--mode", "gate")
        profile = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(profile["schema"], "the-pilot-profile/v1")
        self.assertNotIn("autopilot", profile)
        self.assertEqual(profile["pilot"]["mode"], "gate")
        self.assertEqual(profile["pilot"]["max_consecutive_auto_turns"], 5)

    def test_status_requires_canonical_profile_despite_legacy_tree(self) -> None:
        """Failure means status claims an install the runtime cannot read.

        resident-fact: inspection: status reports installed=false plus the
        legacy-tree drift when config/the-pilot/runtime.py exists alongside a
        legacy profile, while the runtime reads only config/the-pilot.
        """
        legacy_dir = self.seed_legacy_install(self.gemini)
        engine = self.gemini / ENGINE_REL
        engine.parent.mkdir(parents=True, exist_ok=True)
        engine.write_text("# canonical engine\n", encoding="utf-8")

        report = json.loads(run_setup(self.root, self.gemini, "status").stdout)

        self.assertFalse(report["installed"])
        self.assertTrue((legacy_dir / "profile.json").is_file())
        self.assertTrue(
            any("旧版 config/autopilot" in item for item in report["drift"]),
            report["drift"],
        )
        self.assertIn("profile.json 缺失", report["drift"])

    def test_reapply_preserves_installed_profile_without_upgrade(self) -> None:
        """Bare re-apply keeps personal preferences instead of factory defaults.

        Failure means `pilot apply` (also with `--project`) silently resets
        worker order, autopilot mode, turn cap, delivery policy, disabled
        entries, custom shortcuts and template overrides the user already chose.
        """
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        profile_path = self.gemini / PROFILE_REL
        profile = read_json(profile_path)
        profile["orchestration"]["worker_agents"] = ["codex", "claude"]
        profile["pilot"]["mode"] = "confirm"
        profile["pilot"]["max_consecutive_auto_turns"] = 5
        profile["scenes"]["deliver_strategy"] = "local_verify_only"
        profile["scenes"]["enable_feedback_email"] = True
        profile["shortcuts"]["enabled_entry"] = ["cq", "fb", "al", "r", "rt", "d"]
        profile["shortcuts"]["custom_entry"] = {"req": "request {arg}"}
        profile["shortcuts"]["custom_comma"] = {
            "ts": {"template": "先跑最小定向测试", "aliases": [",t1"]}
        }
        profile["shortcuts"]["template_overrides"] = {
            "r": "自定义 review {arg}",
            "req": "自定义 request {arg}",
        }
        write_json(profile_path, profile)

        result = apply_profile(self.root, self.gemini)
        applied = read_json(profile_path)
        self.assertEqual(result["preset"], "installed-profile")
        self.assertEqual(result["worker_agents"], ["codex", "claude"])
        self.assertEqual(result["mode"], "confirm")
        self.assertEqual(result["max_consecutive_auto_turns"], 5)
        self.assertEqual(result["deliver_strategy"], "local_verify_only")
        self.assertEqual(applied["orchestration"]["worker_agents"], ["codex", "claude"])
        self.assertEqual(
            applied["pilot"],
            {"mode": "confirm", "max_consecutive_auto_turns": 5},
        )
        self.assertEqual(applied["scenes"]["deliver_strategy"], "local_verify_only")
        self.assertNotIn("enable_feedback_email", applied["scenes"])
        self.assertEqual(
            applied["shortcuts"]["enabled_entry"],
            ["r", "rt", "d", "cq", "fb", "al"],
        )
        self.assertEqual(
            applied["shortcuts"]["custom_entry"]["req"]["template"], "request {arg}"
        )
        self.assertEqual(
            applied["shortcuts"]["custom_comma"]["ts"]["template"],
            "先跑最小定向测试",
        )
        self.assertEqual(
            applied["shortcuts"]["template_overrides"],
            {"r": "自定义 review {arg}", "req": "自定义 request {arg}"},
        )
        config = read_json(self.gemini / CONFIG_REL)
        self.assertEqual(config["entry_shortcuts"]["r"]["template"], "自定义 review {arg}")
        self.assertEqual(
            config["entry_shortcuts"]["req"]["template"], "自定义 request {arg}"
        )
        command = next(
            item
            for item in config["comma_commands"].values()
            if ",ts" in item["aliases"]
        )
        self.assertEqual(command["aliases"], [",ts", ",t1"])

    def test_reapply_preserves_legacy_autopilot_profile(self) -> None:
        """A pre-rename install keeps its preferences through one bare apply.

        resident-fact: settlement: bare `pilot apply` reads the legacy
        config/autopilot/profile.json before the one-way migration, so the
        canonical install keeps the installed mode, turn cap and worker order
        instead of resetting them to the recommended preset.
        """
        self.seed_legacy_install(self.gemini)

        result = apply_profile(self.root, self.gemini)
        profile = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(result["preset"], "installed-profile")
        self.assertEqual(result["worker_agents"], ["codex"])
        self.assertEqual(result["mode"], "confirm")
        self.assertEqual(result["max_consecutive_auto_turns"], 5)
        self.assertEqual(profile["pilot"]["mode"], "confirm")
        self.assertEqual(profile["pilot"]["max_consecutive_auto_turns"], 5)
        self.assertEqual(profile["orchestration"]["worker_agents"], ["codex"])
        self.assertFalse((self.gemini / "config/autopilot").exists())
        self.assertEqual(json.loads(run_setup(self.root, self.gemini, "status").stdout)["drift"], [])

    def test_explicit_profile_replaces_installed_preferences(self) -> None:
        """`--profile` is the documented replacement path for installed preferences.

        Failure means an explicit profile is merged onto stale installed state,
        so a replacement cannot remove worker agents, scenes or shortcuts the
        user previously chose.
        """
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        profile_path = self.gemini / PROFILE_REL
        profile = read_json(profile_path)
        profile["orchestration"]["worker_agents"] = ["codex", "claude"]
        profile["pilot"] = {"mode": "off", "max_consecutive_auto_turns": 12}
        profile["scenes"]["enable_feedback_email"] = True
        profile["shortcuts"]["enabled_entry"] = [
            "cq",
            "fb",
            "al",
            "r",
            "rt",
            "d",
            "pull",
        ]
        write_json(profile_path, profile)

        replacement = {
            "orchestration": {"worker_agents": ["claude"]},
            "pilot": {"mode": "confirm", "max_consecutive_auto_turns": 3},
            "scenes": {
                "enabled_scenes": ["plan-and-orchestrate"],
                "deliver_strategy": "local_verify_only",
                "enable_feedback_email": False,
                "guardrails": [],
            },
            "shortcuts": {"enabled_entry": ["r"]},
        }
        replacement_path = self.root / "replacement.json"
        replacement_path.write_text(json.dumps(replacement), encoding="utf-8")
        result = apply_profile(
            self.root, self.gemini, "--profile", str(replacement_path)
        )
        replaced = read_json(profile_path)
        self.assertEqual(result["preset"], "recommended")
        self.assertEqual(result["worker_agents"], ["claude"])
        self.assertEqual(replaced["orchestration"]["worker_agents"], ["claude"])
        self.assertEqual(
            replaced["pilot"], {"mode": "confirm", "max_consecutive_auto_turns": 3}
        )
        self.assertEqual(replaced["scenes"]["enabled_scenes"], ["plan-and-orchestrate"])
        self.assertEqual(replaced["scenes"]["deliver_strategy"], "local_verify_only")
        self.assertNotIn("enable_feedback_email", replaced["scenes"])
        self.assertEqual(replaced["shortcuts"]["enabled_entry"], ["r"])

    def test_reapply_fails_closed_on_corrupt_installed_profile(self) -> None:
        """A corrupt installed profile is never treated as absent and overwritten.

        Failure means a bare `pilot apply` silently resets (and destroys) the
        user's preferences when profile.json cannot be parsed, instead of
        reporting the parse error while leaving the file untouched.
        """
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        profile_path = self.gemini / PROFILE_REL
        corrupt = '{"orchestration": '
        profile_path.write_text(corrupt, encoding="utf-8")

        blocked = run_setup(self.root, self.gemini, "apply")
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("profile.json", blocked.stderr)
        self.assertEqual(profile_path.read_text(encoding="utf-8"), corrupt)

        recovered = apply_profile(self.root, self.gemini, "--preset", "recommended")
        self.assertEqual(recovered["preset"], "recommended")
        self.assertEqual(read_json(profile_path)["pilot"]["mode"], "gate")

    def test_explicit_preset_resets_installed_preferences(self) -> None:
        """Choosing a preset is the documented reset path for a customized install.

        Failure means users cannot return to a known preset because the
        installed profile always wins over the explicit `--preset` selection.
        """
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        profile_path = self.gemini / PROFILE_REL
        profile = read_json(profile_path)
        profile["orchestration"]["worker_agents"] = ["codex", "claude"]
        profile["pilot"] = {"mode": "off", "max_consecutive_auto_turns": 12}
        write_json(profile_path, profile)

        result = apply_profile(self.root, self.gemini, "--preset", "conservative")
        reset = read_json(profile_path)
        self.assertEqual(result["preset"], "conservative")
        self.assertEqual(reset["orchestration"]["worker_agents"], ["claude", "codex"])
        self.assertEqual(
            reset["pilot"],
            {"mode": "confirm", "max_consecutive_auto_turns": 4},
        )

    def test_uninstall_removes_only_managed_files(self) -> None:
        self.seed_user_files()
        custom_scene = self.gemini / SCENES_REL / "05-custom.md"
        custom_scene.parent.mkdir(parents=True, exist_ok=True)
        custom_scene.write_text("---\nname: custom\n---\nkeep\n", encoding="utf-8")
        apply_profile(self.root, self.gemini, "--preset", "recommended")

        result = run_setup(self.root, self.gemini, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.gemini / ENGINE_REL).is_file())
        self.assertFalse((self.gemini / PROFILE_REL).is_file())
        self.assertFalse((self.gemini / CONFIG_REL).is_file())
        self.assertEqual(
            sorted(path.name for path in (self.gemini / SCENES_REL).glob("*.md")),
            ["05-custom.md"],
        )
        self.assertIn(
            "保留这一段。", (self.gemini / GEMINI_REL).read_text(encoding="utf-8")
        )
        self.assertNotIn(
            profile_compiler.GEMINI_BEGIN,
            (self.gemini / GEMINI_REL).read_text(encoding="utf-8"),
        )
        hooks = read_json(self.gemini / HOOKS_REL)
        self.assertIn("orca-status", hooks)
        self.assertNotIn("the-pilot", hooks)

        again = run_setup(self.root, self.gemini, "uninstall")
        self.assertEqual(again.returncode, 0)
        self.assertFalse(json.loads(again.stdout)["installed"])

    def test_status_reports_drift_after_config_tamper(self) -> None:
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        config_path = self.gemini / CONFIG_REL
        write_json(config_path, {"entry_shortcuts": {}})
        status = run_setup(self.root, self.gemini, "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        report = json.loads(status.stdout)
        self.assertTrue(any("config.json" in item for item in report["drift"]))
        apply_profile(self.root, self.gemini, "--upgrade")
        report = json.loads(run_setup(self.root, self.gemini, "status").stdout)
        self.assertEqual(report["drift"], [])

    def test_invalid_profile_writes_nothing(self) -> None:
        result = run_setup(
            self.root,
            self.gemini,
            "apply",
            "--profile",
            '{"pilot": {"mode": "bogus"}}',
        )
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.gemini / ENGINE_REL).exists())
        self.assertFalse((self.gemini / PROFILE_REL).exists())

    def test_unmanaged_scene_markers_fail_apply_closed_and_surface_in_status(self) -> None:
        # Failure means apply appends a second scenes segment onto a legacy
        # manual one, or status dies instead of reporting that blocker as drift.
        legacy = (
            "\n# 用户规则\n\n旧手工场景段：\n\n"
            f"{profile_compiler.SCENES_BEGIN}\n旧手工场景\n{profile_compiler.SCENES_END}\n"
        )
        self.seed_user_files()
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        gemini_path = self.gemini / GEMINI_REL
        installed = gemini_path.read_text(encoding="utf-8")
        gemini_path.write_text(installed + legacy, encoding="utf-8")
        managed = {
            path: path.read_bytes()
            for path in (
                self.gemini / PROFILE_REL,
                self.gemini / CONFIG_REL,
                self.gemini / ENGINE_REL,
            )
        }

        applied = run_setup(self.root, self.gemini, "apply", "--preset", "recommended")
        self.assertEqual(applied.returncode, 2)
        self.assertIn("未托管的场景标记", applied.stderr)
        for path, content in managed.items():
            self.assertEqual(path.read_bytes(), content, path)
        self.assertEqual(gemini_path.read_text(encoding="utf-8"), installed + legacy)

        status = run_setup(self.root, self.gemini, "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        report = json.loads(status.stdout)
        self.assertTrue(report["ok"])
        self.assertTrue(
            any(
                item.startswith("GEMINI.md 托管块异常：")
                and "未托管的场景标记" in item
                for item in report["drift"]
            ),
            report["drift"],
        )

        fresh = self.root / "gemini-fresh"
        (fresh / "config").mkdir(parents=True)
        (fresh / GEMINI_REL).write_text(legacy, encoding="utf-8")
        blocked = run_setup(self.root, fresh, "apply", "--preset", "recommended")
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("未托管的场景标记", blocked.stderr)
        self.assertFalse((fresh / ENGINE_REL).exists())
        self.assertFalse((fresh / PROFILE_REL).exists())
        self.assertFalse((fresh / CONFIG_REL).exists())

    def test_status_detects_legacy_three_event_hooks_and_upgrade_migrates_cleanly(self) -> None:
        """Legacy 3-event hooks.json is reported as drift and upgraded to 5 events without data loss.

        Failure means existing installations stay without PreToolUse/PostToolUse
        interactive-picker guards after upgrade, or upgrading disturbs
        profile.json preferences or coexisting hook groups like orca-status.
        """
        self.seed_user_files()
        apply_profile(self.root, self.gemini, "--preset", "recommended", "--mode", "confirm")
        hooks_path = self.gemini / HOOKS_REL
        engine_path = (self.gemini / ENGINE_REL).resolve()
        quoted = shlex.quote(str(engine_path))
        legacy_hooks = {
            "orca-status": {"Stop": [{"type": "command", "command": "true"}]},
            "the-pilot": {
                event: [
                    {
                        "type": "command",
                        "command": f"python3 {quoted} hook --event {event}",
                        "timeout": 10,
                    }
                ]
                for event in ("SessionStart", "PreInvocation", "Stop")
            },
        }
        write_json(hooks_path, legacy_hooks)

        drifted = run_setup(self.root, self.gemini, "status")
        self.assertEqual(drifted.returncode, 0, drifted.stderr)
        drifted_report = json.loads(drifted.stdout)
        self.assertFalse(drifted_report["hooks"]["up_to_date"])
        self.assertTrue(
            any("hooks.json" in item and "the-pilot" in item for item in drifted_report["drift"]),
            drifted_report["drift"],
        )

        apply_profile(self.root, self.gemini, "--upgrade")
        upgraded = run_setup(self.root, self.gemini, "status")
        self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
        upgraded_report = json.loads(upgraded.stdout)
        self.assertTrue(upgraded_report["hooks"]["up_to_date"])
        self.assertEqual(upgraded_report["drift"], [])
        self.assertEqual(read_json(self.gemini / PROFILE_REL)["pilot"]["mode"], "confirm")
        hooks = read_json(hooks_path)
        self.assertEqual(hooks["orca-status"], legacy_hooks["orca-status"])
        self.assertEqual(
            set(hooks["the-pilot"]),
            {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"},
        )
        for event in ("PreToolUse", "PostToolUse"):
            self.assertEqual(
                hooks["the-pilot"][event][0]["matcher"],
                runtime.INTERACTIVE_PICKER_HOOK_MATCHER,
            )


class EngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.gemini = self.root / "gemini"
        self.state = self.root / "state"
        self.workspace = self.root / "ws"
        write_json(self.workspace / ".pilot/project.json", PROJECT)
        fake_orca(self.root)
        apply_profile(self.root, self.gemini, "--preset", "recommended")

    def tearDown(self) -> None:
        self._temp.cleanup()

    def pre(
        self,
        conversation_id: str,
        text: str,
        *,
        steps: list[dict] | None = None,
        extra_env: dict | None = None,
    ) -> subprocess.CompletedProcess:
        transcript = write_transcript(
            self.root,
            f"transcript-{conversation_id}.jsonl",
            steps or [{"type": "USER_INPUT", "content": text}],
            append=True,
        )
        return run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PreInvocation",
            stdin=payload(
                conversation_id,
                lastUserInput=text,
                transcriptPath=str(transcript),
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=extra_env,
        )

    def stop(
        self,
        conversation_id: str,
        text: str,
        *,
        steps: list[dict] | None = None,
        extra_env: dict | None = None,
    ) -> subprocess.CompletedProcess:
        transcript_path = self.root / f"transcript-{conversation_id}.jsonl"
        if steps is not None:
            transcript_steps = steps
        elif transcript_path.is_file() and transcript_path.stat().st_size > 0:
            transcript_steps = [{"type": "PLANNER_RESPONSE", "content": text}]
        else:
            transcript_steps = [
                {"type": "USER_INPUT", "content": "开始"},
                {"type": "PLANNER_RESPONSE", "content": text},
            ]
        transcript = write_transcript(
            self.root,
            f"transcript-{conversation_id}.jsonl",
            transcript_steps,
            append=True,
        )
        return run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                conversation_id,
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=extra_env,
        )

    def stop_decision(
        self,
        conversation_id: str,
        steps: list[dict],
        *,
        continuation_active: bool | None = None,
        extra_env: dict | None = None,
    ) -> dict:
        """Run Stop on exactly ``steps`` and return the hook decision."""
        transcript = write_transcript(
            self.root, f"transcript-{conversation_id}.jsonl", steps
        )
        fields = {
            "transcriptPath": str(transcript),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "workspacePaths": [str(self.workspace)],
        }
        if continuation_active is not None:
            fields["continuationActive"] = continuation_active
        result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(conversation_id, **fields),
            extra_env=extra_env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout or "{}")

    def injection(self, result: subprocess.CompletedProcess) -> str:
        self.assertEqual(result.returncode, 0, result.stderr)
        body = json.loads(result.stdout or "{}")
        steps = body.get("injectSteps") or []
        return steps[0].get("ephemeralMessage", "") if steps else ""

    def stop_compact(
        self,
        session: str,
        *,
        tool: str,
        receipt: str,
        full_lines: list[str] | None,
        gate: str = "auto",
    ) -> None:
        """Stop on a `transcript.jsonl` whose question call is truncated.

        `full_lines` is the sibling `transcript_full.jsonl` content, or None to
        omit that file. The first line is any step; the second is the planner.
        """
        truncated_args = {"questions": '[{"question": "Q1"}, {"question": "Q2"'}
        compact_steps = [
            {"type": "USER_INPUT", "content": "选哪个方案"},
            {
                "type": "PLANNER_RESPONSE",
                "content": "需要你确认方案。",
                "tool_calls": [{"name": tool, "args": truncated_args}],
                "truncated_fields": ["tool_calls"],
            },
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "content": ANSWER_HEADER + receipt,
            },
            {
                "type": "PLANNER_RESPONSE",
                "content": suggestion("按方案 A 推进", gate=gate),
            },
        ]
        directory = self.root / "compact"
        directory.mkdir(exist_ok=True)
        full_path = directory / "transcript_full.jsonl"
        if full_path.is_file():
            full_path.unlink()
        if full_lines is not None:
            full_path.write_text("\n".join(full_lines) + "\n", encoding="utf-8")
        transcript = write_transcript(
            self.root, "compact/transcript.jsonl", compact_steps
        )
        result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                session,
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_gate_auto_submits_and_keeps_the_auto_turn_boundary(self) -> None:
        result = self.stop(
            "c-auto",
            suggestion("继续推进实施", alt="先暂停确认", gate="auto"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertIn("--enter", sends[0])
        self.assertEqual(text_argument(sends[0]), "继续推进实施")
        state = read_state(self.state, "c-auto")
        self.assertEqual(state["consecutive_auto_turns"], 1)
        self.assertEqual(state["auto_submitted_text"], "继续推进实施")
        self.assertEqual(len(state["candidates"]), 2)

        self.pre("c-auto", "继续推进实施")
        state = read_state(self.state, "c-auto")
        self.assertEqual(state["consecutive_auto_turns"], 1)
        self.assertEqual(state["auto_submitted_text"], "")

    def test_stop_submits_once_and_settles_before_returning(self) -> None:
        """resident-fact: Stop submits from the same hook and settles before agy can block the pane for artifact review."""
        cid = "in-stop"
        result = self.stop(cid, suggestion("继续推进"), extra_env={"FAKE_REQUIRE_SAME_HOOK": "1"})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"decision": "allow"})
        self.assertEqual(read_state(self.state, cid)["delivery_status"], "accepted")
        send, = send_calls(self.root)
        self.assertIn("--enter", send)
        self.assertNotIn("--wait-submit", send)

    def confirmation_env(self, cid: str, request_id: str = "R1") -> dict:
        return {
            "FAKE_SEND_PROMPT": json.dumps({
                "observation": "supported",
                "requestId": request_id,
                "processIncarnation": "agy-1",
                "stages": ["input_accepted"],
            }),
            "THE_PILOT_CONFIRM_TIMEOUT_MS": "20",
            "THE_PILOT_STOP_EXIT_TIMEOUT_MS": "20",
            "THE_PILOT_OSC_TARGET": self.root / f"osc-{cid}",
        }

    def deferred_confirmation(
        self, cid: str, prompt: str, env: dict, *,
        spawn_fails: bool = False, transcript: Path | None = None,
    ) -> list[str]:
        """Control the child launch so hooks can be ordered without timing guesses."""
        transcript = transcript or self.root / f"transcript-{cid}.jsonl"
        steps = [] if transcript.exists() else [{"type": "USER_INPUT", "content": "开始"}]
        steps.append({"type": "PLANNER_RESPONSE", "content": suggestion(prompt)})
        write_transcript(self.root, str(transcript.relative_to(self.root)), steps, append=True)
        command = []
        real_popen = subprocess.Popen

        def defer_child(argv, **options):
            if argv[2:3] == ["confirm-delivery"]:
                command.extend(argv[2:])
                if spawn_fails:
                    raise OSError("cannot launch confirm-delivery")
                return None
            return real_popen(argv, **options)

        pilot_dir = self.gemini / "config/the-pilot"
        with mock.patch.dict(os.environ, engine_env(self.root, self.gemini, self.state, env), clear=True), (
            mock.patch.multiple(
                runtime, GEMINI_DIR=self.gemini, PILOT_DIR=pilot_dir,
                PROFILE_PATH=self.gemini / PROFILE_REL, SCENES_DIR=self.gemini / SCENES_REL,
                STATE_DIR=self.state, LOG_PATH=self.state / "pilot.log",
            )
        ), mock.patch.object(subprocess, "Popen", side_effect=defer_child):
            result, frame = runtime._evaluate_stop({
                "conversationId": cid, "transcriptPath": str(transcript),
                "terminationReason": "NO_TOOL_CALL", "fullyIdle": True,
                "workspacePaths": [str(self.workspace)],
            })
            runtime.emit_osc_7501(frame)
        self.assertEqual(result, {"decision": "allow"})
        self.assertEqual(command[:1], ["confirm-delivery"], "Stop did not launch confirmation")
        return command

    def confirm_delivery(self, command: list[str], env: dict) -> None:
        command = command.copy()
        # This PID exceeds the host kernel's PID range, representing an exited Stop.
        command[command.index("--parent-pid") + 1] = str(2 ** 30)
        result = run_engine(self.root, self.gemini, self.state, *command, extra_env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def delivery_event(self, cid: str, name: str) -> dict:
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        events = [json.loads(line) for line in log.splitlines()]
        event, = [item for item in events if item.get("cid") == cid and item["event"] == name]
        return event

    def test_stop_classifies_prompt_receipts_before_deciding_to_confirm(self) -> None:
        """Failure means a definitive receipt can claim the wrong status, retain a rejected turn, or start a redundant confirmation."""
        cases = (
            ("permission", ["input_accepted"], "rejected", runtime.OSC_7501_WAITING_QUESTION, None),
            ("incarnation_replaced", ["input_accepted"], "rejected", runtime.OSC_7501_DONE, None),
            ("unsupported", [], "accepted", "", False),
            ("supported", ["input_accepted", "turn_started"], "accepted", "", True),
        )
        for observation, stages, status, frame, verified in cases:
            with self.subTest(observation=observation):
                env = self.confirmation_env(observation)
                receipt = json.loads(env["FAKE_SEND_PROMPT"])
                env["FAKE_SEND_PROMPT"] = json.dumps(dict(receipt, observation=observation, stages=stages))
                result = self.stop(observation, suggestion("继续推进"), extra_env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                state = read_state(self.state, observation)
                target = env["THE_PILOT_OSC_TARGET"]
                self.assertEqual(state["delivery_status"], status)
                self.assertFalse(state.get("delivery_request_id"))
                self.assertEqual(target.read_text(encoding="utf-8") if target.exists() else "", frame)
                if status == "rejected":
                    self.assertEqual(state["consecutive_auto_turns"], 0)
                    self.assertEqual(self.delivery_event(observation, "auto_submit_rejected")["reason"], observation)
                else:
                    event = self.delivery_event(observation, "auto_submitted")
                    self.assertIs(event.get("verified"), verified)
                    if verified:
                        self.assertEqual(event["request_id"], "R1")
        self.assertEqual(len(send_calls(self.root)), len(cases))

    def test_repeated_permission_stop_keeps_waiting_until_new_input(self) -> None:
        """Failure means a duplicate Stop can release orchestration mail into an open permission prompt."""
        cid = "confirm-permission-duplicate"
        env = self.confirmation_env(cid)
        receipt = json.loads(env["FAKE_SEND_PROMPT"])
        env["FAKE_SEND_PROMPT"] = json.dumps(dict(receipt, observation="permission"))
        steps = [
            {"type": "USER_INPUT", "content": "开始"},
            {"type": "PLANNER_RESPONSE", "content": suggestion("继续推进")},
        ]
        for _ in range(2):
            self.assertEqual(self.stop_decision(cid, steps, extra_env=env), {"decision": "allow"})

        target = env["THE_PILOT_OSC_TARGET"]
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_WAITING_QUESTION * 2)
        self.assertEqual(len(send_calls(self.root)), 1)
        state = read_state(self.state, cid)
        self.assertEqual(state["delivery_status"], "rejected")
        self.assertEqual(state["rejected_reason"], "permission")
        self.assertEqual(self.pre(cid, "换个任务", extra_env=env).returncode, 0)
        self.assertFalse(read_state(self.state, cid).get("rejected_reason"))

    def test_confirm_delivery_recognizes_the_new_turn_without_another_send(self) -> None:
        """Failure means either local signal can leave a real turn unverified, emit a stale waiting frame, or replay Enter."""
        prompt = "继续推进"
        for signal in ("hook", "transcript"):
            with self.subTest(signal=signal):
                env = self.confirmation_env(signal)
                command = self.deferred_confirmation(signal, prompt, env)
                handoff = read_state(self.state, signal)
                self.assertEqual(handoff["delivery_status"], "accepted")
                self.assertEqual(handoff["delivery_request_id"], "R1")
                self.assertGreater(handoff["delivery_deadline_at"], handoff["updated_at"])
                self.assertEqual(self.delivery_event(signal, "auto_submit_accepted")["request_id"], "R1")
                if signal == "hook":
                    self.assertEqual(self.pre(signal, prompt, extra_env=env).returncode, 0)
                else:
                    write_transcript(self.root, f"transcript-{signal}.jsonl", [
                        {"type": "USER_INPUT", "content": f"<USER_REQUEST>{prompt}</USER_REQUEST>"},
                    ], append=True)
                before = calls(self.root)
                self.confirm_delivery(command, env)
                self.assertEqual(calls(self.root), before)
                state = read_state(self.state, signal)
                self.assertEqual(state["delivery_status"], "none" if signal == "hook" else "accepted")
                for field in ("delivery_request_id", "last_confirmed_request_id", "delivery_deadline_at"):
                    self.assertFalse(state[field])
                event = self.delivery_event(signal, "auto_submitted")
                self.assertEqual(event["request_id"], "R1")
                self.assertIs(event["verified"], True)
                target = env["THE_PILOT_OSC_TARGET"]
                if signal == "hook":
                    self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING)
                else:
                    self.assertFalse(target.exists())
        self.assertEqual(len(send_calls(self.root)), 2)

    def test_confirm_delivery_times_out_after_the_real_stop_exits(self) -> None:
        """Failure means the detached child cannot settle a live Stop handoff or releases mail after an unverified Enter."""
        cid = "confirm-timeout"
        env = self.confirmation_env(cid)
        result = self.stop(cid, suggestion("继续推进"), extra_env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"decision": "allow"})
        target = env["THE_PILOT_OSC_TARGET"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if target.exists() and target.read_text(encoding="utf-8"):
                break
            time.sleep(0.01)
        self.assertTrue(target.exists(), "Confirmation did not emit a waiting frame")
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_WAITING_QUESTION)
        state = read_state(self.state, cid)
        self.assertEqual(state["delivery_status"], "unknown")
        self.assertEqual(state["unconfirmed_request_id"], "R1")
        self.assertEqual(state["delivery_request_id"], "")
        self.assertEqual(state["delivery_deadline_at"], 0.0)
        self.assertEqual(self.delivery_event(cid, "auto_submit_unconfirmed")["reason"], "turn_start_timeout")
        self.assertEqual([call[:2] for call in calls(self.root)], [
            ["terminal", "list"], ["terminal", "send"], ["terminal", "list"],
        ])

    def test_confirmation_uses_only_the_primary_transcript(self) -> None:
        """Failure means changes to hydrated content can masquerade as a new turn even though the primary transcript never advanced."""
        cid = "confirm-truncated-input"
        compact = write_transcript(self.root, "transcript.jsonl", [
            {"type": "USER_INPUT", "content": "开始", "truncated_fields": ["content"]},
        ])
        write_transcript(self.root, "transcript_full.jsonl", [
            {"type": "USER_INPUT", "content": "开始执行长任务"},
        ])
        env = self.confirmation_env(cid)
        command = self.deferred_confirmation(cid, "继续推进", env, transcript=compact)
        write_transcript(self.root, "transcript_full.jsonl", [
            {"type": "USER_INPUT", "content": "完整转录被替换"},
        ])
        self.confirm_delivery(command, env)
        self.assertEqual(read_state(self.state, cid)["delivery_status"], "unknown")
        self.assertEqual(self.delivery_event(cid, "auto_submit_unconfirmed")["reason"], "turn_start_timeout")
        self.assertEqual(len(send_calls(self.root)), 1)

    def test_manual_candidate_input_supersedes_confirmation(self) -> None:
        """Failure means an old confirmation can change a manually claimed turn or overwrite its working status."""
        cid = "confirm-manual"
        env = self.confirmation_env(cid)
        command = self.deferred_confirmation(cid, "继续推进", env)
        self.assertIn("继续推进", self.injection(self.pre(cid, ",1", extra_env=env)))
        state = read_state(self.state, cid)
        before = calls(self.root)
        self.confirm_delivery(command, env)
        self.assertEqual(calls(self.root), before)
        self.assertEqual(read_state(self.state, cid), state)
        self.assertEqual(env["THE_PILOT_OSC_TARGET"].read_text(encoding="utf-8"), runtime.OSC_7501_WORKING)
        self.assertEqual(self.delivery_event(cid, "auto_submit_superseded")["request_id"], "R1")

    def test_old_confirmation_cannot_settle_a_new_receipted_stop(self) -> None:
        """Failure means R1 can mutate the session or emit status after a new turn has handed off R2."""
        cid = "confirm-new-stop"
        env = self.confirmation_env(cid)
        first = self.deferred_confirmation(cid, "继续推进", env)
        self.assertEqual(self.pre(cid, "继续推进", extra_env=env).returncode, 0)
        self.deferred_confirmation(cid, "再继续", self.confirmation_env(cid, "R2"))
        state = read_state(self.state, cid)
        self.assertEqual(state["delivery_request_id"], "R2")
        before = calls(self.root)
        self.confirm_delivery(first, env)
        self.assertEqual(calls(self.root), before)
        self.assertEqual(read_state(self.state, cid), state)
        self.assertEqual(env["THE_PILOT_OSC_TARGET"].read_text(encoding="utf-8"), runtime.OSC_7501_WORKING)
        self.assertEqual(self.delivery_event(cid, "auto_submit_superseded")["request_id"], "R1")

    def test_unconfirmed_receipt_requires_proof_of_the_original_incarnation(self) -> None:
        """Failure means a delayed frame can mark a different or unverified process blocked while settlement needs reconciliation."""
        for cid, expected, actual in (
            ("confirm-replaced-incarnation", "agy-1", "agy-2"),
            ("confirm-missing-receipt-incarnation", "", "agy-1"),
            ("confirm-missing-live-incarnation", "agy-1", ""),
        ):
            with self.subTest(case=cid):
                env = self.confirmation_env(cid)
                receipt = json.loads(env["FAKE_SEND_PROMPT"])
                env["FAKE_SEND_PROMPT"] = json.dumps(dict(receipt, processIncarnation=expected))
                command = self.deferred_confirmation(cid, "继续推进", env)
                self.confirm_delivery(command, dict(env, FAKE_TERMINAL_INCARNATION=actual))
                state = read_state(self.state, cid)
                self.assertEqual(state["delivery_status"], "unknown")
                self.assertEqual(state["unconfirmed_request_id"], "R1")
                self.assertFalse(env["THE_PILOT_OSC_TARGET"].exists())
        self.assertEqual(len(send_calls(self.root)), 3)

    def test_late_matching_pre_invocation_recovers_receipted_delivery(self) -> None:
        """Failure means a late start of the original send freezes subsequent Stop hooks or repeats that send."""
        cid = "confirm-late"
        env = self.confirmation_env(cid)
        command = self.deferred_confirmation(cid, "继续推进", env)
        self.confirm_delivery(command, env)
        self.assertEqual(self.pre(cid, "继续推进", extra_env=env).returncode, 0)
        state = read_state(self.state, cid)
        self.assertEqual(state["delivery_status"], "none")
        self.assertEqual(state["unconfirmed_request_id"], "")
        event = self.delivery_event(cid, "auto_submitted")
        self.assertEqual(event["request_id"], "R1")
        self.assertIs(event["verified"], True)
        self.assertIs(event["late"], True)
        result = self.stop(cid, suggestion("下一次推进"), extra_env=env | {"FAKE_SEND_PROMPT": None})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([text_argument(call) for call in send_calls(self.root)], ["继续推进", "下一次推进"])
        self.assertEqual(env["THE_PILOT_OSC_TARGET"].read_text(encoding="utf-8"),
                         runtime.OSC_7501_WAITING_QUESTION + runtime.OSC_7501_WORKING)

    def test_failed_or_abandoned_confirmation_keeps_the_receipt_recoverable(self) -> None:
        """Failure means a lost confirmation can stay accepted forever or trigger another Enter on the same Stop."""
        for reason in ("confirm_spawn_failed", "confirm_abandoned"):
            with self.subTest(reason=reason):
                env = self.confirmation_env(reason)
                self.deferred_confirmation(reason, "继续推进", env, spawn_fails=reason == "confirm_spawn_failed")
                target = env["THE_PILOT_OSC_TARGET"]
                if reason == "confirm_abandoned":
                    path = state_path(self.state, reason)
                    transcript = self.root / f"transcript-{reason}.jsonl"
                    steps = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(self.stop_decision(reason, steps, extra_env=env), {"decision": "allow"})
                    self.assertFalse(target.exists())
                    write_json(path, read_json(path) | {"delivery_deadline_at": 0.0})
                    self.assertEqual(self.stop_decision(reason, steps, extra_env=env), {"decision": "allow"})
                state = read_state(self.state, reason)
                self.assertEqual(state["delivery_status"], "unknown")
                self.assertEqual(state["unconfirmed_request_id"], "R1")
                self.assertEqual(state["delivery_request_id"], "")
                self.assertEqual(state["delivery_deadline_at"], 0.0)
                self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_WAITING_QUESTION)
                self.assertEqual(self.delivery_event(reason, "auto_submit_unconfirmed")["reason"], reason)
        self.assertEqual(len(send_calls(self.root)), 2)

    def test_stop_uses_mode_committed_during_terminal_lookup(self) -> None:
        """resident-fact: A mode change can commit during terminal lookup and governs the ensuing send handoff."""
        for initial_mode, mode in (
            ("gate", "off"), ("gate", "confirm"), ("confirm", "off"), ("confirm", "gate"),
        ):
            with self.subTest(initial_mode=initial_mode, mode=mode):
                apply_profile(self.root, self.gemini, "--mode", initial_mode)
                cid = f"mode-during-lookup-{initial_mode}-{mode}"
                previous_sends = len(send_calls(self.root))
                mutation = [sys.executable, str(self.gemini / ENGINE_REL), "mode", mode]
                result = self.stop(cid, suggestion("继续推进"), extra_env={"FAKE_LIST_MUTATION": json.dumps(mutation)})

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(read_json(self.gemini / PROFILE_REL)["pilot"]["mode"], mode)
                state = read_state(self.state, cid)
                self.assertEqual(state.get("consecutive_auto_turns", 0), 0)
                sends = send_calls(self.root)[previous_sends:]
                if mode == "off":
                    self.assertEqual(sends, [])
                    self.assertEqual(state["candidates"], [])
                    self.assertEqual(state["delivery_status"], "none")
                else:
                    send, = sends
                    self.assertNotIn("--enter", send)
                    self.assertEqual(state["delivery_status"], "prefilled")

    def test_stop_does_not_prefill_after_uninstall_during_terminal_lookup(self) -> None:
        """resident-fact: Uninstall takes effect before a stale Stop can launch a prefill or retain its suggestion."""
        apply_profile(self.root, self.gemini, "--mode", "confirm")
        cid = "uninstall-during-lookup"
        first = self.stop(cid, suggestion("继续推进"))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(read_state(self.state, cid)["delivery_status"], "prefilled")

        mutation = [sys.executable, str(SETUP_SCRIPT), "uninstall", "--gemini-dir", str(self.gemini), "--json"]
        result = self.stop(cid, suggestion("下一步"), extra_env={"FAKE_LIST_MUTATION": json.dumps(mutation)})

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stderr)["error"], "config_missing")
        self.assertFalse((self.gemini / PROFILE_REL).exists())
        self.assertEqual(read_state(self.state, cid)["candidates"], [])
        self.assertEqual(len(send_calls(self.root)), 1)

    def test_stop_cancels_delivery_if_transcript_changes_during_lookup(self) -> None:
        """resident-fact: A changed or incomplete transcript blocks stale delivery and preserves the pane status."""
        for step_type in ("USER_INPUT", "CHECKPOINT", "incomplete"):
            with self.subTest(step_type=step_type):
                cid = f"transcript-during-lookup-{step_type}"
                started = self.pre(cid, "开始")
                self.assertEqual(started.returncode, 0, started.stderr)
                previous_state = read_state(self.state, cid)
                target = self.root / f"osc-{cid}"
                result = self.stop(cid, suggestion("继续推进"), extra_env={
                    "FAKE_LIST_TRANSCRIPT": self.root / f"transcript-{cid}.jsonl",
                    "FAKE_LIST_STEP": step_type,
                    "THE_PILOT_OSC_TARGET": target,
                })

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(send_calls(self.root), [])
                self.assertEqual(read_state(self.state, cid), previous_state)
                self.assertFalse(target.exists())

    def test_stop_logs_structured_orca_refusal(self) -> None:
        """resident-fact: A nonzero Orca reply exposes the stdout error code and send refusal reason in Pilot's log."""
        cid = "orca-refusal"
        result = self.stop(cid, suggestion("继续推进"), extra_env={"FAKE_SEND_RESULT": "refused"})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read_state(self.state, cid)["delivery_status"], "rejected")
        entries = [
            json.loads(line)
            for line in (self.state / "pilot.log").read_text(encoding="utf-8").splitlines()
        ]
        refusal, = [entry for entry in entries if entry["event"] == "send_rejected"]
        self.assertEqual(refusal["handle"], "term_test")
        self.assertIs(refusal["enter"], True)
        self.assertEqual(refusal["returncode"], 1)
        self.assertEqual(refusal["stderr"], "")
        self.assertEqual(refusal["error_code"], "agent_prompt_blocked")
        self.assertEqual(refusal["refused_reason"], "permission")
        self.assertIs(json.loads(refusal["stdout"])["result"]["send"]["accepted"], False)

    def test_stop_crash_keeps_matching_input_frozen_until_manual_input(self) -> None:
        """resident-fact: A persisted pending send holds mail and suppresses another Enter until manual input."""
        cid = "crashed-stop"
        prompt = "继续推进"
        first = self.stop(cid, suggestion(prompt))
        self.assertEqual(first.returncode, 0, first.stderr)
        pending = read_state(self.state, cid)
        pending["delivery_status"] = "pending"
        write_json(state_path(self.state, cid), pending)

        matching = self.pre(cid, prompt)
        self.assertEqual(matching.returncode, 0, matching.stderr)
        target = self.root / "osc-crashed-stop"
        following = self.stop(cid, suggestion(prompt), extra_env={"THE_PILOT_OSC_TARGET": target})
        self.assertEqual(following.returncode, 0, following.stderr)
        self.assertEqual(read_state(self.state, cid)["delivery_status"], "pending")
        self.assertEqual(len(send_calls(self.root)), 1)
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_WAITING_QUESTION)

        manual = self.pre(cid, "我自己接手")
        self.assertEqual(manual.returncode, 0, manual.stderr)
        self.assertEqual(read_state(self.state, cid)["delivery_status"], "cleared")

    def test_receiptless_unknown_delivery_unfreezes_on_matching_pre_invocation(self) -> None:
        """Failure means a timed-out or invalid send receipt with no request_id keeps subsequent turns frozen even after the auto-submitted prompt arrives."""
        # 1. Deterministic AGY timeout: verify AGY keeps fixed 5.0s receipt timeout (ignores THE_PILOT_SEND_TIMEOUT_MS)
        # and unfreezes receiptless unknown on matching PreInvocation.
        cid_timeout = "receiptless-unknown-timeout"
        prompt = "继续执行根治方案"
        transcript = self.root / f"transcript-{cid_timeout}.jsonl"
        write_transcript(
            self.root,
            str(transcript.relative_to(self.root)),
            [
                {"type": "USER_INPUT", "content": "开始"},
                {"type": "PLANNER_RESPONSE", "content": suggestion(prompt)},
            ],
        )
        observed_timeouts: list[float] = []

        class _TimeoutProc:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def communicate(self, timeout=None):
                observed_timeouts.append(timeout)
                raise subprocess.TimeoutExpired(["orca"], timeout)

            def kill(self):
                pass

        pilot_dir = self.gemini / "config/the-pilot"
        with mock.patch.dict(
            os.environ,
            engine_env(self.root, self.gemini, self.state, {"THE_PILOT_SEND_TIMEOUT_MS": "50"}),
            clear=True,
        ), mock.patch.multiple(
            runtime,
            GEMINI_DIR=self.gemini,
            PILOT_DIR=pilot_dir,
            PROFILE_PATH=self.gemini / PROFILE_REL,
            SCENES_DIR=self.gemini / SCENES_REL,
            STATE_DIR=self.state,
            LOG_PATH=self.state / "pilot.log",
        ), mock.patch.object(runtime, "_start_terminal_send", return_value=_TimeoutProc()):
            decision, _ = runtime._evaluate_stop(
                {
                    "conversationId": cid_timeout,
                    "transcriptPath": str(transcript),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "workspacePaths": [str(self.workspace)],
                }
            )
        self.assertEqual(decision, {"decision": "allow"})
        self.assertEqual(observed_timeouts, [5.0])
        state = read_state(self.state, cid_timeout)
        self.assertEqual(state["delivery_status"], "unknown")
        self.assertEqual(state["unconfirmed_request_id"], "")
        self.assertEqual(state["auto_submitted_text"], prompt)
        self.assertEqual(state["consecutive_auto_turns"], 1)

        self.assertEqual(self.pre(cid_timeout, prompt).returncode, 0)
        recovered = read_state(self.state, cid_timeout)
        self.assertEqual(recovered["delivery_status"], "none")
        self.assertEqual(recovered["consecutive_auto_turns"], 1)
        self.assertEqual(recovered["auto_submitted_text"], "")
        event = self.delivery_event(cid_timeout, "auto_submitted")
        self.assertIs(event["verified"], True)
        self.assertIs(event["late"], True)
        self.assertNotIn("request_id", event)

        sends_before = len(send_calls(self.root))
        following = self.stop(cid_timeout, suggestion("继续下一阶段"))
        self.assertEqual(following.returncode, 0, following.stderr)
        self.assertEqual([text_argument(call) for call in send_calls(self.root)[sends_before:]], ["继续下一阶段"])
        self.assertEqual(read_state(self.state, cid_timeout)["consecutive_auto_turns"], 2)

        # 2. Invalid receipt (`send_receipt_invalid`) end-to-end also unfreezes cleanly.
        cid_inv = "receiptless-unknown-invalid"
        sends_before = len(send_calls(self.root))
        first = self.stop(cid_inv, suggestion(prompt), extra_env={"FAKE_SEND_RESULT": "invalid"})
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(read_state(self.state, cid_inv)["delivery_status"], "unknown")
        self.assertEqual(self.pre(cid_inv, prompt).returncode, 0)
        self.assertEqual(read_state(self.state, cid_inv)["delivery_status"], "none")
        self.assertEqual(self.stop(cid_inv, suggestion("继续下一阶段")).returncode, 0)
        self.assertEqual(
            [text_argument(call) for call in send_calls(self.root)[sends_before:]],
            [prompt, "继续下一阶段"],
        )

    def test_gate_pause_prefills_without_enter(self) -> None:
        self.stop("c-pause", suggestion("继续推进实施", gate="pause"))
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertNotIn("--enter", sends[0])
        state = read_state(self.state, "c-pause")
        self.assertEqual(state.get("consecutive_auto_turns", 0), 0)
        self.assertEqual(state["gate_action"], "pause")

    def test_delivery_and_closeout_respect_explicit_gate(self) -> None:
        for scene, gate in [
            ("deliver-and-verify", "auto"),
            ("closeout-and-sync", "auto"),
            ("deliver-and-verify", "pause"),
            ("closeout-and-sync", "pause"),
        ]:
            with self.subTest(scene=scene, gate=gate):
                session = f"c-{scene}-{gate}"
                self.stop(session, suggestion("完成当前交付步骤", scene=scene, gate=gate))
                sent = send_calls(self.root)[-1]
                self.assertEqual("--enter" in sent, gate == "auto")
                self.assertEqual(text_argument(sent), "完成当前交付步骤")

    def test_confirm_mode_never_presses_enter(self) -> None:
        apply_profile(self.root, self.gemini, "--mode", "confirm")
        self.stop("c-confirm", suggestion("继续推进实施", gate="auto"))
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertNotIn("--enter", sends[0])

    def test_off_mode_does_not_prefill(self) -> None:
        apply_profile(self.root, self.gemini, "--mode", "off")
        self.stop("c-off", suggestion("继续推进实施", gate="auto"))
        self.assertEqual(send_calls(self.root), [])
        self.assertEqual(read_state(self.state, "c-off")["candidates"], [])

    def test_consecutive_auto_cap_falls_back_to_prefill(self) -> None:
        apply_profile(self.root, self.gemini, "--max-turns", "1")
        self.stop("c-cap", suggestion("继续推进实施", gate="auto"))
        self.pre("c-cap", "继续推进实施")
        self.stop("c-cap", suggestion("继续推进实施", gate="auto"))
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 2)
        self.assertIn("--enter", sends[0])
        self.assertNotIn("--enter", sends[1])

    def test_repeated_stop_after_cap_never_promotes_to_auto(self) -> None:
        apply_profile(self.root, self.gemini, "--max-turns", "1")
        self.stop("c-cap-repeat", suggestion("第一轮", gate="auto"))
        self.pre("c-cap-repeat", "第一轮")
        self.stop("c-cap-repeat", suggestion("第二轮", gate="auto"))
        transcript = self.root / "transcript-c-cap-repeat.jsonl"
        body = payload(
            "c-cap-repeat",
            transcriptPath=str(transcript),
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            workspacePaths=[str(self.workspace)],
        )
        repeated = run_engine(
            self.root, self.gemini, self.state, "hook", "--event", "Stop", stdin=body
        )
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 2)
        self.assertIn("--enter", sends[0])
        self.assertNotIn("--enter", sends[1])
        self.assertEqual(
            read_state(self.state, "c-cap-repeat")["consecutive_auto_turns"], 1
        )
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("stop_delivery_frozen", log)

    def test_corrupt_or_unreadable_state_requires_explicit_recovery(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        path = state_path(self.state, "c-corrupt")
        path.write_text("{not-json", encoding="utf-8")
        self.stop("c-corrupt", suggestion("继续推进", gate="auto"))
        self.assertEqual(send_calls(self.root), [])
        self.assertEqual(path.read_text(encoding="utf-8"), "{not-json")
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("state_corrupt", log)
        self.assertIn("stop_state_corrupt", log)

        unreadable = state_path(self.state, "c-unreadable")
        unreadable.mkdir(parents=True)
        self.stop("c-unreadable", suggestion("继续推进", gate="auto"))
        self.assertEqual(len(send_calls(self.root)), 0)
        self.assertTrue(unreadable.is_dir())
        failed = self.injection(self.pre("c-unreadable", ",pilot recover"))
        self.assertIn("恢复失败", failed)
        self.assertTrue(unreadable.is_dir())
        self.assertEqual(
            list(self.state.glob(f"{unreadable.name}.corrupt-*")), []
        )
        self.stop("c-unreadable", suggestion("继续推进", gate="auto"))
        self.assertEqual(len(send_calls(self.root)), 0)

        # Ordinary input and auto-continuation are indistinguishable from a
        # rebuilt state's perspective, so neither may recover.
        self.pre("c-corrupt", "继续推进")
        self.assertEqual(path.read_text(encoding="utf-8"), "{not-json")
        self.assertEqual(list(self.state.glob(f"{path.name}.corrupt-*")), [])

        partial = state_path(self.state, "c-partial")
        partial.write_text("{broken", encoding="utf-8")
        partial_transcript = write_transcript(
            self.root,
            "partial-recovery.jsonl",
            [{"type": "USER_INPUT", "content": ",pilot recover"}],
        )
        with partial_transcript.open("a", encoding="utf-8") as handle:
            handle.write("not-json\n")
        blocked = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PreInvocation",
            stdin=payload(
                "c-partial",
                lastUserInput=",pilot recover",
                transcriptPath=str(partial_transcript),
                workspacePaths=[str(self.workspace)],
            ),
        )
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        self.assertEqual(partial.read_text(encoding="utf-8"), "{broken")
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("state_recovery_blocked", log)
        self.assertIn("transcript_complete", log)

        # Rebuild failure: the evidence copy succeeds, but the atomic replace
        # cannot be written. The corrupt main file must stay in place and no
        # success may be reported.
        rebuild_id = "c-rebuild-fail"
        rebuild_path = state_path(self.state, rebuild_id)
        rebuild_path.write_text("{rebuild-broken", encoding="utf-8")
        digest = hashlib.sha256(rebuild_id.encode("utf-8")).hexdigest()[:24]
        lock_path = self.state / f"session-{digest}.lock"
        rebuild_transcript = write_transcript(
            self.root,
            "rebuild-failure.jsonl",
            [{"type": "USER_INPUT", "content": ",pilot recover"}],
        )
        with lock_path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(self.gemini / ENGINE_REL),
                    "hook",
                    "--event",
                    "PreInvocation",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=engine_env(self.root, self.gemini, self.state),
            )
            (self.state / f".{rebuild_path.name}.{process.pid}.tmp").mkdir()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        stdout, stderr = process.communicate(
            payload(
                rebuild_id,
                lastUserInput=",pilot recover",
                transcriptPath=str(rebuild_transcript),
                workspacePaths=[str(self.workspace)],
            ),
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, stderr)
        steps = (json.loads(stdout or "{}").get("injectSteps") or [])
        message = steps[0].get("ephemeralMessage", "") if steps else ""
        self.assertIn("恢复失败", message)
        self.assertEqual(rebuild_path.read_text(encoding="utf-8"), "{rebuild-broken")
        rebuild_backups = list(self.state.glob(f"{rebuild_path.name}.corrupt-*"))
        self.assertEqual(len(rebuild_backups), 1)
        self.assertEqual(
            rebuild_backups[0].read_text(encoding="utf-8"), "{rebuild-broken"
        )
        self.assertNotIn(
            '"event": "state_recovered", "cid": "c-rebuild-fail"',
            (self.state / "pilot.log").read_text(encoding="utf-8"),
        )
        self.stop(rebuild_id, suggestion("继续推进", gate="auto"))
        self.assertEqual(len(send_calls(self.root)), 0)

        message = self.injection(self.pre("c-corrupt", ",pilot recover"))
        self.assertIn("已恢复", message)
        state = read_json(path)
        self.assertEqual(state["conversation_id"], "c-corrupt")
        backups = list(self.state.glob(f"{path.name}.corrupt-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "{not-json")
        self.assertEqual(send_calls(self.root), [])

    def test_manual_interruption_resets_the_auto_count(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        write_json(
            state_path(self.state, "c-reset"),
            {
                "conversation_id": "c-reset",
                "consecutive_auto_turns": 3,
                "auto_submitted_text": "自动推进",
                "candidates": [],
            },
        )
        self.pre("c-reset", "换一个方向")
        self.assertEqual(read_state(self.state, "c-reset")["consecutive_auto_turns"], 0)

    def test_worker_preamble_is_silent(self) -> None:
        result = self.pre(
            "c-worker",
            "继续推进",
            extra_env={"ORCA_TASK_ID": "task_abc123"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {})
        self.assertFalse(state_path(self.state, "c-worker").exists())

        worker_steps = [
            {"type": "USER_INPUT", "content": "Task ID: task_abc123\nDispatch ID: disp_abc123"},
            {"type": "PLANNER_RESPONSE", "content": suggestion("继续推进", gate="auto")},
        ]
        self.stop("c-worker-stop", "", steps=worker_steps)
        self.assertEqual(send_calls(self.root), [])

    def test_orca_worker_preamble_bypasses_pilot_but_coordinator_wake_runs(self) -> None:
        """Only coordinators record turns and require a Pilot tag on Stop.

        Failure means worker turns enter the Pilot pipeline or coordinator
        wake messages incorrectly bypass it.
        """
        worker_intro = (
            "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n"
            "Your coordinator receives mail you send with no recipient.\n"
        )
        for cid, text, runs_pilot in (
            ("c-orca-task", worker_intro + "Your task ID is: task_57857793e846", False),
            ("c-orca-dispatch", worker_intro + "Your dispatch ID is: ctx_af21f906ac72", False),
            ("c-orca-wake", "You have 1 orchestration message. Run orca orchestration check.", True),
        ):
            with self.subTest(cid=cid, hook="PreInvocation"):
                result = self.pre(cid, text)
                self.assertEqual(result.returncode, 0, result.stderr)
                if not runs_pilot:
                    self.assertEqual(json.loads(result.stdout), {})
                self.assertEqual(state_path(self.state, cid).exists(), runs_pilot)

            with self.subTest(cid=cid, hook="Stop"):
                result = self.stop(cid, "Task complete.")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"decision": "allow"})
                self.assertEqual(state_path(self.state, cid).exists(), runs_pilot)
                log_path = self.state / "pilot.log"
                log = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
                self.assertEqual(
                    f'"event": "stop_invalid_tag", "cid": "{cid}", "reason": "missing_tag"' in log,
                    runs_pilot,
                )

    def test_candidate_switch_expands_and_clears(self) -> None:
        self.stop("c-cand", suggestion("主推方案", alt="稳妥方案", gate="pause"))
        message = self.injection(self.pre("c-cand", ",2 先看边界"))
        self.assertIn("稳妥方案", message)
        self.assertIn("先看边界", message)
        self.assertEqual(read_state(self.state, "c-cand")["candidates"], [])
        self.assertEqual(json.loads(self.pre("c-cand", ",2").stdout), {})

    def test_invalid_workspace_overlay_fails_closed_without_disabling_universal_commands(self) -> None:
        """Universal control and candidate expansion survive bad workspace shortcut data."""
        reserved = dict(PROJECT["entry_specs"]["fb"], command_id="CMD_RESERVED")
        invalid = dict(PROJECT, entry_order=[*PROJECT["entry_order"], "mode"],
                       entry_specs={**PROJECT["entry_specs"], "mode": reserved})
        for name, content in (("malformed", "{"), ("reserved", json.dumps(invalid))):
            with self.subTest(name=name):
                (self.workspace / ".pilot/project.json").write_text(content, encoding="utf-8")
                self.assertEqual(json.loads(self.pre(f"{name}-fb", ",fb private").stdout), {})
                self.assertIn("Pilot 状态", self.injection(self.pre(f"{name}-mode", ",mode status")))
                self.assertIn("worker", self.injection(self.pre(f"{name}-worker", ",worker status")).lower())
                candidate = f"{name}-candidate"
                self.stop(candidate, suggestion("等待确认", gate="pause"))
                self.assertIn("等待确认", self.injection(self.pre(candidate, ",1")))
        events = [json.loads(line) for line in (self.state / "pilot.log").read_text().splitlines()]
        self.assertTrue({"malformed-fb", "reserved-fb"} <= {
            item["cid"] for item in events if item["event"] == "project_overlay_invalid"
        })

    def test_entry_shortcut_and_custom_comma_expand(self) -> None:
        apply_profile(
            self.root,
            self.gemini,
            "--profile",
            json.dumps(
                {"shortcuts": {"custom_comma": {"ts": "先跑最小定向测试再继续"}}},
                ensure_ascii=False,
            ),
        )
        message = self.injection(self.pre("c-entry", "r auth"))
        self.assertIn("auth", message)
        self.assertIn("review", message)
        message = self.injection(self.pre("c-entry", ",ts"))
        self.assertIn("先跑最小定向测试再继续", message)
        message = self.injection(self.pre("c-entry", "pull"))
        self.assertIn("origin/main", message)

    def test_quality_shortcuts_export_frozen_evidence_with_all_coordinates(self) -> None:
        coordinates = "ses_one --env prod --date 2026-11-09"
        for shortcut in ("cq", ",cq"):
            with self.subTest(shortcut=shortcut):
                message = self.injection(self.pre("c-quality", f"{shortcut} {coordinates}"))
                self.assertIn("alter_quality_review.py export " + coordinates, message)
                self.assertNotIn("alter_quality_review.py claim", message)
                self.assertNotIn("alter_quality_review.py resolve", message)
                self.assertNotIn("--expected-version", message)
                self.assertNotIn("--dispatch-request-id", message)
                self.assertEqual(read_state(self.state, "c-quality")["workflow_type"], "quality")

    def test_alert_shortcuts_delegate_claim_and_verified_close(self) -> None:
        for shortcut in ("al", ",al"):
            with self.subTest(shortcut=shortcut):
                message = self.injection(self.pre("c-alert", f"{shortcut} ae_aaaaaaaaaaaaaaaaaaaa"))
                self.assertIn("$alter-alert", message)
                self.assertIn("alert_transition.py claim", message)
                self.assertIn("alert_transition.py close", message)
                self.assertIn("/ship 发布 prod 前暂停确认一次", message)

    def test_worker_cli_persists_without_drift_through_upgrade(self) -> None:
        # Failure means switching priority is lost by upgrades or disagrees with install output.
        for target in ("codex", "claude", "cc", "claude-code"):
            result = run_engine(self.root, self.gemini, self.state, "worker", target, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = ["codex", "claude"] if target == "codex" else ["claude", "codex"]
            self.assertEqual(json.loads(result.stdout)["worker_agents"], expected)
            self.assertEqual(json.loads(run_setup(self.root, self.gemini, "status").stdout)["drift"], [])
            apply_profile(self.root, self.gemini, "--upgrade")
            status = run_engine(self.root, self.gemini, self.state, "worker", "status", "--json")
            self.assertEqual(json.loads(status.stdout)["worker_agents"], expected)
        mode = run_engine(self.root, self.gemini, self.state, "mode", "confirm")
        self.assertEqual(mode.returncode, 0, mode.stderr)
        self.assertEqual(mode.stdout.strip(), "Pilot mode: confirm")
        self.assertEqual(read_json(self.gemini / PROFILE_REL)["pilot"]["mode"], "confirm")

    def test_agy_worker_launch_flags_follow_priority_without_drift(self) -> None:
        """Switching and upgrading must preserve agent-specific flags and canonical artifacts."""
        model = "gemini-4-neon-high"
        expected = {"agy": {"model": model, "effort": "high"}}
        applied = apply_profile(self.root, self.gemini, "--worker-agents", "agy,codex,claude",
                                "--worker-model", f"agy={model}:high")
        self.assertEqual(applied["worker_models"], expected)
        for target, order, primary in (
            ("status", ["agy", "codex", "claude"], f"--agent antigravity --model {model} --effort high"),
            ("codex", ["codex", "agy", "claude"], "--agent codex"),
            ("agy", ["agy", "codex", "claude"], f"--agent antigravity --model {model} --effort high"),
        ):
            result = run_engine(self.root, self.gemini, self.state, "worker", target, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["worker_agents"], order)
            self.assertIn(f"--worktree current {primary} --json", (self.gemini / GEMINI_REL).read_text())
            self.assertEqual(json.loads(run_setup(self.root, self.gemini, "status").stdout)["drift"], [])
        self.assertEqual(apply_profile(self.root, self.gemini, "--upgrade")["worker_models"], expected)
        self.assertEqual(read_json(self.gemini / PROFILE_REL)["orchestration"]["worker_agents"],
                         ["agy", "codex", "claude"])
        self.assertEqual(json.loads(run_setup(self.root, self.gemini, "status").stdout)["drift"], [])

    def test_worker_model_cli_replaces_effort_and_clears_preference(self) -> None:
        """Changing a model must clear omitted effort and accept an explicit removal."""
        apply_profile(self.root, self.gemini, "--worker-model", "agy=original:high",
                      "--worker-model", "codex=provider:other:medium")
        for invalid in ("agy", "agy=model:", "agy=model:unknown", "unknown=model", "agy=:high"):
            with self.subTest(invalid=invalid):
                result = run_setup(self.root, self.gemini, "apply", "--worker-model", invalid)
                self.assertNotEqual(result.returncode, 0)
        replaced = apply_profile(self.root, self.gemini, "--worker-model", "antigravity=replacement")
        self.assertEqual(replaced["worker_models"], {
            "agy": {"model": "replacement"}, "codex": {"model": "provider:other", "effort": "medium"},
        })
        cleared = apply_profile(self.root, self.gemini, "--worker-model", "agy=", "--worker-model", "codex=none")
        self.assertEqual(cleared["worker_models"], {})
        self.assertNotIn("worker_models", read_json(self.gemini / PROFILE_REL)["orchestration"])

    def test_worker_model_fast_tier_cli_merge_clear_and_profile_combine(self) -> None:
        # Failure means CLI fast-tier overrides lose the sibling default/fast slot
        # on merge or `--profile` combination, fail to prune fast-only clears,
        # accept malformed/conflicting CLI tiers, or skip live session hot-reload.
        dual = apply_profile(
            self.root,
            self.gemini,
            "--worker-agents", "agy,codex,claude",
            "--worker-model", "agy=gemini-4-neon-high:high",
            "--worker-model", "agy:fast=gemini-helium-high:low",
            "--worker-model", "codex:fast=gpt-6.2-sol:medium",
        )
        self.assertEqual(dual["worker_models"], {
            "agy": {
                "model": "gemini-4-neon-high",
                "effort": "high",
                "fast": {"model": "gemini-helium-high", "effort": "low"},
            },
            "codex": {
                "fast": {"model": "gpt-6.2-sol", "effort": "medium"},
            },
        })
        gemini_text = (self.gemini / GEMINI_REL).read_text(encoding="utf-8")
        self.assertIn(
            "AGY（`--agent antigravity --model gemini-4-neon-high --effort high`；快 `--model gemini-helium-high --effort low`）",
            gemini_text,
        )
        self.assertIn(
            "Codex（`--agent codex`；快 `--model gpt-6.2-sol --effort medium`）",
            gemini_text,
        )

        # Updating default model preserves existing fast tier (and clears omitted default effort).
        updated_default = apply_profile(
            self.root, self.gemini, "--worker-model", "agy=gemini-4-neon-xhigh"
        )
        self.assertEqual(updated_default["worker_models"]["agy"], {
            "model": "gemini-4-neon-xhigh",
            "fast": {"model": "gemini-helium-high", "effort": "low"},
        })

        # Updating fast model preserves default model (and clears omitted fast effort).
        updated_fast = apply_profile(
            self.root, self.gemini, "--worker-model", "agy:fast=gemini-helium-high"
        )
        self.assertEqual(updated_fast["worker_models"]["agy"], {
            "model": "gemini-4-neon-xhigh",
            "fast": {"model": "gemini-helium-high"},
        })

        # Live session reloads once when fast tier changes.
        session = "fast-tier-reload"
        self.pre(session, "开始")
        apply_profile(self.root, self.gemini, "--worker-model", "agy:fast=gemini-helium-flash")
        reloaded = self.injection(self.pre(session, "继续"))
        self.assertIn("<orca_worker_agent_hot_reload>", reloaded)
        self.assertIn("--agent antigravity --model gemini-4-neon-xhigh", reloaded)
        self.assertIn("--agent antigravity --model gemini-helium-flash", reloaded)
        self.assertEqual(json.loads(self.pre(session, "下一轮").stdout), {})

        # Clearing only fast keeps default model; clearing fast on fast-only agent prunes empty {}.
        fast_cleared = apply_profile(
            self.root, self.gemini,
            "--worker-model", "agy:fast=none",
            "--worker-model", "codex:fast=none",
        )
        self.assertEqual(fast_cleared["worker_models"], {
            "agy": {"model": "gemini-4-neon-xhigh"},
        })
        self.assertNotIn("codex", read_json(self.gemini / PROFILE_REL)["orchestration"]["worker_models"])

        # Clearing whole agent removes both default and fast slots.
        apply_profile(self.root, self.gemini, "--worker-model", "agy:fast=gemini-helium-high")
        all_cleared = apply_profile(self.root, self.gemini, "--worker-model", "agy=none")
        self.assertEqual(all_cleared["worker_models"], {})
        self.assertNotIn("worker_models", read_json(self.gemini / PROFILE_REL)["orchestration"])

        # `--profile` + `--worker-model` merges slots per agent instead of shallow-overwriting.
        profile_json = json.dumps({
            "orchestration": {
                "worker_agents": ["agy", "codex"],
                "worker_models": {"antigravity": {"model": "gemini-4-neon-high"}},
            }
        })
        merged_cli = apply_profile(
            self.root,
            self.gemini,
            "--profile", profile_json,
            "--worker-model", "agy:fast=gemini-helium-high",
        )
        self.assertEqual(merged_cli["worker_models"], {
            "agy": {
                "model": "gemini-4-neon-high",
                "fast": {"model": "gemini-helium-high"},
            }
        })

        # Invalid tier names, duplicates (including aliases), and whole-clear/fast conflicts fail closed.
        for bad_args in (
            ("--worker-model", "agy:turbo=gemini-helium-high"),
            ("--worker-model", "agy:=gemini-helium-high"),
            ("--worker-model", ":fast=gemini-helium-high"),
            ("--worker-model", "agy:fast=:low"),
            ("--worker-model", "agy:fast=a", "--worker-model", "antigravity:fast=b"),
            ("--worker-model", "agy=none", "--worker-model", "agy:fast=gemini-helium-high"),
            ("--worker-model", "agy:fast=gemini-helium-high", "--worker-model", "agy=none"),
            ("--worker-model", "agy=none", "--worker-model", "agy:fast=none"),
        ):
            with self.subTest(bad_args=bad_args):
                result = run_setup(self.root, self.gemini, "apply", *bad_args)
                self.assertNotEqual(result.returncode, 0)

    def test_agy_worker_switch_and_model_change_reload_active_sessions(self) -> None:
        """Live coordinators must receive new flags once, while dispatched workers stay silent."""
        apply_profile(self.root, self.gemini, "--worker-model", "agy=gemini-4-neon-high:high")
        session = "agy-worker-reload"
        self.pre(session, "开始")
        switched = self.injection(self.pre(session, ",worker agy"))
        self.assertIn("<orca_worker_agent_hot_reload>", switched)
        self.assertIn("--agent antigravity --model gemini-4-neon-high --effort high", switched)
        self.assertEqual(read_json(self.gemini / PROFILE_REL)["orchestration"]["worker_agents"],
                         ["agy", "claude", "codex"])
        session = "agy-model-reload"
        self.pre(session, "开始")
        apply_profile(self.root, self.gemini, "--worker-model", "antigravity=gemini-4-neon-high:low")
        reloaded = self.injection(self.pre(session, "继续"))
        self.assertIn("<orca_worker_agent_hot_reload>", reloaded)
        self.assertIn("--agent antigravity --model gemini-4-neon-high --effort low", reloaded)
        self.assertEqual(json.loads(self.pre(session, "再继续").stdout), {})
        compacted = self.injection(self.pre(session, "整理后继续", steps=[
            {"type": "CHECKPOINT", "content": "摘要"},
            {"type": "USER_INPUT", "content": "整理后继续"},
        ]))
        self.assertIn("--agent antigravity --model gemini-4-neon-high --effort low", compacted)
        self.assertEqual(json.loads(self.pre(session, "下一轮").stdout), {})
        preamble = "Task ID: task_abc123\nDispatch ID: disp_abc123\n\n,agent antigravity"
        self.assertEqual(json.loads(self.pre("agy-dispatched-worker", preamble).stdout), {})
        self.assertFalse(state_path(self.state, "agy-dispatched-worker").exists())

    def test_worker_chat_switch_and_reserved_aliases(self) -> None:
        for target in ("codex", "claude"):
            message = self.injection(self.pre("worker-chat", f",worker {target}"))
            self.assertIn(f"--agent {target}", message)
            self.assertIn("<!-- pilot: scene=NONE -->", message)
            self.assertEqual(json.loads(run_setup(self.root, self.gemini, "status").stdout)["drift"], [])
        self.assertIn("Claude Code > Codex", self.injection(self.pre("worker-chat", ",worker")))
        self.assertIn("Claude Code > Codex", self.injection(self.pre("worker-chat", ",agent status")))
        for alias in ("worker", "agent"):
            with self.assertRaisesRegex(profile_compiler.ProfileError, "保留别名"):
                normalize_comma_alias(alias)

    def test_worker_switch_reports_missing_profile_and_unreadable_guidance(self) -> None:
        # Failure means a failed preference write is reported as a successful switch.
        original_profile = (self.gemini / PROFILE_REL).read_bytes()
        (self.gemini / GEMINI_REL).write_bytes(b"\xff")
        result = run_engine(self.root, self.gemini, self.state, "worker", "codex", "--json")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(json.loads(result.stdout)["ok"])
        self.assertEqual((self.gemini / PROFILE_REL).read_bytes(), original_profile)
        (self.gemini / GEMINI_REL).write_text("no managed section", encoding="utf-8")
        result = run_engine(self.root, self.gemini, self.state, "worker", "codex", "--json")
        self.assertEqual(result.returncode, 2)
        self.assertEqual((self.gemini / PROFILE_REL).read_bytes(), original_profile)
        (self.gemini / PROFILE_REL).unlink()
        result = run_engine(self.root, self.gemini, self.state, "worker", "claude", "--json")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(json.loads(result.stdout)["ok"])

    def test_corrupt_session_cannot_switch_preferences(self) -> None:
        # Failure means an untrusted session silently changes durable preferences.
        path = self.state / ("session-" + hashlib.sha256(b"worker-corrupt").hexdigest()[:24] + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{broken")
        original = (self.gemini / PROFILE_REL).read_bytes()
        for command in (",mode confirm", ",worker codex"):
            self.assertEqual(json.loads(self.pre("worker-corrupt", command).stdout), {})
            self.assertEqual((self.gemini / PROFILE_REL).read_bytes(), original)
            self.assertEqual(path.read_bytes(), b"{broken")

    def test_worker_switch_from_single_agent_has_no_drift(self) -> None:
        # Failure means runtime slot replacement diverges from the canonical compiler.
        for initial in ("claude", "codex"):
            apply_profile(self.root, self.gemini, "--worker-agents", initial)
            for target in ("codex", "claude"):
                result = run_engine(self.root, self.gemini, self.state, "worker", target)
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(run_setup(self.root, self.gemini, "status").stdout)
                self.assertEqual(report["drift"], [])

    def test_worker_global_guidance_updates_only_for_default_install(self) -> None:
        # Failure means a sandbox switch edits global guidance, a default switch
        # rewrites markerless user prose, or the managed block keeps stale CLI
        # examples after the worker order changes.
        gemini = self.root / "home" / ".gemini"
        apply_profile(self.root, gemini, "--preset", "recommended")
        block = profile_compiler.render_orchestration_block(
            read_json(gemini / PROFILE_REL)
        )
        original = (
            "## Orca Orchestration：Claude Code > Codex）\n"
            "执行器优先级：Claude Code > Codex）\n"
            "默认优先使用 Claude Code（`--agent claude`），其次使用 Codex（`--agent codex`）\n"
            '`worker-start --worktree new-child --name <name> --agent claude --json`（次选 `--agent codex`）\n'
            "保留其他用户规则\n"
        )
        paths = [self.root / "home/.claude/CLAUDE.md", self.root / "home/.codex/AGENTS.md"]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(original, encoding="utf-8")
        isolated = run_engine(self.root, gemini, self.state, "worker", "codex")
        self.assertEqual(isolated.returncode, 0, isolated.stderr)
        for path in paths:
            self.assertEqual(path.read_text(encoding="utf-8"), original)
        profile_before = (gemini / PROFILE_REL).read_bytes()
        guidance_before = (gemini / GEMINI_REL).read_bytes()
        paths[1].write_bytes(b"\xff")
        failed = run_engine(self.root, gemini, self.state, "worker", "claude", extra_env={"THE_PILOT_GEMINI_DIR": None})
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertEqual((gemini / PROFILE_REL).read_bytes(), profile_before)
        self.assertEqual((gemini / GEMINI_REL).read_bytes(), guidance_before)
        self.assertEqual(paths[0].read_text(encoding="utf-8"), original)
        for path in paths:
            path.write_text(original, encoding="utf-8")
        markerless = run_engine(
            self.root, gemini, self.state, "worker", "codex",
            extra_env={"THE_PILOT_GEMINI_DIR": None},
        )
        self.assertEqual(markerless.returncode, 0, markerless.stderr)
        for path in paths:
            self.assertEqual(path.read_text(encoding="utf-8"), original)
        seeded = "保留其他用户规则\n\n" + block
        for path in paths:
            path.write_text(seeded, encoding="utf-8")
        actual = run_engine(self.root, gemini, self.state, "worker", "codex", extra_env={"THE_PILOT_GEMINI_DIR": None})
        self.assertEqual(actual.returncode, 0, actual.stderr)
        for path in paths:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text.count(profile_compiler.ORCHESTRATION_BEGIN), 1)
            self.assertIn("Orca Orchestration：Codex > Claude Code", text)
            self.assertIn("--name <name> --agent codex", text)
            self.assertIn("次选 `--agent claude`", text)
            self.assertIn("Codex（`--agent codex`），其次使用 Claude Code（`--agent claude`）", text)
            self.assertIn("保留其他用户规则", text)

    def test_worker_reload_reaches_open_and_unversioned_sessions_once(self) -> None:
        self.stop("worker-open", "<!-- pilot: scene=NONE -->")
        legacy = self.state / ("session-" + hashlib.sha256(b"worker-old").hexdigest()[:24] + ".json")
        write_json(legacy, {"last_scene": "kept"})
        corrupt = self.state / "broken.json"
        corrupt.write_bytes(b"{broken")
        legacy_before = legacy.read_bytes()
        result = run_engine(self.root, self.gemini, self.state, "worker", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(legacy.read_bytes(), legacy_before)
        self.assertEqual(corrupt.read_bytes(), b"{broken")
        self.assertEqual(read_json(legacy)["last_scene"], "kept")
        for session, text in (("worker-open", "继续普通任务"), ("worker-old", ",r")):
            message = self.injection(self.pre(session, text))
            self.assertIn("<orca_worker_agent_hot_reload>", message)
            self.assertIn("--agent codex", message)
            self.assertEqual(json.loads(self.pre(session, "下一轮普通输入").stdout), {})
        self.assertEqual(json.loads(self.pre("worker-new", "首次输入").stdout), {})

    def test_worker_stop_cannot_claim_uninjected_priority(self) -> None:
        # Failure means Stop masks an upgrade-time priority change without telling the model.
        session = "worker-stop-first"
        path = self.state / ("session-" + hashlib.sha256(session.encode()).hexdigest()[:24] + ".json")
        write_json(path, {"last_scene": "kept"})
        result = run_engine(self.root, self.gemini, self.state, "worker", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.stop(session, "<!-- pilot: scene=NONE -->")
        self.assertNotIn("loaded_worker_agents", read_json(path))
        self.assertIn("<orca_worker_agent_hot_reload>", self.injection(self.pre(session, "继续")))
        self.assertEqual(json.loads(self.pre(session, "普通输入").stdout), {})

    def test_worker_status_and_failed_switch_preserve_pending_reload(self) -> None:
        # Failure means a command consumes the pending priority update without injecting it.
        for session in ("worker-status-pending", "worker-failed-pending"):
            self.pre(session, "开始")
        result = run_engine(self.root, self.gemini, self.state, "worker", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        message = self.injection(self.pre("worker-status-pending", ",worker status"))
        self.assertTrue(message.startswith("<orca_worker_agent_hot_reload>"))
        (self.gemini / GEMINI_REL).write_text("missing managed section", encoding="utf-8")
        message = self.injection(self.pre("worker-failed-pending", ",worker claude"))
        self.assertTrue(message.startswith("<orca_worker_agent_hot_reload>"))
        self.assertIn("切换失败", message)
        for session in ("worker-status-pending", "worker-failed-pending"):
            self.assertEqual(json.loads(self.pre(session, "普通输入").stdout), {})

    def test_worker_checkpoint_reinjects_changed_priority_once(self) -> None:
        # Failure means compaction restores frozen startup rules or needlessly reinjects unchanged rules.
        self.pre("worker-compacted", "开始")
        self.assertIn("<orca_worker_agent_hot_reload>", self.injection(self.pre("worker-compacted", ",worker codex")))
        self.pre("worker-unchanged", "开始")
        for session in ("worker-compacted", "worker-unchanged"):
            result = self.pre(session, "压缩后继续", steps=[
                {"type": "CHECKPOINT", "content": "摘要"},
                {"type": "USER_INPUT", "content": "压缩后继续"},
            ])
            if session == "worker-compacted":
                message = self.injection(result)
                self.assertIn("<orca_worker_agent_hot_reload>", message)
                self.assertIn("--agent codex", message)
            else:
                self.assertEqual(json.loads(result.stdout), {})
            self.assertEqual(json.loads(self.pre(session, "再下一轮").stdout), {})

    def test_mode_command_updates_profile_and_delivery(self) -> None:
        message = self.injection(self.pre("c-mode", ",mode confirm"))
        self.assertIn("confirm", message)
        self.assertEqual(
            read_json(self.gemini / PROFILE_REL)["pilot"]["mode"], "confirm"
        )
        self.stop("c-mode", suggestion("继续推进", gate="auto"))
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertNotIn("--enter", sends[0])
        self.assertIn("confirm", self.injection(self.pre("c-mode", ",mode status")))

    def test_mode_write_normalizes_a_legacy_profile(self) -> None:
        """Failure means a runtime write leaves a second section or legacy schema.

        resident-fact: runtime: the mode writer rewrites a pre-rename profile
        as one canonical pilot section and the-pilot-profile/v1 schema.
        """
        profile_path = self.gemini / PROFILE_REL
        profile = read_json(profile_path)
        profile["schema"] = "orca-autopilot-profile/v1"
        profile["autopilot"] = profile.pop("pilot")
        write_json(profile_path, profile)

        message = self.injection(self.pre("c-legacy", ",mode confirm"))

        self.assertIn("confirm", message)
        updated = read_json(profile_path)
        self.assertEqual(updated["schema"], "the-pilot-profile/v1")
        self.assertNotIn("autopilot", updated)
        self.assertEqual(updated["pilot"]["mode"], "confirm")

    def test_scene_none_and_pending_ask_question_clear_without_sending(self) -> None:
        self.stop(
            "c-none",
            "已完成。\n<!-- pilot: scene=NONE -->",
        )
        self.assertEqual(send_calls(self.root), [])
        self.assertEqual(read_state(self.state, "c-none")["candidates"], [])

        steps = [
            {"type": "USER_INPUT", "content": "怎么办"},
            {
                "type": "PLANNER_RESPONSE",
                "content": suggestion("继续推进", gate="auto"),
                "tool_calls": [{"name": "ask_question", **ask_args(1)}],
            },
        ]
        self.stop("c-ask", "", steps=steps)
        self.assertEqual(send_calls(self.root), [])
        self.assertEqual(read_state(self.state, "c-ask")["candidates"], [])

    def test_unknown_scene_is_never_auto_submitted(self) -> None:
        self.stop(
            "c-unknown",
            suggestion("继续推进", scene="made-up", gate="auto"),
        )
        self.assertEqual(send_calls(self.root), [])

    def test_sync_refreshes_scenes_after_edit_and_preserves_user_text(self) -> None:
        before_sync = (self.gemini / GEMINI_REL).read_bytes()
        first = run_engine(self.root, self.gemini, self.state, "sync")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual((self.gemini / GEMINI_REL).read_bytes(), before_sync)
        status = run_setup(self.root, self.gemini, "status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["drift"], [])
        self.assertEqual(
            (self.gemini / GEMINI_REL).read_text(encoding="utf-8").count(
                profile_compiler.SCENES_BEGIN
            ),
            1,
        )
        gemini_path = self.gemini / GEMINI_REL
        original = gemini_path.read_text(encoding="utf-8")
        gemini_path.write_text(original + "\n用户尾部规则。\n", encoding="utf-8")
        scene_path = self.gemini / SCENES_REL / "01-plan-and-orchestrate.md"
        scene_path.write_text(
            scene_path.read_text(encoding="utf-8") + "\n自定义场景说明 XYZ。\n",
            encoding="utf-8",
        )
        updated = run_engine(self.root, self.gemini, self.state, "sync")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        text = gemini_path.read_text(encoding="utf-8")
        self.assertIn("自定义场景说明 XYZ。", text)
        self.assertIn("用户尾部规则。", text)

    def test_sync_is_serialized_with_uninstall(self) -> None:
        gemini_md = self.gemini / GEMINI_REL
        gemini_md.write_text(
            gemini_md.read_text(encoding="utf-8") + "\n用户规则。\n", encoding="utf-8"
        )
        before_sync = gemini_md.read_text(encoding="utf-8")
        lock_path = self.gemini / "config" / "the-pilot" / ".pilot.lock"
        with lock_path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            process = subprocess.Popen(
                [sys.executable, str(self.gemini / ENGINE_REL), "sync"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=engine_env(self.root, self.gemini, self.state),
            )
            # The engine must take this lock before reading any input; deleting
            # the installation while we hold it exposes a sync that only reads
            # (or writes) outside the lock.
            (self.gemini / PROFILE_REL).unlink()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 2, stdout + stderr)
        self.assertIn("未安装", stderr)
        self.assertEqual(gemini_md.read_text(encoding="utf-8"), before_sync)

        apply_profile(self.root, self.gemini, "--preset", "recommended")
        result = run_setup(self.root, self.gemini, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        after_uninstall = gemini_md.read_text(encoding="utf-8")
        # The installed engine is gone after uninstall; any still-running copy
        # (here the skill asset) must refuse rather than rewrite the block.
        sync = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "assets" / "runtime.py"), "sync"],
            capture_output=True,
            text=True,
            env=engine_env(self.root, self.gemini, self.state),
            timeout=30,
        )
        self.assertEqual(sync.returncode, 2, sync.stderr)
        self.assertIn("未安装", sync.stderr)
        self.assertEqual(gemini_md.read_text(encoding="utf-8"), after_uninstall)

    def test_set_updates_profile_and_command_table(self) -> None:
        result = run_engine(
            self.root, self.gemini, self.state, "set", "r", "新模板 {arg}"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            read_json(self.gemini / PROFILE_REL)["shortcuts"]["template_overrides"]["r"],
            "新模板 {arg}",
        )
        config = read_json(self.gemini / CONFIG_REL)
        self.assertEqual(config["entry_shortcuts"]["r"]["template"], "新模板 {arg}")
        comma = next(
            item
            for item in config["comma_commands"].values()
            if ",r" in item["aliases"]
        )
        self.assertEqual(comma["template"], "新模板 {arg}")
        message = self.injection(self.pre("c-set", "r auth"))
        self.assertIn("新模板 auth", message)

        result = run_engine(
            self.root, self.gemini, self.state, "set", ",r", "第二模板 {arg}"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        config = read_json(self.gemini / CONFIG_REL)
        self.assertEqual(config["entry_shortcuts"]["r"]["template"], "第二模板 {arg}")
        comma = next(
            item
            for item in config["comma_commands"].values()
            if ",r" in item["aliases"]
        )
        self.assertEqual(comma["template"], "第二模板 {arg}")

    def test_rejected_send_does_not_increment(self) -> None:
        self.stop(
            "c-fail",
            suggestion("继续推进", gate="auto"),
            extra_env={"FAKE_SEND_ACCEPTED": "0"},
        )
        state = read_state(self.state, "c-fail")
        self.assertEqual(state["consecutive_auto_turns"], 0)
        self.assertEqual(state["auto_submitted_text"], "")
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("auto_submit_rejected", log)

    def test_invalid_or_duplicate_tag_never_auto_submits(self) -> None:
        self.stop(
            "c-tag-missing",
            "方案已就绪。\n\n💡 下一步建议：继续推进\n"
            "<!-- pilot: scene=plan-and-orchestrate -->",
        )
        self.stop(
            "c-tag-duplicate",
            "方案已就绪。\n\n💡 下一步建议：继续推进\n"
            "<!-- pilot: scene=plan-and-orchestrate gate=auto -->\n"
            "<!-- pilot: scene=plan-and-orchestrate gate=auto -->",
        )
        self.stop("c-tag-bad-gate", suggestion("继续推进", gate="maybe"))
        self.assertEqual(send_calls(self.root), [])

    def test_unasked_question_lead_in_continues_once_and_settles_after_recovery(self) -> None:
        # Failure means a long answer that stops on a question lead-in without
        # the tool call strands the user, or the continuation outlives one user
        # turn and can loop instead of clearing once the tag is valid again.
        session = "c-unasked"
        lead_in = "架构方案已经梳理完毕。\n\n请确认以下 2 个架构与契约边界取舍："
        first = self.stop_decision(
            session,
            [
                {"type": "USER_INPUT", "content": "请给我完整方案"},
                {"type": "PLANNER_RESPONSE", "content": lead_in},
            ],
        )
        self.assertEqual(first["decision"], "continue")
        self.assertIn("ask_question", str(first["reason"]))
        self.assertEqual(send_calls(self.root), [])
        state = read_state(self.state, session)
        continued_turn = state["continued_unasked_turn_id"]
        self.assertTrue(continued_turn)
        log_path = self.state / "pilot.log"
        continue_event = (
            f'"event": "stop_continue_unasked_question", "cid": "{session}"'
        )
        self.assertIn(continue_event, log_path.read_text(encoding="utf-8"))

        # Replaying the same Stop without AGY's continuation flag is absorbed
        # by the durable per-user-turn guard and never continues twice.
        replay = self.stop_decision(
            session,
            [
                {"type": "USER_INPUT", "content": "请给我完整方案"},
                {"type": "PLANNER_RESPONSE", "content": lead_in},
            ],
        )
        self.assertEqual(replay["decision"], "allow")
        self.assertEqual(
            log_path.read_text(encoding="utf-8").count(continue_event), 1
        )

        # A caller that honors AGY's re-entry flag never continues on it.
        guarded_session = "c-unasked-active"
        guarded = self.stop_decision(
            guarded_session,
            [
                {"type": "USER_INPUT", "content": "请给我完整方案"},
                {"type": "PLANNER_RESPONSE", "content": lead_in},
            ],
            continuation_active=True,
        )
        self.assertEqual(guarded["decision"], "allow")
        self.assertNotIn(
            "continued_unasked_turn_id", read_state(self.state, guarded_session)
        )

        # The same lead-in shape is recognized with an ASCII colon.
        ascii_decision = self.stop_decision(
            "c-unasked-ascii",
            [
                {"type": "USER_INPUT", "content": "give me the plan"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "方案已就绪。\nConfirm these 2 contract boundaries:",
                },
            ],
        )
        self.assertEqual(ascii_decision["decision"], "continue")
        self.assertEqual(send_calls(self.root), [])

        # The same user turn then answers the question and emits a valid tag:
        # normal structured prefill/submit resumes despite the old turn guard.
        recovered = self.stop_decision(
            session,
            [
                {"type": "USER_INPUT", "content": "请给我完整方案"},
                {"type": "PLANNER_RESPONSE", "content": lead_in},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "先向你确认边界。",
                    "tool_calls": [{"name": "ask_question", **ask_args(1)}],
                },
                {
                    "type": "TOOL_RESPONSE",
                    "status": "DONE",
                    "content": ANSWER_HEADER + "A1: 按方案 A 取舍",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "content": suggestion("按确认的边界推进实施", gate="auto"),
                },
            ],
        )
        self.assertEqual(recovered["decision"], "allow")
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertIn("--enter", sends[0])
        self.assertEqual(text_argument(sends[0]), "按确认的边界推进实施")

        # A new USER_INPUT is a new user turn: PreInvocation advances the turn
        # identity, so a later dangling lead-in is protected again.
        previous_turn = read_state(self.state, session)["continued_unasked_turn_id"]
        self.pre(session, "再确认一个边界")
        later = self.stop(
            session,
            "",
            steps=[
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "继续说明。\n\n请确认以下 1 个问题：",
                }
            ],
        )
        self.assertEqual(later.returncode, 0, later.stderr)
        self.assertEqual(json.loads(later.stdout)["decision"], "continue")
        self.assertNotEqual(
            read_state(self.state, session)["continued_unasked_turn_id"],
            previous_turn,
        )

    def test_unasked_question_guard_allows_plain_and_tagged_prose(self) -> None:
        # Failure means ordinary prose or a valid tagged suggestion is
        # mistaken for a dangling question lead-in and force-continued.
        plain = self.stop_decision(
            "c-plain-prose",
            [
                {"type": "USER_INPUT", "content": "开始"},
                {"type": "PLANNER_RESPONSE", "content": "方案已就绪。"},
            ],
        )
        self.assertEqual(plain["decision"], "allow")
        self.assertIn(
            '"event": "stop_invalid_tag", "cid": "c-plain-prose", "reason": "missing_tag"',
            (self.state / "pilot.log").read_text(encoding="utf-8"),
        )

        tagged = self.stop_decision(
            "c-tagged-colon",
            [
                {"type": "USER_INPUT", "content": "开始"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "范围说明：只改本模块。\n\n"
                    + suggestion("继续推进实施", gate="pause"),
                },
            ],
        )
        self.assertEqual(tagged["decision"], "allow")
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertNotIn("--enter", sends[0])
        self.assertEqual(text_argument(sends[0]), "继续推进实施")
        self.assertNotIn(
            '"event": "stop_continue_unasked_question"',
            (self.state / "pilot.log").read_text(encoding="utf-8"),
        )

        # An unclosed fenced block ending in `:` is code, not a lead-in.
        fenced = self.stop_decision(
            "c-unclosed-fence",
            [
                {"type": "USER_INPUT", "content": "开始"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "代码如下：\n```python\nif ready:",
                },
            ],
        )
        self.assertEqual(fenced["decision"], "allow")
        self.assertNotIn(
            "continued_unasked_turn_id", read_state(self.state, "c-unclosed-fence")
        )
        self.assertIn(
            '"event": "stop_invalid_tag", "cid": "c-unclosed-fence", "reason": "missing_tag"',
            (self.state / "pilot.log").read_text(encoding="utf-8"),
        )

    def test_unasked_question_guard_fails_closed_when_state_cannot_persist(self) -> None:
        # Failure means an unwritable state directory loses the durable
        # per-user-turn guard yet still returns "continue", allowing a loop.
        session = "c-state-fail"
        steps = [
            {"type": "USER_INPUT", "content": "请给我完整方案"},
            {"type": "PLANNER_RESPONSE", "content": "请确认以下 2 个问题："},
        ]
        seeded = self.stop_decision(session, steps, continuation_active=True)
        self.assertEqual(seeded["decision"], "allow")
        self.assertTrue(state_path(self.state, session).is_file())

        # The lock and log files already exist and stay writable; only new
        # files (the state temp file) fail, so the hook can still log why.
        self.state.chmod(0o555)
        try:
            decision = self.stop_decision(session, steps)
        finally:
            self.state.chmod(0o755)
        self.assertEqual(decision["decision"], "allow")
        self.assertNotIn(
            "continued_unasked_turn_id", read_state(self.state, session)
        )
        self.assertIn(
            f'"event": "stop_continue_state_failed", "cid": "{session}"',
            (self.state / "pilot.log").read_text(encoding="utf-8"),
        )

    def test_unasked_question_guard_fails_closed_without_complete_content(self) -> None:
        # Failure means incomplete or malformed transcript evidence (a
        # truncated field or non-list tool_calls) is trusted as proof that the
        # model meant to ask, fabricating a continuation from an unknown state.
        cases = (
            (
                "content",
                {
                    "content": "请确认以下 2 个问题：",
                    "truncated_fields": ["content"],
                },
            ),
            (
                "tool-calls-empty",
                {
                    "content": "请确认以下 2 个问题：",
                    "tool_calls": [],
                    "truncated_fields": ["tool_calls"],
                },
            ),
            (
                "tool-calls-omitted",
                {
                    "content": "请确认以下 2 个问题：",
                    "truncated_fields": ["tool_calls"],
                },
            ),
            (
                "tool-calls-string",
                {
                    "content": "请确认以下 2 个问题：",
                    "tool_calls": "truncated",
                    "truncated_fields": ["tool_calls"],
                },
            ),
            (
                "tool-calls-empty-string",
                {
                    "content": "请确认以下 2 个问题：",
                    "tool_calls": "",
                },
            ),
        )
        log_path = self.state / "pilot.log"
        for label, fields in cases:
            with self.subTest(case=label):
                session = f"c-truncated-{label}"
                decision = self.stop_decision(
                    session,
                    [
                        {"type": "USER_INPUT", "content": "开始"},
                        {"type": "PLANNER_RESPONSE", **fields},
                    ],
                )
                self.assertEqual(decision["decision"], "allow")
                self.assertNotIn(
                    "continued_unasked_turn_id", read_state(self.state, session)
                )
                self.assertIn(
                    f'"event": "stop_invalid_tag", "cid": "{session}", '
                    '"reason": "missing_tag"',
                    log_path.read_text(encoding="utf-8"),
                )

    def test_unasked_question_guard_is_silent_for_dispatched_workers(self) -> None:
        # Failure means a worker turn ending on a colon is force-continued or
        # writes session state even though workers never run the pilot.
        steps = [
            {
                "type": "USER_INPUT",
                "content": "Task ID: task_abc123\nDispatch ID: disp_abc123",
            },
            {"type": "PLANNER_RESPONSE", "content": "请确认以下 2 个问题："},
        ]
        for label, conversation_id, extra_env in (
            ("preamble", "c-worker-lead", None),
            ("env", "c-worker-env", {"ORCA_TASK_ID": "task_abc123"}),
        ):
            with self.subTest(case=label):
                decision = self.stop_decision(
                    conversation_id, steps, extra_env=extra_env
                )
                self.assertEqual(decision["decision"], "allow")
                self.assertFalse(state_path(self.state, conversation_id).exists())
        log_path = self.state / "pilot.log"
        if log_path.is_file():
            self.assertNotIn(
                "stop_continue_unasked_question",
                log_path.read_text(encoding="utf-8"),
            )

    def test_unasked_question_guard_respects_mode_off(self) -> None:
        # Failure means switching the pilot off still force-continues a turn.
        self.pre("c-mode-off-lead", ",mode off")
        result = self.stop(
            "c-mode-off-lead",
            "",
            steps=[{"type": "PLANNER_RESPONSE", "content": "请确认以下 2 个问题："}],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"decision": "allow"})
        self.assertNotIn(
            "continued_unasked_turn_id", read_state(self.state, "c-mode-off-lead")
        )
        self.assertNotIn(
            '"event": "stop_continue_unasked_question", "cid": "c-mode-off-lead"',
            (self.state / "pilot.log").read_text(encoding="utf-8"),
        )

    def test_trailing_tag_ignores_markdown_and_earlier_tag_examples(self) -> None:
        # Failure means human formatting or documentation can override execution.
        prompt = "检查 `src/**/*.py`，保留 2**3 与内联 `code`"
        examples = (
            "正文提及 `<!-- pilot: scene=NONE -->`。\n",
            "```html\n<!-- pilot: scene=NONE -->\n```\n",
            "**下一步建议：**\n- **,1**：忽略这段展示文本\n- **,2**：展示备选\n",
        )
        for index, prose in enumerate(examples):
            session = f"c-prose-{index}"
            self.stop(session, prose + suggestion(prompt, alt="暂停确认", gate="pause"))
            sends = send_calls(self.root)
            self.assertEqual(len(sends), index + 1)
            self.assertEqual(text_argument(sends[-1]), prompt)
            self.assertNotIn("--enter", sends[-1])
            state = read_state(self.state, session)
            self.assertEqual([(item["index"], item["prompt"]) for item in state["candidates"]],
                             [(1, prompt), (2, "暂停确认")])
            self.assertIn("暂停确认", self.injection(self.pre(session, ",2")))

    def test_runtime_accepts_legacy_tags_and_recovery_command(self) -> None:
        """Failure means a session opened before the rename stalls on its old prompt.

        resident-fact: admission: during the one-way rename, the installed
        runtime still accepts pre-migration ``autopilot`` suggestion tags and
        the ``,autopilot recover`` command.
        """
        legacy = suggestion("继续推进实施").replace("<!-- pilot:", "<!-- autopilot:")
        self.stop("c-legacy-tag", legacy)
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertIn("--enter", sends[0])
        self.assertEqual(text_argument(sends[0]), "继续推进实施")

        self.state.mkdir(parents=True, exist_ok=True)
        for index, command in enumerate((",pilot recover", ",autopilot recover")):
            conversation = f"c-recover-{index}"
            path = state_path(self.state, conversation)
            path.write_text("{broken", encoding="utf-8")
            message = self.injection(self.pre(conversation, command))
            self.assertIn("已恢复", message)
            self.assertEqual(read_json(path)["conversation_id"], conversation)

    def test_structured_json_tag_selects_candidates(self) -> None:
        tag = json.dumps(
            {
                "scene": "plan-and-orchestrate",
                "gate": "auto",
                "1": "继续推进实施",
                "2": "先暂停确认",
            },
            ensure_ascii=False,
        )
        self.stop(
            "c-json-tag",
            "方案已就绪。\n\n"
            "- **,1（主推）**：继续推进实施\n"
            "- **,2（备选）**：先暂停确认\n"
            f"<!-- pilot: {tag} -->",
        )
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertIn("--enter", sends[0])
        self.assertEqual(text_argument(sends[0]), "继续推进实施")
        state = read_state(self.state, "c-json-tag")
        self.assertEqual(state["scene"], "plan-and-orchestrate")
        self.assertEqual(
            [(item["index"], item["prompt"]) for item in state["candidates"]],
            [(1, "继续推进实施"), (2, "先暂停确认")],
        )

    def test_comma_separated_tag_and_primary_candidate_expansion(self) -> None:
        # Legacy key=value candidate tags are rejected; only JSON tags execute candidates.
        self.stop(
            "c-legacy-kv-rejected",
            "<!-- pilot: scene=architecture-re-review, gate=auto, 1='继续推进实施：先补边界测试' -->",
        )
        self.assertEqual(send_calls(self.root), [])
        self.assertEqual(read_state(self.state, "c-legacy-kv-rejected")["candidates"], [])

        tag = json.dumps(
            {
                "scene": "architecture-re-review",
                "gate": "auto",
                "1": "继续推进实施：先补边界测试",
            },
            ensure_ascii=False,
        )
        self.stop(
            "c-primary-expand",
            "复审完成。\n\n"
            "💡 **下一步建议 ,1（已自动预填，按 Enter 或输 ,1 发送；"
            "输 ,2 切备选）**：继续推进实施：先补边界测试\n"
            f"<!-- pilot: {tag} -->",
        )
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertEqual(text_argument(sends[0]), "继续推进实施：先补边界测试")
        state = read_state(self.state, "c-primary-expand")
        self.assertEqual(state["scene"], "architecture-re-review")
        self.assertEqual(state["gate_action"], "auto")

        message = self.injection(self.pre("c-primary-expand", ",1 先补边界测试"))
        self.assertIn("继续推进实施：先补边界测试", message)
        self.assertIn("先补边界测试", message)
        self.assertEqual(read_state(self.state, "c-primary-expand")["candidates"], [])

    def test_tag_candidates_are_authoritative_and_aliases_fail_closed(self) -> None:
        # Failure means a conflicting alias or malformed payload becomes executable.
        valid = {"scene": "plan-and-orchestrate", "gate": "pause", "1": "推进", "2": "推进", "3": "暂停"}
        self.stop("c-tag-only", "<!-- pilot: " + json.dumps(valid) + " -->")
        self.assertEqual(text_argument(send_calls(self.root)[0]), "推进")
        self.assertEqual([(item["index"], item["prompt"]) for item in read_state(self.state, "c-tag-only")["candidates"]],
                         [(1, "推进"), (3, "暂停")])
        cases = [
            ({**valid, "prompt": "另一个主推"}, "conflicting_prompt"),
            ({**valid, "alt": "另一个备选"}, "duplicate_alternative"),
            ({**valid, "1": ""}, "missing_prompt"),
            ({**valid, "1": 7}, "invalid_json"),
            ({**valid, "1": ["推进"]}, "invalid_json"),
            ({**valid, "stage": "other"}, "conflicting_scene"),
            ({**valid, "action": "auto"}, "conflicting_gate"),
            ({**valid, "unexpected": "value"}, "unknown_field"),
        ]
        for index, (fields, reason) in enumerate(cases):
            session = f"c-invalid-fields-{index}"
            self.stop(session, "<!-- pilot: " + json.dumps(fields) + " -->")
            self.assertEqual(len(send_calls(self.root)), 1)
            log = (self.state / "pilot.log").read_text(encoding="utf-8")
            self.assertIn(f'"cid": "{session}", "reason": "{reason}"', log)
        for index, (body, reason) in enumerate((
            ('{"scene":"NONE","SCENE":"NONE"}', "duplicate_field"),
            ('{"scene":"NONE",}', "invalid_json"),
            ('scene=NONE scene=NONE', "invalid_json"),
            ('scene=plan-and-orchestrate gate=pause 1="推进"', "invalid_json"),
        )):
            session = f"c-malformed-{index}"
            self.stop(session, "<!-- pilot: " + body + " -->")
            self.assertEqual(len(send_calls(self.root)), 1)
            self.assertEqual(read_state(self.state, session)["candidates"], [])
            log = (self.state / "pilot.log").read_text(encoding="utf-8")
            self.assertIn(f'"cid": "{session}", "reason": "{reason}"', log)
        for index, body in enumerate(('{"scene":"NONE"}', 'scene=NONE')):
            self.stop(f"c-none-{index}", "<!-- pilot: " + body + " -->")
            self.assertEqual(len(send_calls(self.root)), 1)

    def test_prompt_literals_survive_parsing(self) -> None:
        # Failure means structured text is modified by presentation cleanup or comment splitting.
        prompts = (
            "仅检查 src/**/*.py 与 2**3 的差异",
            "`继续推进`",
            "第一行\n第二行：\"原样\"",
            "Search for <!--secret--> and keep --> literal",
            '排查 <!-- pilot: {"scene": "NONE"} --> 标签解析',
        )
        for index, prompt in enumerate(prompts):
            self.stop(f"c-literal-{index}", suggestion(prompt, alt="备选 <!--alt--> -->", gate="pause") + " \n")
            sends = send_calls(self.root)
            self.assertEqual(len(sends), index + 1)
            self.assertEqual(text_argument(sends[-1]), prompt)
            state = read_state(self.state, f"c-literal-{index}")
            self.assertEqual(
                [(item["index"], item["prompt"]) for item in state["candidates"]],
                [(1, prompt), (2, "备选 <!--alt--> -->")],
            )
        self.stop("c-not-trailing", suggestion("不执行") + "\n这是后续正文")
        self.stop("c-no-tag-prompt", "主推：不执行\n<!-- pilot: scene=plan-and-orchestrate gate=pause -->")
        self.assertEqual(len(send_calls(self.root)), len(prompts))

    def test_earlier_ask_question_blocks_later_suggestion(self) -> None:
        steps = [
            {"type": "USER_INPUT", "content": "怎么办"},
            {
                "type": "PLANNER_RESPONSE",
                "content": "需要确认。",
                "tool_calls": [{"name": "ask_question", **ask_args(1)}],
            },
            {
                "type": "PLANNER_RESPONSE",
                "content": suggestion("继续推进", gate="auto"),
            },
        ]
        self.stop("c-ask-earlier", "", steps=steps)
        self.assertEqual(send_calls(self.root), [])

    def test_same_turn_answered_ask_question_allows_the_suggestion(self) -> None:
        # Failure means a synchronous question answered inside the same turn
        # still freezes the suggestion the model produced after the answer.
        cases = (
            (
                "ask-question",
                [{"name": "ask_question", **ask_args(2)}],
                [
                    {
                        "type": "TOOL_RESPONSE",
                        "status": "DONE",
                        "content": ANSWER_HEADER
                        + "A1: 选方案 A\n补充：先补回归测试\nA2: 同意继续",
                    }
                ],
            ),
            (
                "ask-user-question",
                [{"name": "AskUserQuestion", **ask_args(1)}],
                [
                    {
                        "type": "GENERIC",
                        "status": "DONE",
                        "content": ANSWER_HEADER + '{"answers": {"q1": "选方案 A"}}',
                    }
                ],
            ),
            (
                "request-user-input",
                [{"name": "request_user_input", **ask_args(1)}],
                [
                    {
                        "type": "TOOL_RESPONSE",
                        "status": "DONE",
                        "content": ANSWER_HEADER
                        + '{"answers": {"q1": {"answers": ["选方案 A"]}}}',
                    }
                ],
            ),
            (
                "parallel",
                [{"name": "run_command"}, {"name": "ask_question", **ask_args(1)}],
                [
                    {"type": "GENERIC", "status": "DONE", "content": "OK"},
                    {
                        "type": "TOOL_RESPONSE",
                        "status": "DONE",
                        "content": ANSWER_HEADER + "A1: 选方案 A",
                    },
                ],
            ),
        )
        for label, tool_calls, responses in cases:
            for gate, enter in (("pause", False), ("auto", True)):
                with self.subTest(case=label, gate=gate):
                    session = f"c-answered-{label}-{gate}"
                    steps = [
                        {"type": "USER_INPUT", "content": "选哪个方案"},
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": "需要你确认方案。",
                            "tool_calls": tool_calls,
                        },
                        *responses,
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": suggestion(
                                "按方案 A 推进", alt="先补回归测试", gate=gate
                            ),
                        },
                    ]
                    before = len(send_calls(self.root))
                    self.stop(session, "", steps=steps)
                    sends = send_calls(self.root)[before:]
                    self.assertEqual(len(sends), 1)
                    self.assertEqual("--enter" in sends[0], enter)
                    self.assertEqual(text_argument(sends[0]), "按方案 A 推进")
                    state = read_state(self.state, session)
                    self.assertEqual(
                        [item["index"] for item in state["candidates"]], [1, 2]
                    )
                    self.assertEqual(state["gate_action"], gate)
                    log = (self.state / "pilot.log").read_text(encoding="utf-8")
                    self.assertNotIn(
                        f'"event": "stop_waiting_ask_question", "cid": "{session}"',
                        log,
                    )

    def test_duration_metadata_header_settles_and_strips_prefix_only(self) -> None:
        """Tool-response metadata headers strip only leading Created/Completed/Duration lines.

        Failure means CLI receipts carrying `Duration:` misclassify answered
        questions as invalid receipts (blocking suggestions or locking OSC 7501),
        or prefix stripping corrupts multi-line answers that mention header names.
        resident-fact: ask-question: 前置 Created At/Completed At/Duration 头在
        三种提问工具上正常结算；仅剥离头部前缀以保留正文内同名行，纯头部仍判
        empty_answer，前置非头文本仍判 invalid_answer_receipt。
        """
        duration_header = (
            "Created At: 2026-12-06T00:20:44+08:00\n"
            "Completed At: 2026-12-06T00:26:57+08:00\n"
            "Duration: 6m13s\n"
        )
        tool_cases = (
            ("ask-question", "ask_question", duration_header + "A1: 选方案 A"),
            (
                "ask-user-question",
                "AskUserQuestion",
                duration_header + '{"answers": {"q1": "选方案 A"}}',
            ),
            (
                "request-user-input",
                "request_user_input",
                duration_header + '{"answers": {"q1": {"answers": ["选方案 A"]}}}',
            ),
        )
        for label, tool, receipt in tool_cases:
            for outcome, final_text, expected_sends, expected_enter, expected_osc in (
                ("auto", suggestion("按方案 A 推进", gate="auto"), 1, True, ""),
                (
                    "pause",
                    suggestion("按方案 A 推进", gate="pause"),
                    1,
                    False,
                    runtime.OSC_7501_WAITING_QUESTION,
                ),
                (
                    "none",
                    '已完成确认。\n<!-- pilot: {"scene": "NONE"} -->',
                    0,
                    None,
                    runtime.OSC_7501_DONE,
                ),
            ):
                with self.subTest(tool=label, outcome=outcome):
                    session = f"c-duration-{label}-{outcome}"
                    target = self.root / f"osc-{session}.log"
                    steps = [
                        {"type": "USER_INPUT", "content": "选哪个方案"},
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": "需要你确认方案。",
                            "tool_calls": [{"name": tool, **ask_args(1)}],
                        },
                        {"type": "TOOL_RESPONSE", "status": "DONE", "content": receipt},
                        {"type": "PLANNER_RESPONSE", "content": final_text},
                    ]
                    before = len(send_calls(self.root))
                    result = self.stop(
                        session,
                        "",
                        steps=steps,
                        extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    sends = send_calls(self.root)[before:]
                    self.assertEqual(len(sends), expected_sends)
                    if expected_enter is not None:
                        self.assertEqual("--enter" in sends[0], expected_enter)
                    emitted = target.read_text(encoding="utf-8") if target.exists() else ""
                    self.assertEqual(emitted, expected_osc)
                    log = (self.state / "pilot.log").read_text(encoding="utf-8")
                    self.assertNotIn(
                        f'"event": "stop_waiting_ask_question", "cid": "{session}"',
                        log,
                    )

        # Prefix-only stripping preserves header-like lines inside a multi-line answer.
        multiline_receipt = (
            duration_header
            + "\nA1: 按方案 A 推进\nDuration: 5s\nCreated At: 2026-01-01\n"
        )
        body_lines = runtime._answer_body_lines(multiline_receipt)
        self.assertEqual(
            body_lines,
            ["A1: 按方案 A 推进", "Duration: 5s", "Created At: 2026-01-01"],
        )
        self.assertEqual(
            runtime._numbered_answers(body_lines),
            {1: "按方案 A 推进\nDuration: 5s\nCreated At: 2026-01-01"},
        )
        session = "c-duration-multiline"
        target = self.root / f"osc-{session}.log"
        before = len(send_calls(self.root))
        result = self.stop(
            session,
            "",
            steps=[
                {"type": "USER_INPUT", "content": "确认细节"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "请确认。",
                    "tool_calls": [{"name": "ask_question", **ask_args(1)}],
                },
                {
                    "type": "TOOL_RESPONSE",
                    "status": "DONE",
                    "content": multiline_receipt,
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "content": '已记录。\n<!-- pilot: {"scene": "NONE"} -->',
                },
            ],
            extra_env={"THE_PILOT_OSC_TARGET": str(target)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(send_calls(self.root)), before)
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE)

        # Header-only with Duration still triggers empty_answer; prose before A1
        # still triggers invalid_answer_receipt (both closed -> OSC_7501_DONE).
        for label, bad_content, expected_reason in (
            ("header-only-duration", duration_header + "\n", "empty_answer"),
            (
                "prose-before-a1",
                duration_header + "用户取消了提问\nA1: 选方案 A",
                "invalid_answer_receipt",
            ),
        ):
            with self.subTest(case=label):
                session = f"c-duration-{label}"
                target = self.root / f"osc-{session}.log"
                before = len(send_calls(self.root))
                result = self.stop(
                    session,
                    "",
                    steps=[
                        {"type": "USER_INPUT", "content": "选哪个方案"},
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": "需要你确认方案。",
                            "tool_calls": [{"name": "ask_question", **ask_args(1)}],
                        },
                        {
                            "type": "TOOL_RESPONSE",
                            "status": "DONE",
                            "content": bad_content,
                        },
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": suggestion("按方案 A 推进", gate="auto"),
                        },
                    ],
                    extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(send_calls(self.root)), before)
                self.assertEqual(
                    target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE
                )
                events = [
                    json.loads(line)
                    for line in (self.state / "pilot.log")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                matched = [
                    item
                    for item in events
                    if item.get("event") == "stop_waiting_ask_question"
                    and item.get("cid") == session
                ]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["reason"], expected_reason)
                self.assertIs(matched[0]["picker_open"], False)

    def test_compact_transcript_hydrates_truncated_tool_calls(self) -> None:
        # Failure means a compact transcript hides the question count, so a
        # partial answer is settled as if every question had been answered.
        user_line = json.dumps(
            {"type": "USER_INPUT", "content": "选哪个方案"}, ensure_ascii=False
        )

        def full_lines(tool: str) -> list[str]:
            return [
                user_line,
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "需要你确认方案。",
                        "tool_calls": [{"name": tool, "args": ask_args(2)["args"]}],
                    },
                    ensure_ascii=False,
                ),
            ]

        partial_cases = (
            ("ask-question", "ask_question", "A1: 选方案 A"),
            (
                "ask-user-question",
                "AskUserQuestion",
                '{"answers": {"q1": "选方案 A"}}',
            ),
        )
        for label, tool, receipt in partial_cases:
            with self.subTest(case=label, hydration="partial"):
                session = f"c-compact-partial-{label}"
                self.stop_compact(
                    session,
                    tool=tool,
                    receipt=receipt,
                    full_lines=full_lines(tool),
                    gate="auto",
                )
                self.assertEqual(send_calls(self.root), [])
                log = (self.state / "pilot.log").read_text(encoding="utf-8")
                self.assertIn(
                    f'"event": "stop_waiting_ask_question", "cid": "{session}", '
                    '"reason": "invalid_answer_receipt"',
                    log,
                )

        answered_cases = (
            ("ask-question", "ask_question", "A1: 选方案 A\nA2: 同意继续"),
            (
                "ask-user-question",
                "AskUserQuestion",
                '{"answers": {"q1": "选方案 A", "q2": "同意继续"}}',
            ),
        )
        for index, (label, tool, receipt) in enumerate(answered_cases, start=1):
            with self.subTest(case=label, hydration="complete"):
                self.stop_compact(
                    f"c-compact-answered-{label}",
                    tool=tool,
                    receipt=receipt,
                    full_lines=full_lines(tool),
                    gate="pause",
                )
                sends = send_calls(self.root)
                self.assertEqual(len(sends), index)
                self.assertNotIn("--enter", sends[-1])
                self.assertEqual(text_argument(sends[-1]), "按方案 A 推进")

    def test_failed_compact_hydration_keeps_partial_answers_unsettled(self) -> None:
        # Failure means a question count the full transcript cannot supply is
        # inferred from the answer, so a partial answer auto-submits.
        user_line = json.dumps(
            {"type": "USER_INPUT", "content": "选哪个方案"}, ensure_ascii=False
        )
        failures = (
            ("missing", None, "transcript_full_missing"),
            ("corrupt", [user_line, "{not-json"], "transcript_full_corrupt_line"),
            (
                "mismatch",
                [user_line, json.dumps({"type": "GENERIC", "content": "x"})],
                "transcript_full_step_mismatch",
            ),
            ("short", [user_line], "transcript_full_short"),
        )
        receipts = (
            ("ask_question", "A1: 选方案 A"),
            ("AskUserQuestion", '{"answers": {"q1": "选方案 A"}}'),
        )
        for tool, receipt in receipts:
            for label, lines, event in failures:
                with self.subTest(tool=tool, case=label):
                    session = f"c-hydrate-{tool}-{label}"
                    before = len(send_calls(self.root))
                    self.stop_compact(
                        session,
                        tool=tool,
                        receipt=receipt,
                        full_lines=lines,
                        gate="auto",
                    )
                    self.assertEqual(len(send_calls(self.root)), before)
                    self.assertEqual(read_state(self.state, session)["candidates"], [])
                    log = (self.state / "pilot.log").read_text(encoding="utf-8")
                    self.assertIn(f'"event": "{event}"', log)
                    self.assertIn(
                        f'"event": "stop_waiting_ask_question", "cid": "{session}", '
                        '"reason": "tool_calls_truncated"',
                        log,
                    )

    def test_unsettled_ask_question_still_blocks_the_suggestion(self) -> None:
        # Failure means a question the user did not positively answer admits
        # prefill: every branch names its deterministic unsettled reason.
        done = {"type": "TOOL_RESPONSE", "status": "DONE"}
        numbered = ANSWER_HEADER + "A1: 选方案 A"
        ask = {"name": "ask_question", **ask_args(1)}
        structured = {"name": "AskUserQuestion", **ask_args(1)}
        cases = (
            ("missing-response", [ask], [], "missing_response"),
            (
                "status-running",
                [ask],
                [dict(done, content=numbered, status="RUNNING")],
                "status_not_done",
            ),
            (
                "status-error",
                [ask],
                [dict(done, content=numbered, status="ERROR")],
                "status_not_done",
            ),
            (
                "status-invalid",
                [ask],
                [dict(done, content=numbered, status="INVALID")],
                "status_not_done",
            ),
            (
                "missing-status",
                [ask],
                [{"type": "TOOL_RESPONSE", "content": numbered}],
                "status_not_done",
            ),
            (
                "response-error",
                [ask],
                [dict(done, content=numbered, error="boom")],
                "response_error",
            ),
            ("header-only-body", [ask], [dict(done, content=ANSWER_HEADER)], "empty_answer"),
            ("empty-body", [ask], [dict(done, content="")], "empty_answer"),
            (
                "dict-content",
                [ask],
                [dict(done, content={"answers": {"q1": "选方案 A"}})],
                "non_string_content",
            ),
            ("numeric-content", [ask], [dict(done, content=1)], "non_string_content"),
            (
                "prose-cancelled",
                [ask],
                [dict(done, content=ANSWER_HEADER + "用户取消了提问")],
                "invalid_answer_receipt",
            ),
            (
                "prose-answer",
                [structured],
                [dict(done, content=ANSWER_HEADER + "选方案 A")],
                "invalid_answer_receipt",
            ),
            (
                "empty-answers",
                [structured],
                [dict(done, content=ANSWER_HEADER + '{"answers": {}}')],
                "invalid_answer_receipt",
            ),
            (
                "empty-string-answer",
                [structured],
                [dict(done, content=ANSWER_HEADER + '{"answers": {"q1": ""}}')],
                "invalid_answer_receipt",
            ),
            (
                "empty-list-answer",
                [{"name": "request_user_input", **ask_args(1)}],
                [dict(done, content=ANSWER_HEADER + '{"answers": {"q1": []}}')],
                "invalid_answer_receipt",
            ),
            (
                "cancelled-receipt",
                [structured],
                [
                    dict(
                        done,
                        content=ANSWER_HEADER
                        + '{"cancelled": true, "answers": {"q1": "选方案 A"}}',
                    )
                ],
                "invalid_answer_receipt",
            ),
            (
                "pending-status-receipt",
                [structured],
                [
                    dict(
                        done,
                        content=ANSWER_HEADER
                        + '{"status": "pending", "answers": {"q1": "选方案 A"}}',
                    )
                ],
                "invalid_answer_receipt",
            ),
            (
                "structured-count-mismatch",
                [{"name": "AskUserQuestion", **ask_args(2)}],
                [dict(done, content=ANSWER_HEADER + '{"answers": {"q1": "选方案 A"}}')],
                "invalid_answer_receipt",
            ),
            (
                "numbered-count-mismatch",
                [{"name": "ask_question", **ask_args(2)}],
                [dict(done, content=numbered)],
                "invalid_answer_receipt",
            ),
            (
                "numbered-gap",
                [{"name": "ask_question", **ask_args(2)}],
                [dict(done, content=ANSWER_HEADER + "A1: 选方案 A\nA3: 同意继续")],
                "invalid_answer_receipt",
            ),
            (
                "content-truncated",
                [ask],
                [dict(done, content=numbered, truncated_fields=["content"])],
                "content_truncated",
            ),
            (
                "second-call-unanswered",
                [{"name": "run_command"}, {"name": "AskUserQuestion", **ask_args(1)}],
                [dict(done, content=numbered)],
                "missing_response",
            ),
            (
                "async-receipt",
                [{"name": "request_user_input_async", **ask_args(1)}],
                [dict(done, content=numbered)],
                "async_question",
            ),
            (
                "tool-calls-truncated",
                [{"name": "ask_question", **ask_args(2)}],
                [dict(done, content=numbered)],
                "tool_calls_truncated",
            ),
            (
                "missing-question-args",
                [{"name": "ask_question"}],
                [dict(done, content=numbered)],
                "invalid_question_args",
            ),
        )
        for label, tool_calls, responses, reason in cases:
            with self.subTest(case=label):
                session = f"c-unsettled-{label}"
                planner: dict = {
                    "type": "PLANNER_RESPONSE",
                    "content": "需要你确认方案。",
                    "tool_calls": tool_calls,
                }
                if label == "tool-calls-truncated":
                    planner["truncated_fields"] = ["tool_calls"]
                steps = [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    planner,
                    *responses,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": suggestion("按方案 A 推进", gate="auto"),
                    },
                ]
                before = len(send_calls(self.root))
                self.stop(session, "", steps=steps)
                self.assertEqual(len(send_calls(self.root)), before)
                self.assertEqual(read_state(self.state, session)["candidates"], [])
                log = (self.state / "pilot.log").read_text(encoding="utf-8")
                self.assertIn(
                    f'"event": "stop_waiting_ask_question", "cid": "{session}", '
                    f'"reason": "{reason}"',
                    log,
                )

    def test_pre_dispatch_invalid_sync_question_superseded_by_later_settled_retry(
        self,
    ) -> None:
        """Pre-dispatch INVALID sync questions with invalid-argument provenance do not block once retried and settled.

        Failure means a malformed synchronous question rejected before dispatch
        (`status == "INVALID"` with `invalid_question_args` or host `error`
        starting with `"invalid arguments:"`) permanently suppresses Turn Pilot
        suggestions and auto-submit even after a strictly later planner step
        retries the question and receives a settled `DONE` answer receipt.
        resident-fact: ask-question: 同回合中具明确预检参数拒绝证据（status=INVALID
        且为缺 question/空参导致的 invalid_question_args，或宿主 error 以
        "invalid arguments:" 开头）的同步提问，在被严格更晚 PLANNER_RESPONSE 中
        已正向结算的同步提问取代后，不再阻断建议与自动续推。
        """
        ask_valid = {"name": "ask_question", **ask_args(1)}
        ask_missing_question = {
            "name": "ask_question",
            "args": {"questions": [{"options": ["A", "B"]}]},
        }
        ask_empty_args = {"name": "ask_question", "args": {}}
        invalid_resp = {
            "type": "TOOL_RESPONSE",
            "status": "INVALID",
            "content": "missing required property: question",
        }
        invalid_args_error_resp = {
            "type": "TOOL_RESPONSE",
            "status": "INVALID",
            "error": "invalid arguments:\n- at '/questions/0': missing property 'options'",
            "content": "",
        }
        settled_resp = {
            "type": "TOOL_RESPONSE",
            "status": "DONE",
            "content": ANSWER_HEADER + "A1: 选方案 A",
        }
        final_reply = {
            "type": "PLANNER_RESPONSE",
            "content": suggestion("按方案 A 推进", alt="先补回归测试", gate="auto"),
        }
        cases = (
            (
                "missing-question-invalid-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "请确认方案。",
                        "tool_calls": [ask_missing_question],
                    },
                    invalid_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "重新发起确认。",
                        "tool_calls": [ask_valid],
                    },
                    settled_resp,
                    final_reply,
                ],
            ),
            (
                "empty-args-invalid-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "请确认方案。",
                        "tool_calls": [ask_empty_args],
                    },
                    invalid_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "重新发起确认。",
                        "tool_calls": [ask_valid],
                    },
                    settled_resp,
                    final_reply,
                ],
            ),
            (
                "valid-question-host-invalid-args-error-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "请确认方案。",
                        "tool_calls": [ask_valid],
                    },
                    invalid_args_error_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "重新发起确认。",
                        "tool_calls": [ask_valid],
                    },
                    settled_resp,
                    final_reply,
                ],
            ),
            (
                "multiple-invalid-retries-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次尝试。",
                        "tool_calls": [ask_missing_question],
                    },
                    invalid_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 2 次尝试。",
                        "tool_calls": [ask_empty_args],
                    },
                    invalid_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 3 次尝试。",
                        "tool_calls": [ask_valid],
                    },
                    invalid_args_error_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 4 次重试。",
                        "tool_calls": [ask_valid],
                    },
                    settled_resp,
                    final_reply,
                ],
            ),
        )
        for label, steps in cases:
            with self.subTest(case=label):
                session = f"c-invalid-retry-ok-{label}"
                before = len(send_calls(self.root))
                result = self.stop(session, "", steps=steps)
                self.assertEqual(result.returncode, 0, result.stderr)
                sends = send_calls(self.root)[before:]
                self.assertEqual(len(sends), 1)
                self.assertIn("--enter", sends[0])
                self.assertEqual(text_argument(sends[0]), "按方案 A 推进")
                state = read_state(self.state, session)
                self.assertEqual(
                    [item["index"] for item in state["candidates"]], [1, 2]
                )
                self.assertEqual(state["gate_action"], "auto")
                log = (self.state / "pilot.log").read_text(encoding="utf-8")
                self.assertNotIn(
                    f'"event": "stop_waiting_ask_question", "cid": "{session}"',
                    log,
                )

    def test_invalid_retry_safety_boundaries_still_block(self) -> None:
        """Schema-valid INVALID without provenance, unsuperseded INVALID, and non-INVALID calls continue to block.

        Failure means the pre-dispatch `INVALID` retry carve-out leaks into
        schema-valid `INVALID` responses lacking `"invalid arguments:"`
        provenance, unretried `INVALID` calls, same-step parallel calls, later
        failures after a settled answer, open pickers, or non-`INVALID`
        unsettled calls (`CANCELLED`, `CANCELED`, `ERROR`, cancel prose,
        structured cancel, missing response, truncated tool_calls, or
        `async_question`).
        resident-fact: ask-question: 无 "invalid arguments:" 证据的合法参数 INVALID、
        无后续已结算重试的 INVALID、同步骤并行 [INVALID, DONE]、先结算后
        INVALID/CANCELLED/开着选单、以及所有非 INVALID 未结算提问（含异步提问）
        均不可被后续已结算同步提问抵消，必须继续阻断。
        """
        ask_valid = {"name": "ask_question", **ask_args(1)}
        ask_missing_question = {
            "name": "ask_question",
            "args": {"questions": [{"options": ["A", "B"]}]},
        }
        ask_empty_args = {"name": "ask_question", "args": {}}
        structured = {"name": "AskUserQuestion", **ask_args(1)}
        async_call = {"name": "request_user_input_async", **ask_args(1)}
        invalid_resp = {
            "type": "TOOL_RESPONSE",
            "status": "INVALID",
            "content": "missing required property: question",
        }
        invalid_without_provenance_resp = {
            "type": "TOOL_RESPONSE",
            "status": "INVALID",
            "content": "tool execution rejected",
        }
        invalid_non_arg_error_resp = {
            "type": "TOOL_RESPONSE",
            "status": "INVALID",
            "error": "transport aborted",
            "content": "",
        }
        invalid_args_error_resp = {
            "type": "TOOL_RESPONSE",
            "status": "INVALID",
            "error": "invalid arguments:\n- at '/questions/0': missing property 'options'",
            "content": "",
        }
        settled_resp = {
            "type": "TOOL_RESPONSE",
            "status": "DONE",
            "content": ANSWER_HEADER + "A1: 选方案 A",
        }
        settled_step = {
            "type": "PLANNER_RESPONSE",
            "content": "再次确认。",
            "tool_calls": [ask_valid],
        }
        final_reply = {
            "type": "PLANNER_RESPONSE",
            "content": suggestion("按方案 A 推进", gate="auto"),
        }
        cases = (
            (
                "schema-valid-invalid-without-provenance-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [ask_valid],
                    },
                    invalid_without_provenance_resp,
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "schema-valid-invalid-non-arg-error-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [ask_valid],
                    },
                    invalid_non_arg_error_resp,
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "schema-valid-invalid-with-provenance-no-retry",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "请确认。",
                        "tool_calls": [ask_valid],
                    },
                    invalid_args_error_resp,
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "missing-question-invalid-no-retry",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "请确认。",
                        "tool_calls": [ask_missing_question],
                    },
                    invalid_resp,
                    final_reply,
                ],
                "invalid_question_args",
                False,
            ),
            (
                "invalid-empty-args-no-retry",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "请确认。",
                        "tool_calls": [ask_empty_args],
                    },
                    invalid_resp,
                    final_reply,
                ],
                "invalid_question_args",
                False,
            ),
            (
                "parallel-invalid-then-done-same-step",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "并行提问。",
                        "tool_calls": [ask_valid, ask_valid],
                    },
                    invalid_args_error_resp,
                    settled_resp,
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "parallel-done-then-invalid-same-step",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "并行提问。",
                        "tool_calls": [ask_valid, ask_empty_args],
                    },
                    settled_resp,
                    invalid_resp,
                    final_reply,
                ],
                "invalid_question_args",
                False,
            ),
            (
                "settled-then-later-invalid",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    settled_step,
                    settled_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "补充提问。",
                        "tool_calls": [ask_valid],
                    },
                    invalid_args_error_resp,
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "invalid-settled-then-cancelled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次无效提问。",
                        "tool_calls": [ask_empty_args],
                    },
                    invalid_resp,
                    settled_step,
                    settled_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "追问确认。",
                        "tool_calls": [ask_valid],
                    },
                    {"type": "TOOL_RESPONSE", "status": "CANCELLED", "content": ""},
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "invalid-settled-then-later-invalid",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次无效提问。",
                        "tool_calls": [ask_valid],
                    },
                    invalid_args_error_resp,
                    settled_step,
                    settled_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 3 次空参无效提问。",
                        "tool_calls": [ask_empty_args],
                    },
                    invalid_resp,
                    final_reply,
                ],
                "invalid_question_args",
                False,
            ),
            (
                "invalid-settled-then-open-picker",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次无效提问。",
                        "tool_calls": [ask_missing_question],
                    },
                    invalid_resp,
                    settled_step,
                    settled_resp,
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "追问确认。",
                        "tool_calls": [ask_valid],
                    },
                ],
                "missing_response",
                True,
            ),
            (
                "cancelled-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [ask_valid],
                    },
                    {"type": "TOOL_RESPONSE", "status": "CANCELLED", "content": ""},
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "canceled-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [ask_valid],
                    },
                    {"type": "TOOL_RESPONSE", "status": "CANCELED", "content": ""},
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "error-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [ask_valid],
                    },
                    {"type": "TOOL_RESPONSE", "status": "ERROR", "content": "aborted"},
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "status_not_done",
                False,
            ),
            (
                "done-cancel-prose-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [ask_valid],
                    },
                    {
                        "type": "TOOL_RESPONSE",
                        "status": "DONE",
                        "content": ANSWER_HEADER + "用户取消了提问",
                    },
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "invalid_answer_receipt",
                False,
            ),
            (
                "structured-cancelled-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [structured],
                    },
                    {
                        "type": "TOOL_RESPONSE",
                        "status": "DONE",
                        "content": ANSWER_HEADER
                        + '{"cancelled": true, "answers": {"q1": "选方案 A"}}',
                    },
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "invalid_answer_receipt",
                False,
            ),
            (
                "missing-response-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [ask_valid],
                    },
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "missing_response",
                False,
            ),
            (
                "tool-calls-truncated-done-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "第 1 次提问。",
                        "tool_calls": [ask_valid],
                        "truncated_fields": ["tool_calls"],
                    },
                    settled_resp,
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "tool_calls_truncated",
                False,
            ),
            (
                "async-question-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "异步提问。",
                        "tool_calls": [async_call],
                    },
                    settled_resp,
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "async_question",
                False,
            ),
            (
                "async-question-invalid-then-settled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "异步提问。",
                        "tool_calls": [async_call],
                    },
                    invalid_args_error_resp,
                    settled_step,
                    settled_resp,
                    final_reply,
                ],
                "async_question",
                False,
            ),
        )
        for label, steps, expected_reason, expected_picker_open in cases:
            with self.subTest(case=label):
                session = f"c-invalid-retry-block-{label}"
                target = self.root / f"osc-{session}.log"
                before = len(send_calls(self.root))
                result = self.stop(
                    session,
                    "",
                    steps=steps,
                    extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(send_calls(self.root)), before)
                self.assertEqual(read_state(self.state, session)["candidates"], [])
                expected_osc = (
                    runtime.OSC_7501_WAITING_QUESTION
                    if expected_picker_open
                    else runtime.OSC_7501_DONE
                )
                self.assertEqual(target.read_text(encoding="utf-8"), expected_osc)
                events = [
                    json.loads(line)
                    for line in (self.state / "pilot.log")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                matched = [
                    item
                    for item in events
                    if item.get("event") == "stop_waiting_ask_question"
                    and item.get("cid") == session
                ]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["reason"], expected_reason)
                self.assertIs(matched[0]["picker_open"], expected_picker_open)

    def test_single_candidate_tag_may_omit_the_alternative(self) -> None:
        # Failure means the documented single-candidate tag shape is rejected
        # instead of pre-filling the structured primary.
        self.stop(
            "c-single-tag",
            "方案已就绪。\n\n"
            "💡 **下一步建议 ,1（已自动预填，按 Enter 或输 ,1 发送）**：按方案 A 推进\n"
            '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "pause", '
            '"1": "按方案 A 推进"} -->',
        )
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertNotIn("--enter", sends[0])
        self.assertEqual(text_argument(sends[0]), "按方案 A 推进")
        state = read_state(self.state, "c-single-tag")
        self.assertEqual([item["index"] for item in state["candidates"]], [1])

    def test_incomplete_transcript_never_auto_submits(self) -> None:
        transcript = self.root / "bad-transcript.jsonl"
        transcript.write_text(
            "{not-json}\n"
            + json.dumps({"type": "USER_INPUT", "content": "开始"})
            + "\n"
            + json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "content": suggestion("继续推进", gate="auto"),
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-bad-transcript",
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(send_calls(self.root), [])
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("stop_transcript_incomplete", log)

    def test_ambiguous_or_mismatched_terminal_never_writes(self) -> None:
        self.stop(
            "c-terminal-ambiguous",
            suggestion("继续推进", gate="auto"),
            extra_env={"FAKE_TERMINAL_COUNT": "2"},
        )
        self.stop(
            "c-terminal-mismatch",
            suggestion("继续推进", gate="auto"),
            extra_env={"FAKE_WORKTREE_PATH": str(self.root / "other-workspace")},
        )
        self.assertEqual(send_calls(self.root), [])

    def test_explicit_handle_without_workspace_never_writes(self) -> None:
        transcript = write_transcript(
            self.root,
            "no-workspace.jsonl",
            [
                {"type": "USER_INPUT", "content": "开始"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": suggestion("继续推进", gate="auto"),
                },
            ],
        )
        result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-no-workspace",
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
            ),
            extra_env={"ORCA_TERMINAL_HANDLE": "term_test"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(send_calls(self.root), [])
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("terminal_workspace_missing", log)

    def test_duplicate_stop_for_same_turn_submits_once(self) -> None:
        """Failure means a repeated Stop can repeat the Enter for the same turn.

        resident-fact: settlement: both accepted and rejected sends consume
        the unique delivery attempt for their Stop turn.
        """
        for accepted in ("1", "0"):
            with self.subTest(accepted=accepted):
                cid = f"same-turn-{accepted}"
                transcript = write_transcript(
                    self.root,
                    f"transcript-{cid}.jsonl",
                    [
                        {"type": "USER_INPUT", "content": "开始"},
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": suggestion("继续推进", gate="auto"),
                        },
                    ],
                )
                body = payload(
                    cid,
                    transcriptPath=str(transcript),
                    terminationReason="NO_TOOL_CALL",
                    fullyIdle=True,
                    workspacePaths=[str(self.workspace)],
                )
                previous_sends = len(send_calls(self.root))
                for _ in range(2):
                    result = run_engine(
                        self.root, self.gemini, self.state, "hook", "--event", "Stop",
                        stdin=body, extra_env={"FAKE_SEND_ACCEPTED": accepted},
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(send_calls(self.root)), previous_sends + 1)
                expected_status = "accepted" if accepted == "1" else "rejected"
                self.assertEqual(read_state(self.state, cid)["delivery_status"], expected_status)

    def test_unknown_delivery_freezes_until_manual_input(self) -> None:
        self.stop(
            "c-unknown",
            suggestion("继续推进", gate="auto"),
            extra_env={"FAKE_SEND_RESULT": "invalid"},
        )
        state = read_state(self.state, "c-unknown")
        self.assertEqual(state["delivery_status"], "unknown")
        self.assertEqual(state["consecutive_auto_turns"], 1)

        self.stop("c-unknown", suggestion("继续推进", gate="auto"))
        self.assertEqual(len(send_calls(self.root)), 1)

        self.pre("c-unknown", "我自己接手")
        state = read_state(self.state, "c-unknown")
        self.assertEqual(state["delivery_status"], "cleared")
        self.assertEqual(state["consecutive_auto_turns"], 0)
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("delivery_state_cleared", log)

        self.stop("c-unknown", suggestion("继续推进", gate="auto"))
        self.assertEqual(len(send_calls(self.root)), 2)

    def test_candidate_index_uses_structured_number(self) -> None:
        text = (
            "方案已就绪。\n\n💡 下一步建议：主推方案\n"
            "↳ 备选 ,3：第三方案\n"
            '<!-- pilot: {"scene":"plan-and-orchestrate","gate":"pause","1":"主推方案","3":"第三方案"} -->'
        )
        self.pre("c-cand-missing", "开始")
        self.stop("c-cand-missing", text)
        self.assertEqual(self.injection(self.pre("c-cand-missing", ",2")), "")
        self.assertEqual(read_state(self.state, "c-cand-missing")["candidates"], [])

        self.pre("c-cand-third", "开始")
        self.stop("c-cand-third", text)
        self.assertIn("第三方案", self.injection(self.pre("c-cand-third", ",3")))

    def test_plain_input_invalidates_candidates(self) -> None:
        self.pre("c-clear", "开始")
        self.stop("c-clear", suggestion("主推", alt="备选", gate="pause"))
        self.assertEqual(json.loads(self.pre("c-clear", "换一个方向").stdout), {})
        self.assertEqual(read_state(self.state, "c-clear")["candidates"], [])
        self.assertEqual(json.loads(self.pre("c-clear", ",2").stdout), {})

    def test_set_alias_updates_canonical_command_and_survives_upgrade(self) -> None:
        apply_profile(
            self.root,
            self.gemini,
            "--profile",
            json.dumps(
                {
                    "shortcuts": {
                        "custom_comma": {
                            "ts": {
                                "template": "先跑最小定向测试",
                                "aliases": [",t1"],
                            }
                        }
                    }
                },
                ensure_ascii=False,
            ),
        )
        result = run_engine(
            self.root, self.gemini, self.state, "set", ",t1", "改后的测试模板"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        profile = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(
            profile["shortcuts"]["template_overrides"]["ts"], "改后的测试模板"
        )
        config = read_json(self.gemini / CONFIG_REL)
        command = next(
            item
            for item in config["comma_commands"].values()
            if ",ts" in item["aliases"]
        )
        self.assertEqual(command["template"], "改后的测试模板")

        apply_profile(self.root, self.gemini, "--upgrade")
        config = read_json(self.gemini / CONFIG_REL)
        command = next(
            item
            for item in config["comma_commands"].values()
            if ",ts" in item["aliases"]
        )
        self.assertEqual(command["template"], "改后的测试模板")
        self.assertEqual(command["canonical_key"], "ts")

    def test_stale_stop_after_new_pre_invocation_never_sends(self) -> None:
        old_transcript = write_transcript(
            self.root,
            "old-turn.jsonl",
            [
                {"type": "USER_INPUT", "content": "turn1"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": suggestion("继续推进", gate="auto"),
                },
            ],
        )
        self.pre("c-stale", "turn1")
        self.pre("c-stale", "turn2")
        result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-stale",
                transcriptPath=str(old_transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(send_calls(self.root), [])
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("stop_stale_turn", log)

    def test_stop_requires_explicit_idle_evidence(self) -> None:
        transcript = write_transcript(
            self.root,
            "idle-evidence.jsonl",
            [
                {"type": "USER_INPUT", "content": "开始"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": suggestion("继续推进", gate="auto"),
                },
            ],
        )
        base = {
            "transcriptPath": str(transcript),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "workspacePaths": [str(self.workspace)],
        }
        missing_idle = dict(base)
        missing_idle.pop("fullyIdle")
        missing_termination = dict(base)
        missing_termination.pop("terminationReason")
        for conversation_id, fields in (
            ("c-no-idle", missing_idle),
            ("c-no-termination", missing_termination),
        ):
            result = run_engine(
                self.root,
                self.gemini,
                self.state,
                "hook",
                "--event",
                "Stop",
                stdin=payload(conversation_id, **fields),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(send_calls(self.root), [])

    def test_concurrent_profile_writers_preserve_both_changes(self) -> None:
        transcript = write_transcript(
            self.root,
            "concurrent-mode.jsonl",
            [{"type": "USER_INPUT", "content": ",mode confirm"}],
        )
        env = engine_env(self.root, self.gemini, self.state)
        engine = str(self.gemini / ENGINE_REL)
        mode_process = subprocess.Popen(
            [sys.executable, engine, "hook", "--event", "PreInvocation"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        set_process = subprocess.Popen(
            [sys.executable, engine, "set", "r", "并发模板 {arg}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        mode_stdout, mode_stderr = mode_process.communicate(
            payload(
                "c-concurrent",
                lastUserInput=",mode confirm",
                transcriptPath=str(transcript),
                workspacePaths=[str(self.workspace)],
            ),
            timeout=30,
        )
        set_stdout, set_stderr = set_process.communicate(timeout=30)
        self.assertEqual(mode_process.returncode, 0, mode_stderr or mode_stdout)
        self.assertEqual(set_process.returncode, 0, set_stderr or set_stdout)
        profile = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(profile["pilot"]["mode"], "confirm")
        self.assertEqual(
            profile["shortcuts"]["template_overrides"]["r"], "并发模板 {arg}"
        )

    def test_upgrade_and_template_set_are_serialized(self) -> None:
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        setup_process = subprocess.Popen(
            [
                sys.executable,
                str(SETUP_SCRIPT),
                "apply",
                "--upgrade",
                "--project",
            str(PROJECT_PATH),
            "--gemini-dir",
                str(self.gemini),
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=base_env(self.root),
        )
        set_process = subprocess.Popen(
            [
                sys.executable,
                str(self.gemini / ENGINE_REL),
                "set",
                "r",
                "升级并发模板 {arg}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=engine_env(self.root, self.gemini, self.state),
        )
        setup_stdout, setup_stderr = setup_process.communicate(timeout=60)
        set_stdout, set_stderr = set_process.communicate(timeout=60)
        self.assertEqual(
            setup_process.returncode, 0, setup_stderr or setup_stdout
        )
        self.assertEqual(set_process.returncode, 0, set_stderr or set_stdout)
        profile = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(
            profile["shortcuts"]["template_overrides"]["r"], "升级并发模板 {arg}"
        )

    def test_corrupt_profile_fails_closed_across_commands_and_hooks(self) -> None:
        """Verify that corrupt profile.json fails closed with exit code 2 and diagnostics across CLI commands and hooks.

        If this test fails, a corrupt profile may be treated as empty
        preferences or a hook may act without surfacing the failure.
        resident-fact: fail-closed: a corrupt profile.json makes status, mode,
        worker, sync and both hooks exit 2 with diagnostics, while the
        session's loaded worker list stays intact and nothing is sent.
        """
        self.pre("c-corrupt-profile", "初始化会话")
        loaded = read_state(self.state, "c-corrupt-profile")["loaded_worker_agents"]
        profile_path = self.gemini / PROFILE_REL
        profile_path.write_bytes(b"{broken")
        gemini_md = self.gemini / GEMINI_REL
        gemini_before = gemini_md.read_bytes()

        status = run_engine(self.root, self.gemini, self.state, "status", "--json")
        self.assertEqual(status.returncode, 2, status.stderr)
        report = json.loads(status.stdout)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("profile.json" in item for item in report["errors"]),
            report["errors"],
        )

        mode = run_engine(self.root, self.gemini, self.state, "mode", "status")
        self.assertEqual(mode.returncode, 2)
        self.assertIn("profile.json 损坏", mode.stderr)

        worker = run_engine(
            self.root, self.gemini, self.state, "worker", "status", "--json"
        )
        self.assertEqual(worker.returncode, 2)
        worker_report = json.loads(worker.stdout)
        self.assertFalse(worker_report["ok"])
        self.assertEqual(worker_report["worker_agents"], [])
        self.assertIn("profile.json", worker_report["error"])

        sync = run_engine(self.root, self.gemini, self.state, "sync")
        self.assertEqual(sync.returncode, 2)
        self.assertIn("profile.json 损坏", sync.stderr)
        self.assertEqual(gemini_md.read_bytes(), gemini_before)

        pre = self.pre("c-corrupt-profile", "继续任务")
        self.assertEqual(pre.returncode, 2)
        self.assertEqual(pre.stdout, "")
        self.assertEqual(json.loads(pre.stderr)["error"], "config_corrupt")

        stop = self.stop("c-corrupt-profile", suggestion("继续推进", gate="auto"))
        self.assertEqual(stop.returncode, 2)
        self.assertEqual(stop.stdout, "")
        self.assertEqual(json.loads(stop.stderr)["error"], "config_corrupt")

        self.assertEqual(send_calls(self.root), [])
        self.assertEqual(
            read_state(self.state, "c-corrupt-profile")["loaded_worker_agents"],
            loaded,
        )
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("pre_invocation_config_corrupt", log)
        self.assertIn("stop_config_corrupt", log)

    def test_corrupt_config_fails_closed_in_status_set_and_pre_invocation(self) -> None:
        """Verify that corrupt config.json fails closed with exit code 2 and diagnostics in status, set and PreInvocation.

        If this test fails, a corrupt config may be treated as default
        shortcuts or a failed write may proceed against unreadable data.
        resident-fact: fail-closed: a corrupt config.json makes status, set and
        PreInvocation exit 2 with diagnostics, leaves the installed config
        untouched, and preserves the session's loaded worker list.
        """
        self.pre("c-corrupt-config", "初始化会话")
        loaded = read_state(self.state, "c-corrupt-config")["loaded_worker_agents"]
        config_path = self.gemini / CONFIG_REL
        config_path.write_bytes(b"{broken")

        status = run_engine(self.root, self.gemini, self.state, "status", "--json")
        self.assertEqual(status.returncode, 2, status.stderr)
        report = json.loads(status.stdout)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("config.json" in item for item in report["errors"]),
            report["errors"],
        )

        set_result = run_engine(
            self.root, self.gemini, self.state, "set", "r", "新模板 {arg}"
        )
        self.assertEqual(set_result.returncode, 2)
        self.assertIn("config.json 损坏", set_result.stderr)
        self.assertEqual(config_path.read_bytes(), b"{broken")

        pre = self.pre("c-corrupt-config", "继续任务")
        self.assertEqual(pre.returncode, 2)
        self.assertEqual(pre.stdout, "")
        self.assertEqual(json.loads(pre.stderr)["error"], "config_corrupt")
        self.assertEqual(send_calls(self.root), [])
        self.assertEqual(
            read_state(self.state, "c-corrupt-config")["loaded_worker_agents"],
            loaded,
        )
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("pre_invocation_config_corrupt", log)

    def test_missing_profile_and_config_are_distinct_from_empty_object_and_fail_closed(self) -> None:
        """Verify that absent profile/config files are reported as missing, not as empty configuration.

        If this test fails, status, mode, worker or the hooks may silently treat
        absent installed configuration as valid empty defaults.
        resident-fact: fail-closed: an on-disk {} profile is valid ("ok"), while
        a missing profile or config reports "missing", exits 2 with null mode,
        and refuses hooks with config_missing and zero terminal sends.
        """
        profile_path = self.gemini / PROFILE_REL
        config_path = self.gemini / CONFIG_REL
        valid_profile = profile_path.read_bytes()
        write_json(profile_path, {})

        empty_profile = run_engine(
            self.root, self.gemini, self.state, "status", "--json"
        )
        self.assertEqual(empty_profile.returncode, 0, empty_profile.stderr)
        empty_report = json.loads(empty_profile.stdout)
        self.assertEqual(empty_report["profile_status"], "ok")
        self.assertTrue(empty_report["ok"])

        profile_path.unlink()
        missing_profile = run_engine(
            self.root, self.gemini, self.state, "status", "--json"
        )
        self.assertEqual(missing_profile.returncode, 2)
        report = json.loads(missing_profile.stdout)
        self.assertFalse(report["ok"])
        self.assertFalse(report["installed"])
        self.assertEqual(report["profile_status"], "missing")
        self.assertIsNone(report["mode"])
        self.assertEqual(report["worker_agents"], [])
        self.assertIsNone(report["max_consecutive_auto_turns"])

        mode = run_engine(self.root, self.gemini, self.state, "mode", "status")
        self.assertEqual(mode.returncode, 2)
        self.assertIn("未安装（缺少 profile.json）", mode.stderr)

        worker = run_engine(
            self.root, self.gemini, self.state, "worker", "status", "--json"
        )
        self.assertEqual(worker.returncode, 2)
        worker_report = json.loads(worker.stdout)
        self.assertFalse(worker_report["ok"])
        self.assertEqual(worker_report["status"], "missing")

        pre = self.pre("c-missing-profile", "继续任务")
        self.assertEqual(pre.returncode, 2)
        self.assertEqual(pre.stdout, "")
        self.assertEqual(json.loads(pre.stderr)["error"], "config_missing")
        self.assertFalse(state_path(self.state, "c-missing-profile").exists())

        stop = self.stop("c-missing-profile", suggestion("继续推进", gate="auto"))
        self.assertEqual(stop.returncode, 2)
        self.assertEqual(stop.stdout, "")
        self.assertEqual(json.loads(stop.stderr)["error"], "config_missing")
        self.assertEqual(send_calls(self.root), [])

        profile_path.write_bytes(valid_profile)
        config_path.unlink()
        missing_config = run_engine(
            self.root, self.gemini, self.state, "status", "--json"
        )
        self.assertEqual(missing_config.returncode, 2)
        config_report = json.loads(missing_config.stdout)
        self.assertFalse(config_report["installed"])
        self.assertEqual(config_report["config_status"], "missing")
        self.assertEqual(config_report["entry_shortcuts"], [])
        self.assertEqual(config_report["comma_commands"], [])

        pre = self.pre("c-missing-config", "继续任务")
        self.assertEqual(pre.returncode, 2)
        self.assertEqual(json.loads(pre.stderr)["error"], "config_missing")
        self.assertEqual(send_calls(self.root), [])

    def test_corrupt_session_recovery_requires_valid_installed_configuration(self) -> None:
        """Verify that ,pilot recover refuses a corrupt session while the installed profile is corrupt.

        If this test fails, recovery may certify automatic delivery against an
        unreadable profile or overwrite and back up a corrupt session file anyway.
        resident-fact: fail-closed: config corruption is reported before session
        recovery, leaves the corrupt session untouched, and recovery succeeds
        once the profile is valid again.
        """
        conversation_id = "c-recover-corrupt"
        session = state_path(self.state, conversation_id)
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_bytes(b"{broken")
        profile_path = self.gemini / PROFILE_REL
        valid_profile = profile_path.read_bytes()
        profile_path.write_bytes(b"{broken")

        refused = self.pre(conversation_id, ",pilot recover")
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(refused.stdout, "")
        self.assertEqual(json.loads(refused.stderr)["error"], "config_corrupt")
        self.assertEqual(session.read_bytes(), b"{broken")
        self.assertEqual(
            list(session.parent.glob(session.name + ".corrupt-*")), []
        )

        profile_path.write_bytes(valid_profile)
        recovered = self.pre(conversation_id, ",pilot recover")
        self.assertIn("状态已恢复", self.injection(recovered))
        self.assertNotEqual(session.read_bytes(), b"{broken")

    def test_unreadable_scene_fails_closed_across_commands_and_hooks(self) -> None:
        """Verify that an unreadable scene file fails closed with exit code 2 across CLI commands and hooks.

        If this test fails, routing may proceed with an incomplete scene set or
        an unreadable scene may be silently omitted from status and sync.
        resident-fact: fail-closed: an unreadable scene file makes status, sync,
        PreInvocation (including `,mode status`) and Stop exit 2, and Stop
        refuses to deliver against an incomplete scene set.
        """
        self.pre("c-scene-corrupt", "初始化会话")
        (self.gemini / SCENES_REL / "99-broken.md").mkdir()
        gemini_md = self.gemini / GEMINI_REL
        gemini_before = gemini_md.read_bytes()

        status = run_engine(self.root, self.gemini, self.state, "status", "--json")
        self.assertEqual(status.returncode, 2, status.stderr)
        report = json.loads(status.stdout)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("99-broken.md" in item for item in report["errors"]),
            report["errors"],
        )

        sync = run_engine(self.root, self.gemini, self.state, "sync")
        self.assertEqual(sync.returncode, 2)
        self.assertIn("场景文件不可读", sync.stderr)
        self.assertEqual(gemini_md.read_bytes(), gemini_before)

        pre = self.pre("c-scene-corrupt", "继续任务")
        self.assertEqual(pre.returncode, 2)
        self.assertEqual(pre.stdout, "")
        self.assertEqual(json.loads(pre.stderr)["error"], "config_corrupt")

        mode = self.pre("c-scene-corrupt", ",mode status")
        self.assertEqual(mode.returncode, 2)
        self.assertEqual(mode.stdout, "")
        self.assertEqual(json.loads(mode.stderr)["error"], "config_corrupt")

        stop = self.stop("c-scene-corrupt", suggestion("继续推进", gate="auto"))
        self.assertEqual(stop.returncode, 2)
        self.assertEqual(stop.stdout, "")
        self.assertEqual(json.loads(stop.stderr)["error"], "config_corrupt")
        self.assertEqual(send_calls(self.root), [])
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("pre_invocation_config_corrupt", log)
        self.assertIn("stop_config_corrupt", log)

    def test_hook_rejects_invalid_payload_and_internal_errors(self) -> None:
        """Verify that malformed hook payloads and internal failures exit 2 with structured JSON errors.

        If this test fails, a broken hook input or runtime bug may exit 0 as a
        fake allow/no-op instead of surfacing the failure.
        resident-fact: observability: invalid hook payloads and internal
        exceptions exit 2 with a structured JSON error instead of a fake
        allow, and both shapes are recorded in the runtime log.
        """
        malformed = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PreInvocation",
            stdin="{not json",
        )
        self.assertEqual(malformed.returncode, 2)
        self.assertEqual(malformed.stdout, "")
        failure = json.loads(malformed.stderr)
        self.assertFalse(failure["ok"])
        self.assertEqual(failure["event"], "PreInvocation")
        self.assertEqual(failure["error"], "invalid_payload")

        not_object = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin="[]",
        )
        self.assertEqual(not_object.returncode, 2)
        self.assertEqual(not_object.stdout, "")
        self.assertEqual(
            json.loads(not_object.stderr)["detail"],
            "hook payload must be a JSON object",
        )
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("payload_invalid", log)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stderr = io.StringIO()
            with mock.patch.object(runtime, "STATE_DIR", root), mock.patch.object(
                runtime, "LOG_PATH", root / "pilot.log"
            ), mock.patch.object(
                runtime.sys, "stdin", io.StringIO(payload("c-internal"))
            ), mock.patch.object(
                runtime.sys, "stderr", stderr
            ), mock.patch.object(
                runtime, "handle_pre_invocation", side_effect=RuntimeError("boom")
            ):
                code = runtime.run_hook("PreInvocation")
            self.assertEqual(code, 2)
            internal = json.loads(stderr.getvalue())
            self.assertEqual(internal["error"], "internal_error")
            self.assertIn("boom", internal["detail"])
            self.assertIn("hook_failed", (root / "pilot.log").read_text(encoding="utf-8"))

    def test_osc_pre_invocation_reports_working_once(self) -> None:
        """A turn start reports working, including for dispatched workers.

        Failure means Orca keeps the pane in an unknown state while agy is
        already working, or the frame leaks into the hook's JSON stdout.
        resident-fact: status: PreInvocation 只在控制终端发出一次
        `state=working`，与是否由 Pilot 投递无关。
        """
        target = self.root / "osc-working.log"
        result = self.pre(
            "c-osc-pre", "开始", extra_env={"THE_PILOT_OSC_TARGET": str(target)}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING)
        self.assertNotIn("\x1b]7501;", result.stdout)

        worker_target = self.root / "osc-worker.log"
        worker = self.pre(
            "c-osc-worker",
            "任务",
            extra_env={
                "THE_PILOT_OSC_TARGET": str(worker_target),
                "ORCA_TASK_ID": "task_osc",
            },
        )
        self.assertEqual(worker.returncode, 0, worker.stderr)
        self.assertEqual(
            worker_target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING
        )

    def test_osc_pre_invocation_reexec_does_not_duplicate_working(self) -> None:
        """The hot-reexec engine child stays silent so the outer hook owns the frame.

        Failure means one turn emits two working frames, which can regress the
        program activity Orca derives from the control terminal.
        resident-fact: status: 引擎热重执行时只有外层进程发出 `state=working`。
        """
        target = self.root / "osc-reexec.log"
        shim = self.root / "pilot-shim.py"
        shim.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib\n"
            "engine = pathlib.Path(os.environ['THE_PILOT_GEMINI_DIR']) / 'config/the-pilot/runtime.py'\n"
            "engine.write_text(engine.read_text() + '\\n# upgraded\\n')\n"
            "print('{\"local_source_status\": \"updated\"}')\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)
        result = self.pre(
            "c-osc-reexec",
            "开始",
            extra_env={
                "THE_PILOT_OSC_TARGET": str(target),
                "THE_PILOT_BIN": str(shim),
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING)

    def test_osc_stop_reports_done_for_settled_turns(self) -> None:
        """A settled turn with no picker or prefilled draft frees Orca mail.

        Failure means an idle agy at its composer stays invisible to Orca, so
        orchestration mail is never delivered until the user types.
        resident-fact: status: scene=NONE、mode=off、dispatched worker 与带 error
        的空闲 Stop 都发出 `state=done`。
        """
        target = self.root / "osc-done.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}

        none = self.stop(
            "c-osc-none",
            '结论 <!-- pilot: {"scene": "NONE"} -->',
            extra_env=env,
        )
        self.assertEqual(none.returncode, 0, none.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE)

        apply_profile(self.root, self.gemini, "--mode", "off")
        off = self.stop(
            "c-osc-off", suggestion("继续推进实施", gate="auto"), extra_env=env
        )
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE * 2
        )

        worker = self.stop(
            "c-osc-stop-worker",
            suggestion("继续推进实施", gate="auto"),
            extra_env={**env, "ORCA_TASK_ID": "task_osc"},
        )
        self.assertEqual(worker.returncode, 0, worker.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE * 3
        )

        error = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-osc-error",
                transcriptPath=str(self.root / "missing.jsonl"),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                error="provider failed",
            ),
            extra_env=env,
        )
        self.assertEqual(error.returncode, 0, error.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE * 4
        )

    def test_osc_stop_accepts_fully_idle_snake_case(self) -> None:
        """An idle stop is recognized from either payload spelling.

        Failure means Antigravity's snake_case idle signal is ignored and the
        pane never reports done.
        resident-fact: status: `fullyIdle` 缺失时 `fully_idle=True` 同样证明回合
        已静止并发出 `state=done`。
        """
        target = self.root / "osc-snake.log"
        transcript = write_transcript(
            self.root,
            "osc-snake.jsonl",
            [
                {"type": "USER_INPUT", "content": "开始"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": '结论 <!-- pilot: {"scene": "NONE"} -->',
                },
            ],
        )
        result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-osc-snake",
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fully_idle=True,
            ),
            extra_env={"THE_PILOT_OSC_TARGET": str(target)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE)

    def test_osc_stop_stays_working_while_the_turn_continues(self) -> None:
        """Running, continuing and auto-submitted turns never claim an idle terminal.

        Failure means a turn that is still running is advertised as done, which
        lets orchestration mail collide with the running turn or the next one.
        resident-fact: status: fullyIdle=False、continue 决策与回车成功的自动投递
        都不发出 OSC 帧。
        """
        target = self.root / "osc-working-stop.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}
        transcript = write_transcript(
            self.root,
            "osc-running.jsonl",
            [
                {"type": "USER_INPUT", "content": "开始"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": suggestion("继续推进", gate="auto"),
                },
            ],
        )
        running = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-osc-running",
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=False,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=env,
        )
        self.assertEqual(running.returncode, 0, running.stderr)
        self.assertFalse(target.exists())

        continued = self.stop(
            "c-osc-continue",
            "",
            steps=[
                {"type": "USER_INPUT", "content": "开始"},
                {"type": "PLANNER_RESPONSE", "content": "请确认以下 2 个问题："},
            ],
            extra_env=env,
        )
        self.assertEqual(continued.returncode, 0, continued.stderr)
        self.assertEqual(json.loads(continued.stdout)["decision"], "continue")
        self.assertFalse(target.exists())

        accepted = self.stop(
            "c-osc-auto", suggestion("继续推进", gate="auto"), extra_env=env
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("--enter", send_calls(self.root)[-1])
        self.assertFalse(target.exists())

    def test_osc_stop_holds_mail_for_questions_and_prefilled_drafts(self) -> None:
        """A picker or an unconfirmed composer draft reports blocked:question.

        Failure means Orca may append orchestration mail plus Enter into an open
        question picker or a gate=pause draft and submit it without consent.
        resident-fact: status: 未结算的 ask_question 与 enter=False 的预填草稿都
        发出 `state=blocked:kind=question`。
        """
        target = self.root / "osc-blocked.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}

        question = self.stop(
            "c-osc-question",
            "",
            steps=[
                {"type": "USER_INPUT", "content": "选哪个方案"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "需要你确认方案。",
                    "tool_calls": [{"name": "ask_question", **ask_args(1)}],
                },
            ],
            extra_env=env,
        )
        self.assertEqual(question.returncode, 0, question.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"), runtime.OSC_7501_WAITING_QUESTION
        )
        self.assertEqual(send_calls(self.root), [])

        pause = self.stop(
            "c-osc-pause",
            suggestion("继续推进实施", gate="pause"),
            extra_env=env,
        )
        self.assertEqual(pause.returncode, 0, pause.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            runtime.OSC_7501_WAITING_QUESTION * 2,
        )
        sends = send_calls(self.root)
        self.assertEqual(len(sends), 1)
        self.assertNotIn("--enter", sends[0])

    def test_osc_closed_unsettled_questions_block_pilot_but_emit_done(self) -> None:
        """Closed-but-unsettled questions block Turn Pilot without locking Orca mail.

        Failure means a cancelled, errored, mismatched, truncated, async, or
        superseded question poisons the pane with `blocked:kind=question` after
        the interactive picker has already closed, deadlocking orchestration mail.
        resident-fact: status: 已关闭但未正向结算的提问仍阻断建议与自动续推
        （picker_open=false），但发出 `OSC_7501_DONE` 放行编排邮件。
        """
        done = {"type": "TOOL_RESPONSE", "status": "DONE"}
        ask1 = {"name": "ask_question", **ask_args(1)}
        ask2 = {"name": "ask_question", **ask_args(2)}
        structured = {"name": "AskUserQuestion", **ask_args(1)}
        async_call = {"name": "request_user_input_async", **ask_args(1)}
        final_reply = {
            "type": "PLANNER_RESPONSE",
            "content": suggestion("按方案 A 推进", gate="auto"),
        }
        cases = (
            (
                "prose-cancelled",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "请确认。", "tool_calls": [ask1]},
                    dict(done, content=ANSWER_HEADER + "用户取消了提问"),
                    final_reply,
                ],
                "invalid_answer_receipt",
            ),
            (
                "cancelled-receipt",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "请确认。", "tool_calls": [structured]},
                    dict(
                        done,
                        content=ANSWER_HEADER
                        + '{"cancelled": true, "answers": {"q1": "选方案 A"}}',
                    ),
                    final_reply,
                ],
                "invalid_answer_receipt",
            ),
            (
                "status-error-terminal",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "请确认。", "tool_calls": [ask1]},
                    {"type": "TOOL_RESPONSE", "status": "ERROR", "content": "aborted"},
                ],
                "status_not_done",
            ),
            (
                "status-cancelled-terminal",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "请确认。", "tool_calls": [ask1]},
                    {"type": "TOOL_RESPONSE", "status": "CANCELLED", "content": ""},
                ],
                "status_not_done",
            ),
            (
                "numbered-count-mismatch",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "请确认。", "tool_calls": [ask2]},
                    dict(done, content=ANSWER_HEADER + "A1: 选方案 A"),
                    final_reply,
                ],
                "invalid_answer_receipt",
            ),
            (
                "tool-calls-truncated-done",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "请确认。",
                        "tool_calls": [ask2],
                        "truncated_fields": ["tool_calls"],
                    },
                    dict(done, content=ANSWER_HEADER + "A1: 选方案 A"),
                    final_reply,
                ],
                "tool_calls_truncated",
            ),
            (
                "async-question-no-followup",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "已发送异步提问。", "tool_calls": [async_call]},
                    dict(done, content=ANSWER_HEADER + "A1: 选方案 A"),
                ],
                "async_question",
            ),
            (
                "earlier-missing-response-superseded",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "请确认。", "tool_calls": [ask1]},
                    final_reply,
                ],
                "missing_response",
            ),
        )
        for label, steps, expected_reason in cases:
            with self.subTest(case=label):
                session = f"c-osc-closed-{label}"
                target = self.root / f"osc-closed-{label}.log"
                before = len(send_calls(self.root))
                result = self.stop(
                    session,
                    "",
                    steps=steps,
                    extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(send_calls(self.root)), before)
                self.assertEqual(read_state(self.state, session)["candidates"], [])
                self.assertEqual(
                    target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE
                )
                events = [
                    json.loads(line)
                    for line in (self.state / "pilot.log")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                matched = [
                    item
                    for item in events
                    if item.get("event") == "stop_waiting_ask_question"
                    and item.get("cid") == session
                ]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["reason"], expected_reason)
                self.assertIs(matched[0]["picker_open"], False)

    def test_osc_open_sync_picker_always_holds_mail(self) -> None:
        """Any physically open synchronous picker on the final planner step holds mail.

        Failure means Orca can press Enter into a live question picker when an
        earlier question was cancelled, when tool_calls are truncated, when a
        response is still RUNNING, or on an incomplete transcript or worker turn.
        resident-fact: status: 最终 PLANNER_RESPONSE 上无终态响应的同步提问
        （含前序取消、tool_calls 截断、RUNNING、不完整 transcript、worker 回合）
        必须发出 `OSC_7501_WAITING_QUESTION`。
        """
        ask1 = {"name": "ask_question", **ask_args(1)}
        done_cancelled = {
            "type": "TOOL_RESPONSE",
            "status": "DONE",
            "content": ANSWER_HEADER + "用户取消了提问",
        }
        coordinator_cases = (
            (
                "missing-response",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "请确认。", "tool_calls": [ask1]},
                ],
                "missing_response",
            ),
            (
                "status-running",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "请确认。", "tool_calls": [ask1]},
                    {"type": "TOOL_RESPONSE", "status": "RUNNING", "content": ""},
                ],
                "status_not_done",
            ),
            (
                "earlier-cancelled-then-open-picker",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {"type": "PLANNER_RESPONSE", "content": "第一次提问。", "tool_calls": [ask1]},
                    done_cancelled,
                    {"type": "PLANNER_RESPONSE", "content": "再次提问。", "tool_calls": [ask1]},
                ],
                "invalid_answer_receipt",
            ),
            (
                "truncated-tool-calls-open-picker",
                [
                    {"type": "USER_INPUT", "content": "选哪个方案"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "请确认。",
                        "tool_calls": [ask1],
                        "truncated_fields": ["tool_calls"],
                    },
                ],
                "tool_calls_truncated",
            ),
        )
        for label, steps, expected_reason in coordinator_cases:
            with self.subTest(case=label):
                session = f"c-osc-open-{label}"
                target = self.root / f"osc-open-{label}.log"
                before = len(send_calls(self.root))
                result = self.stop(
                    session,
                    "",
                    steps=steps,
                    extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(send_calls(self.root)), before)
                self.assertEqual(
                    target.read_text(encoding="utf-8"),
                    runtime.OSC_7501_WAITING_QUESTION,
                )
                events = [
                    json.loads(line)
                    for line in (self.state / "pilot.log")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                matched = [
                    item
                    for item in events
                    if item.get("event") == "stop_waiting_ask_question"
                    and item.get("cid") == session
                ]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["reason"], expected_reason)
                self.assertIs(matched[0]["picker_open"], True)

        # Incomplete transcript with an open synchronous picker still holds mail.
        incomplete_target = self.root / "osc-open-incomplete.log"
        incomplete_transcript = self.root / "transcript-open-incomplete.jsonl"
        incomplete_transcript.write_text(
            "{corrupt-json}\n"
            + json.dumps({"type": "USER_INPUT", "content": "选哪个方案"}, ensure_ascii=False)
            + "\n"
            + json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "请确认。",
                    "tool_calls": [ask1],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        incomplete_result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-osc-open-incomplete",
                transcriptPath=str(incomplete_transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env={"THE_PILOT_OSC_TARGET": str(incomplete_target)},
        )
        self.assertEqual(incomplete_result.returncode, 0, incomplete_result.stderr)
        self.assertEqual(
            incomplete_target.read_text(encoding="utf-8"),
            runtime.OSC_7501_WAITING_QUESTION,
        )

        # Incomplete transcript whose ask_question already reached a terminal
        # response emits done instead of holding orchestration mail.
        incomplete_closed_target = self.root / "osc-closed-incomplete.log"
        incomplete_closed_transcript = self.root / "transcript-closed-incomplete.jsonl"
        incomplete_closed_transcript.write_text(
            "{corrupt-json}\n"
            + json.dumps({"type": "USER_INPUT", "content": "选哪个方案"}, ensure_ascii=False)
            + "\n"
            + json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "请确认。",
                    "tool_calls": [ask1],
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(done_cancelled, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        incomplete_closed_result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-osc-closed-incomplete",
                transcriptPath=str(incomplete_closed_transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env={"THE_PILOT_OSC_TARGET": str(incomplete_closed_target)},
        )
        self.assertEqual(
            incomplete_closed_result.returncode, 0, incomplete_closed_result.stderr
        )
        self.assertEqual(
            incomplete_closed_target.read_text(encoding="utf-8"),
            runtime.OSC_7501_DONE,
        )

        # Dispatched worker with an open synchronous picker holds mail, while
        # a worker whose question already completed or moved on emits done.
        worker_prompt = (
            "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n"
            "Task ID: task_q123456\n"
            "Dispatch ID: ctx_q654321\n\n"
            "Execute the worker task."
        )
        duration_answer = (
            "Created At: 2026-12-06T00:20:44+08:00\n"
            "Completed At: 2026-12-06T00:26:57+08:00\n"
            "Duration: 6m13s\n"
            "A1: 选方案 A"
        )
        worker_cases = (
            (
                "worker-open-missing",
                [
                    {"type": "USER_INPUT", "content": worker_prompt},
                    {"type": "PLANNER_RESPONSE", "content": "Need confirmation.", "tool_calls": [ask1]},
                ],
                runtime.OSC_7501_WAITING_QUESTION,
            ),
            (
                "worker-open-running",
                [
                    {"type": "USER_INPUT", "content": worker_prompt},
                    {"type": "PLANNER_RESPONSE", "content": "Need confirmation.", "tool_calls": [ask1]},
                    {"type": "TOOL_RESPONSE", "status": "RUNNING", "content": ""},
                ],
                runtime.OSC_7501_WAITING_QUESTION,
            ),
            (
                "worker-answered-duration",
                [
                    {"type": "USER_INPUT", "content": worker_prompt},
                    {"type": "PLANNER_RESPONSE", "content": "Need confirmation.", "tool_calls": [ask1]},
                    {"type": "TOOL_RESPONSE", "status": "DONE", "content": duration_answer},
                    {"type": "PLANNER_RESPONSE", "content": "Worker finished."},
                ],
                runtime.OSC_7501_DONE,
            ),
            (
                "worker-cancelled-then-finished",
                [
                    {"type": "USER_INPUT", "content": worker_prompt},
                    {"type": "PLANNER_RESPONSE", "content": "Need confirmation.", "tool_calls": [ask1]},
                    done_cancelled,
                    {"type": "PLANNER_RESPONSE", "content": "Worker moved on."},
                ],
                runtime.OSC_7501_DONE,
            ),
        )
        for label, steps, expected_osc in worker_cases:
            with self.subTest(case=label):
                target = self.root / f"osc-{label}.log"
                result = self.stop(
                    f"c-{label}",
                    "",
                    steps=steps,
                    extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(target.read_text(encoding="utf-8"), expected_osc)

    def test_osc_stop_holds_mail_when_delivery_is_ambiguous(self) -> None:
        """An unknown send receipt never claims idle, and a rejection does.

        Failure means an ambiguous delivery is treated as a free composer, so
        arriving mail may be appended to the same draft, or a rejected prefill
        is held forever.
        resident-fact: status: 投递回执 unknown 时发出 blocked:question，
        明确拒绝时发出 `state=done`。
        """
        target = self.root / "osc-ambiguous.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}

        unknown = self.stop(
            "c-osc-unknown",
            suggestion("继续推进", gate="auto"),
            extra_env={**env, "FAKE_SEND_RESULT": "invalid"},
        )
        self.assertEqual(unknown.returncode, 0, unknown.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"), runtime.OSC_7501_WAITING_QUESTION
        )

        rejected = self.stop(
            "c-osc-rejected",
            suggestion("继续推进", gate="auto"),
            extra_env={**env, "FAKE_SEND_ACCEPTED": "0"},
        )
        self.assertEqual(rejected.returncode, 0, rejected.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            runtime.OSC_7501_WAITING_QUESTION + runtime.OSC_7501_DONE,
        )

    def test_osc_stale_stop_never_overwrites_active_working_status(self) -> None:
        """An obsolete Stop leaves the newer turn's working status untouched.

        Failure means a late Stop from a previous transcript can flip the pane
        to done while the newer turn is still running.
        resident-fact: status: stop_stale_turn 返回空帧，绝不覆盖新回合的
        `state=working`。
        """
        target = self.root / "osc-stale.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}
        old_transcript = write_transcript(
            self.root,
            "osc-stale-old.jsonl",
            [
                {"type": "USER_INPUT", "content": "turn1"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": suggestion("继续推进", gate="auto"),
                },
            ],
        )
        self.pre("c-osc-stale", "turn1", extra_env=env)
        self.pre("c-osc-stale", "turn2", extra_env=env)
        self.assertEqual(
            target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING * 2
        )

        stale = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-osc-stale",
                transcriptPath=str(old_transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=env,
        )
        self.assertEqual(stale.returncode, 0, stale.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING * 2
        )
        log = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertIn("stop_stale_turn", log)

    def test_stop_catches_up_newer_turn_and_clears_stale_turn_state(self) -> None:
        """A Stop for a strictly newer user turn catches up instead of stalling.

        Failure means a missed PreInvocation update (such as after agy-switch or
        mid-turn queued input) misclassifies a newer turn as stale or frozen,
        swallowing OSC 7501 done or discarding cross-turn loop state.
        resident-fact: status: incoming_index > current_index 触发
        stop_turn_caught_up，清理旧回合投递与候选，保留 loop，并输出权威
        OSC 7501 帧。
        """
        for prior_status in ("accepted", "pending"):
            with self.subTest(prior_status=prior_status):
                cid = f"c-catchup-{prior_status}"
                target = self.root / f"osc-catchup-{prior_status}.log"
                env = {"THE_PILOT_OSC_TARGET": str(target)}
                old_steps = [
                    {"type": "USER_INPUT", "content": "turn0"},
                    {"type": "PLANNER_RESPONSE", "content": "turn0 reply"},
                ]
                old_user_turn = runtime.turn_user_identity(old_steps)
                active_loop = {"wave": 1, "max_waves": 3, "goal": "收敛修复"}
                write_json(
                    state_path(self.state, cid),
                    {
                        "conversation_id": cid,
                        "current_user_turn_id": old_user_turn,
                        "last_settled_turn_id": runtime.turn_identity(old_steps),
                        "delivery_status": prior_status,
                        "delivery_request_id": "req-old-1",
                        "delivery_deadline_at": time.time() + 60.0,
                        "unconfirmed_request_id": "req-old-1",
                        "candidates": [{"index": 1, "scene": "plan-and-orchestrate", "prompt": "旧候选"}],
                        "candidate_turn_id": runtime.turn_identity(old_steps),
                        "auto_submitted_text": "旧自动提交",
                        "loop": dict(active_loop),
                    },
                )
                newer_steps = [
                    *old_steps,
                    {"type": "USER_INPUT", "content": "turn2 after switch"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": '已完成。\n<!-- pilot: {"scene": "NONE"} -->',
                    },
                ]
                newer_transcript = write_transcript(
                    self.root, f"{cid}-turn2.jsonl", newer_steps
                )
                result = run_engine(
                    self.root,
                    self.gemini,
                    self.state,
                    "hook",
                    "--event",
                    "Stop",
                    stdin=payload(
                        cid,
                        transcriptPath=str(newer_transcript),
                        terminationReason="NO_TOOL_CALL",
                        fullyIdle=True,
                        workspacePaths=[str(self.workspace)],
                    ),
                    extra_env=env,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"decision": "allow"})
                self.assertEqual(
                    target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE
                )
                saved = read_state(self.state, cid)
                expected_turn2 = runtime.turn_user_identity(newer_steps)
                self.assertEqual(saved["current_user_turn_id"], expected_turn2)
                self.assertEqual(saved["delivery_status"], "none")
                self.assertEqual(saved["delivery_request_id"], "")
                self.assertEqual(saved["candidates"], [])
                self.assertEqual(saved["candidate_turn_id"], "")
                self.assertEqual(saved["auto_submitted_text"], "")
                self.assertEqual(saved["loop"], active_loop)

                # A subsequent caught-up turn with a suggestion still settles normally.
                turn4_steps = [
                    *newer_steps,
                    {"type": "USER_INPUT", "content": "turn4 queued"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": suggestion("确认下一步", alt="先看边界", gate="pause"),
                    },
                ]
                turn4_transcript = write_transcript(
                    self.root, f"{cid}-turn4.jsonl", turn4_steps
                )
                before_sends = len(send_calls(self.root))
                result4 = run_engine(
                    self.root,
                    self.gemini,
                    self.state,
                    "hook",
                    "--event",
                    "Stop",
                    stdin=payload(
                        cid,
                        transcriptPath=str(turn4_transcript),
                        terminationReason="NO_TOOL_CALL",
                        fullyIdle=True,
                        workspacePaths=[str(self.workspace)],
                    ),
                    extra_env=env,
                )
                self.assertEqual(result4.returncode, 0, result4.stderr)
                self.assertEqual(
                    target.read_text(encoding="utf-8"),
                    runtime.OSC_7501_DONE + runtime.OSC_7501_WAITING_QUESTION,
                )
                self.assertEqual(len(send_calls(self.root)), before_sends + 1)
                saved4 = read_state(self.state, cid)
                self.assertEqual(
                    saved4["current_user_turn_id"],
                    runtime.turn_user_identity(turn4_steps),
                )
                self.assertEqual(saved4["candidates"][0]["prompt"], "确认下一步")
                self.assertEqual(saved4["loop"], active_loop)

                events = [
                    json.loads(line)
                    for line in (self.state / "pilot.log").read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                cid_events = [item for item in events if item.get("cid") == cid]
                caught_up = [item for item in cid_events if item.get("event") == "stop_turn_caught_up"]
                self.assertEqual(len(caught_up), 2)
                self.assertEqual(caught_up[0]["previous"], old_user_turn)
                self.assertEqual(caught_up[0]["incoming"], expected_turn2)
                self.assertFalse(
                    any(item.get("event") in {"stop_stale_turn", "stop_delivery_frozen"} for item in cid_events)
                )

    def test_stop_adopts_valid_turn_when_current_user_turn_id_is_missing(self) -> None:
        """A Stop adopts a valid turn identity when PreInvocation recorded 'missing'.

        Failure means a turn whose PreInvocation ran before USER_INPUT flushed to
        transcript.jsonl is misclassified as stale on Stop and stuck in working.
        resident-fact: status: current_user_turn_id=='missing' 在 Stop 收到合法
        incoming 时收编并输出 OSC 7501 done。
        """
        cid = "c-missing-turn"
        target = self.root / "osc-missing-turn.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}
        write_json(
            state_path(self.state, cid),
            {
                "conversation_id": cid,
                "current_user_turn_id": "missing",
                "delivery_status": "unknown",
                "candidates": [{"index": 1, "scene": "plan-and-orchestrate", "prompt": "旧候选"}],
                "auto_submitted_text": "旧文本",
            },
        )
        steps = [
            {"type": "USER_INPUT", "content": "首轮输入"},
            {
                "type": "PLANNER_RESPONSE",
                "content": '完成。\n<!-- pilot: {"scene": "NONE"} -->',
            },
        ]
        transcript = write_transcript(self.root, f"{cid}.jsonl", steps)
        result = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                cid,
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE)
        saved = read_state(self.state, cid)
        expected_turn = runtime.turn_user_identity(steps)
        self.assertEqual(saved["current_user_turn_id"], expected_turn)
        self.assertEqual(saved["delivery_status"], "none")
        self.assertEqual(saved["candidates"], [])
        self.assertEqual(saved["auto_submitted_text"], "")
        events = [
            json.loads(line)
            for line in (self.state / "pilot.log").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        cid_events = [item for item in events if item.get("cid") == cid]
        self.assertTrue(
            any(
                item.get("event") == "stop_turn_caught_up"
                and item.get("previous") == "missing"
                and item.get("incoming") == expected_turn
                for item in cid_events
            )
        )
        self.assertFalse(any(item.get("event") == "stop_stale_turn" for item in cid_events))

    def test_stop_stale_turn_rejects_older_same_index_mismatch_and_malformed_ids(self) -> None:
        """Older turns, same-index digest mismatches, and malformed IDs fail closed.

        Failure means a late or divergent Stop can overwrite the active turn's
        working status or trigger duplicate auto-submission.
        resident-fact: status: incoming_index < current_index、同 index 不同摘要
        及非法 turn_id 均走 stop_stale_turn 且返回空帧。
        """
        incoming_steps = [
            {"type": "USER_INPUT", "content": "turn0"},
            {"type": "PLANNER_RESPONSE", "content": "r0"},
            {"type": "USER_INPUT", "content": "turn2-divergent"},
            {
                "type": "PLANNER_RESPONSE",
                "content": suggestion("继续推进", gate="auto"),
            },
        ]
        incoming_transcript = write_transcript(
            self.root, "stale-matrix-incoming.jsonl", incoming_steps
        )
        newer_steps = [
            *incoming_steps,
            {"type": "USER_INPUT", "content": "turn4-active"},
        ]
        same_index_other_steps = [
            {"type": "USER_INPUT", "content": "turn0"},
            {"type": "PLANNER_RESPONSE", "content": "r0"},
            {"type": "USER_INPUT", "content": "turn2-active"},
        ]
        cases = (
            ("older", runtime.turn_user_identity(newer_steps)),
            ("same-index-mismatch", runtime.turn_user_identity(same_index_other_steps)),
            ("malformed-no-colon", "corrupt"),
            ("malformed-negative", "-1:0123456789abcdef"),
            ("malformed-empty-digest", "0:"),
        )
        for label, current_id in cases:
            with self.subTest(case=label):
                cid = f"c-stale-{label}"
                target = self.root / f"osc-stale-{label}.log"
                target.write_text(runtime.OSC_7501_WORKING, encoding="utf-8")
                env = {"THE_PILOT_OSC_TARGET": str(target)}
                write_json(
                    state_path(self.state, cid),
                    {"conversation_id": cid, "current_user_turn_id": current_id},
                )
                result = run_engine(
                    self.root,
                    self.gemini,
                    self.state,
                    "hook",
                    "--event",
                    "Stop",
                    stdin=payload(
                        cid,
                        transcriptPath=str(incoming_transcript),
                        terminationReason="NO_TOOL_CALL",
                        fullyIdle=True,
                        workspacePaths=[str(self.workspace)],
                    ),
                    extra_env=env,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING
                )
                self.assertEqual(read_state(self.state, cid)["current_user_turn_id"], current_id)
                events = [
                    json.loads(line)
                    for line in (self.state / "pilot.log").read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                cid_events = [item for item in events if item.get("cid") == cid]
                self.assertTrue(any(item.get("event") == "stop_stale_turn" for item in cid_events))
                self.assertFalse(any(item.get("event") == "stop_turn_caught_up" for item in cid_events))
        self.assertEqual(send_calls(self.root), [])
        self.assertTrue(runtime._is_stale_user_turn("2:0123456789abcdef", "corrupt"))
        self.assertTrue(runtime._is_stale_user_turn("2:0123456789abcdef", "3:"))
        self.assertTrue(runtime._is_stale_user_turn("2:0123456789abcdef", "3:abc:def"))

    def test_mid_session_worker_dispatch_emits_done_without_stale_turn(self) -> None:
        """A mid-session Orca worker dispatch on a retained terminal settles as done.

        Failure means Stop disagrees with PreInvocation when a worker preamble
        arrives at step index >= 4, falling into stop_stale_turn and leaving Orca
        stuck in working.
        resident-fact: worker: 保留的非 worker 终端在 step>=4 收到派工前缀时，
        PreInvocation 与 Stop 对称识别为 worker 并直接输出 OSC 7501 done。
        """
        cid = "c-mid-worker"
        target = self.root / "osc-mid-worker.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}
        # Two normal non-worker turns occupy step indices 0..3.
        self.pre(cid, "普通任务 1", extra_env=env)
        self.stop(cid, '完成 1。\n<!-- pilot: {"scene": "NONE"} -->', extra_env=env)
        self.pre(cid, "普通任务 2", extra_env=env)
        self.stop(cid, '完成 2。\n<!-- pilot: {"scene": "NONE"} -->', extra_env=env)
        state_before_worker = read_state(self.state, cid)
        self.assertTrue(state_before_worker["current_user_turn_id"].startswith("2:"))

        # Step index 4 receives an Orca worker dispatch preamble.
        worker_prompt = (
            "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n"
            "Task ID: task_mid456789\n"
            "Dispatch ID: ctx_mid987654\n\n"
            "Execute the worker task."
        )
        pre_worker = self.pre(cid, worker_prompt, extra_env=env)
        self.assertEqual(pre_worker.returncode, 0, pre_worker.stderr)
        self.assertEqual(json.loads(pre_worker.stdout), {})
        # PreInvocation bypassed pilot so session state stayed at index 2.
        self.assertEqual(
            read_state(self.state, cid)["current_user_turn_id"],
            state_before_worker["current_user_turn_id"],
        )

        target.write_text("", encoding="utf-8")
        stop_worker = self.stop(cid, "Worker finished without pilot tag.", extra_env=env)
        self.assertEqual(stop_worker.returncode, 0, stop_worker.stderr)
        self.assertEqual(json.loads(stop_worker.stdout), {"decision": "allow"})
        self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE)
        self.assertEqual(send_calls(self.root), [])
        events = [
            json.loads(line)
            for line in (self.state / "pilot.log").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        cid_events = [item for item in events if item.get("cid") == cid]
        self.assertFalse(
            any(
                item.get("event") in {"stop_stale_turn", "stop_turn_caught_up", "stop_invalid_tag"}
                for item in cid_events
            )
        )

        # A subsequent direct non-worker turn at step index 6 resumes normal pilot control.
        target.write_text("", encoding="utf-8")
        pre_direct = self.pre(cid, "继续直接交互", extra_env=env)
        self.assertEqual(pre_direct.returncode, 0, pre_direct.stderr)
        self.assertTrue(read_state(self.state, cid)["current_user_turn_id"].startswith("6:"))
        stop_direct = self.stop(cid, '直接回复。\n<!-- pilot: {"scene": "NONE"} -->', extra_env=env)
        self.assertEqual(stop_direct.returncode, 0, stop_direct.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            runtime.OSC_7501_WORKING + runtime.OSC_7501_DONE,
        )

    def test_delayed_mid_session_worker_stop_is_rejected_after_newer_direct_turn(
        self,
    ) -> None:
        """A delayed mid-session worker Stop never overwrites a newer direct turn's working status.

        Failure means a late Stop from an earlier worker turn emits OSC 7501
        done or blocked:question after a newer direct PreInvocation already
        claimed the pane as working, releasing or corrupting orchestration mail.
        resident-fact: worker: 较新的直接回合 PreInvocation 登记后，旧 worker
        回合（无论常规收束还是未结算 ask_question）的迟到 Stop 均判定为
        stop_stale_turn 并返回空帧。
        """
        worker_prompt = (
            "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n"
            "Task ID: task_late456789\n"
            "Dispatch ID: ctx_late987654\n\n"
            "Execute the worker task."
        )
        for case, worker_reply in (
            ("done", {"type": "PLANNER_RESPONSE", "content": "Worker finished."}),
            (
                "question",
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "Need confirmation.",
                    "tool_calls": [{"name": "ask_question", **ask_args(1)}],
                },
            ),
        ):
            with self.subTest(case=case):
                cid = f"c-late-worker-{case}"
                target = self.root / f"osc-late-worker-{case}.log"
                env = {"THE_PILOT_OSC_TARGET": str(target)}
                self.pre(cid, "普通任务 1", extra_env=env)
                self.stop(cid, '完成 1。\n<!-- pilot: {"scene": "NONE"} -->', extra_env=env)
                self.pre(cid, "普通任务 2", extra_env=env)
                self.stop(cid, '完成 2。\n<!-- pilot: {"scene": "NONE"} -->', extra_env=env)

                # Mid-session worker turn at index 4 completes in an older snapshot.
                self.pre(cid, worker_prompt, extra_env=env)
                existing_steps, _ = runtime.read_steps(
                    str(self.root / f"transcript-{cid}.jsonl")
                )
                worker_snapshot = existing_steps + [worker_reply]
                stale_worker_transcript = write_transcript(
                    self.root, f"{cid}-worker-stale.jsonl", worker_snapshot
                )
                write_transcript(
                    self.root,
                    f"transcript-{cid}.jsonl",
                    [worker_reply],
                    append=True,
                )

                # A newer direct turn at index 6 starts and claims the pane as working.
                target.write_text("", encoding="utf-8")
                pre_direct = self.pre(cid, "新直接回合", extra_env=env)
                self.assertEqual(pre_direct.returncode, 0, pre_direct.stderr)
                self.assertEqual(
                    target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING
                )
                direct_turn_id = read_state(self.state, cid)["current_user_turn_id"]
                self.assertTrue(direct_turn_id.startswith("6:"))

                # Delayed Stop for the worker turn at index 4 must stay silent.
                delayed = run_engine(
                    self.root,
                    self.gemini,
                    self.state,
                    "hook",
                    "--event",
                    "Stop",
                    stdin=payload(
                        cid,
                        transcriptPath=str(stale_worker_transcript),
                        terminationReason="NO_TOOL_CALL",
                        fullyIdle=True,
                        workspacePaths=[str(self.workspace)],
                    ),
                    extra_env=env,
                )
                self.assertEqual(delayed.returncode, 0, delayed.stderr)
                self.assertEqual(json.loads(delayed.stdout), {"decision": "allow"})
                self.assertEqual(
                    target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING
                )
                self.assertEqual(
                    read_state(self.state, cid)["current_user_turn_id"], direct_turn_id
                )
                events = [
                    json.loads(line)
                    for line in (self.state / "pilot.log")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                cid_events = [item for item in events if item.get("cid") == cid]
                self.assertTrue(
                    any(item.get("event") == "stop_stale_turn" for item in cid_events)
                )
        self.assertEqual(send_calls(self.root), [])

    def test_stop_catchup_reconciles_loop_wave_at_cap_and_fails_closed_when_unverified(
        self,
    ) -> None:
        """Catch-up reconciles missed-PreInvocation loop_next once and fails closed when unverified.

        Failure means a missed PreInvocation on a loop_next turn loses the wave
        advance and exceeds max_waves, double-advances on duplicate Stop, or
        submits another wave when multi-turn gaps or unreadable input prevent
        wave accounting.
        resident-fact: loop: Stop 追赶通过统一回合入口转换一次性推进 wave，
        达末波上限时触发 loop_budget_exhausted 拦截超限投递；无法核实波次
        账务（跨多回合、截断输入、遗漏 loop 控制命令）时清空循环并拦截后续
        loop_next。
        """
        # 1. Missed PreInvocation on wave 1 -> 2 at a 2-wave cap must NOT submit wave 3.
        cid_cap = "c-catchup-loop-cap"
        target_cap = self.root / "osc-catchup-loop-cap.log"
        env_cap = {"THE_PILOT_OSC_TARGET": str(target_cap)}
        next_prompt = "开启下一波全量复审与收敛"
        start_res = self.pre(cid_cap, ",loop 2 根治问题", extra_env=env_cap)
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        wave1_stop = self.stop(
            cid_cap,
            f'第 1 波完成。\n<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{next_prompt}"}} -->',
            extra_env=env_cap,
        )
        self.assertEqual(wave1_stop.returncode, 0, wave1_stop.stderr)
        self.assertEqual(len(send_calls(self.root)), 1)
        self.assertEqual(read_state(self.state, cid_cap)["loop"]["wave"], 1)

        # Wave 2 enters WITHOUT PreInvocation, then finishes with another loop=next.
        target_cap.write_text("", encoding="utf-8")
        cap_history, _ = runtime.read_steps(
            str(self.root / f"transcript-{cid_cap}.jsonl")
        )
        wave2_steps = cap_history + [
            {"type": "USER_INPUT", "content": next_prompt},
            {
                "type": "PLANNER_RESPONSE",
                "content": f'第 2 波完成。\n<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{next_prompt}"}} -->',
            },
        ]
        wave2_transcript = write_transcript(
            self.root, f"{cid_cap}-wave2.jsonl", wave2_steps
        )
        wave2_stop = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                cid_cap,
                transcriptPath=str(wave2_transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=env_cap,
        )
        self.assertEqual(wave2_stop.returncode, 0, wave2_stop.stderr)
        self.assertEqual(target_cap.read_text(encoding="utf-8"), runtime.OSC_7501_DONE)
        # No wave 3 auto-submit happened; loop is exhausted and cleared.
        self.assertEqual(len(send_calls(self.root)), 1)
        self.assertNotIn("loop", read_state(self.state, cid_cap))
        cap_events = [
            json.loads(line)
            for line in (self.state / "pilot.log").read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("cid") == cid_cap
        ]
        self.assertTrue(
            any(
                item.get("event") == "loop_wave_advanced" and item.get("wave") == 2
                for item in cap_events
            )
        )
        self.assertTrue(
            any(
                item.get("event") == "loop_budget_exhausted"
                and item.get("wave") == 2
                and item.get("max_waves") == 2
                for item in cap_events
            )
        )

        # 2. Exactly-once advancement on a 3-wave loop across duplicate Stop calls.
        cid_once = "c-catchup-loop-once"
        self.pre(cid_once, ",loop 3 多波收敛")
        self.stop(
            cid_once,
            f'第 1 波完成。\n<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "pause", "loop": "next", "1": "{next_prompt}"}} -->',
        )
        once_history, _ = runtime.read_steps(
            str(self.root / f"transcript-{cid_once}.jsonl")
        )
        once_steps = once_history + [
            {"type": "USER_INPUT", "content": ",1"},
            {
                "type": "PLANNER_RESPONSE",
                "content": '等待子会话。\n<!-- pilot: {"scene": "NONE"} -->',
            },
        ]
        once_transcript = write_transcript(
            self.root, f"{cid_once}-wave2.jsonl", once_steps
        )
        for _ in range(2):
            res = run_engine(
                self.root,
                self.gemini,
                self.state,
                "hook",
                "--event",
                "Stop",
                stdin=payload(
                    cid_once,
                    transcriptPath=str(once_transcript),
                    terminationReason="NO_TOOL_CALL",
                    fullyIdle=True,
                    workspacePaths=[str(self.workspace)],
                ),
            )
            self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(read_state(self.state, cid_once)["loop"]["wave"], 2)

        # 3. Unverified catch-up cases suppress further loop_next delivery fail-closed.
        sends_before_unverified = len(send_calls(self.root))
        unverified_cases = (
            (
                "multi-gap",
                [
                    {"type": "USER_INPUT", "content": next_prompt},
                    {"type": "PLANNER_RESPONSE", "content": "missed stop"},
                    {"type": "USER_INPUT", "content": "另一回合"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{next_prompt}"}} -->',
                    },
                ],
                "multiple_turns_skipped",
            ),
            (
                "truncated-input",
                [
                    {
                        "type": "USER_INPUT",
                        "content": next_prompt,
                        "truncated_fields": ["content"],
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{next_prompt}"}} -->',
                    },
                ],
                "user_input_truncated",
            ),
            (
                "missed-loop-cmd",
                [
                    {"type": "USER_INPUT", "content": ",loop off"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{next_prompt}"}} -->',
                    },
                ],
                "missed_loop_command",
            ),
        )
        for label, extra_steps, expected_reason in unverified_cases:
            with self.subTest(unverified=label):
                cid = f"c-catchup-unverified-{label}"
                target = self.root / f"osc-unverified-{label}.log"
                env = {"THE_PILOT_OSC_TARGET": str(target)}
                self.pre(cid, ",loop 3 兜底测试", extra_env=env)
                self.stop(
                    cid,
                    f'第 1 波完成。\n<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "pause", "loop": "next", "1": "{next_prompt}"}} -->',
                    extra_env=env,
                )
                sends_after_wave1 = len(send_calls(self.root))
                target.write_text("", encoding="utf-8")
                unverified_history, _ = runtime.read_steps(
                    str(self.root / f"transcript-{cid}.jsonl")
                )
                unverified_transcript = write_transcript(
                    self.root,
                    f"{cid}-stop.jsonl",
                    unverified_history + extra_steps,
                )
                res = run_engine(
                    self.root,
                    self.gemini,
                    self.state,
                    "hook",
                    "--event",
                    "Stop",
                    stdin=payload(
                        cid,
                        transcriptPath=str(unverified_transcript),
                        terminationReason="NO_TOOL_CALL",
                        fullyIdle=True,
                        workspacePaths=[str(self.workspace)],
                    ),
                    extra_env=env,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(target.read_text(encoding="utf-8"), runtime.OSC_7501_DONE)
                self.assertEqual(len(send_calls(self.root)), sends_after_wave1)
                self.assertNotIn("loop", read_state(self.state, cid))
                cid_events = [
                    json.loads(line)
                    for line in (self.state / "pilot.log")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip() and json.loads(line).get("cid") == cid
                ]
                self.assertTrue(
                    any(
                        item.get("event") == "loop_accounting_unverified"
                        and item.get("reason") == expected_reason
                        for item in cid_events
                    )
                )
                self.assertTrue(
                    any(item.get("event") == "loop_inactive" for item in cid_events)
                )
        self.assertEqual(len(send_calls(self.root)), sends_before_unverified + 3)

        # 4. PreInvocation with missing transcript identity preserves active loop and adopts turn id.
        cid_missing = "c-missing-turn-id"
        steps_missing = [
            {"type": "USER_INPUT", "content": ",loop 3 保留波次"},
            {
                "type": "PLANNER_RESPONSE",
                "content": '已完成。\n<!-- pilot: {"scene": "NONE"} -->',
            },
        ]
        write_json(
            state_path(self.state, cid_missing),
            {
                "conversation_id": cid_missing,
                "current_user_turn_id": "missing",
                "consecutive_auto_turns": 2,
                "loop": {"wave": 2, "max_waves": 3, "goal": "保留波次"},
            },
        )
        missing_transcript = write_transcript(
            self.root, f"{cid_missing}.jsonl", steps_missing
        )
        res_missing = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                cid_missing,
                transcriptPath=str(missing_transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
        )
        self.assertEqual(res_missing.returncode, 0, res_missing.stderr)
        saved_missing = read_state(self.state, cid_missing)
        self.assertEqual(
            saved_missing["current_user_turn_id"],
            runtime.turn_user_identity(steps_missing),
        )
        self.assertEqual(saved_missing["loop"]["wave"], 2)
        self.assertEqual(saved_missing["consecutive_auto_turns"], 2)

    def test_osc_duplicate_stop_after_auto_submit_stays_working(self) -> None:
        """A duplicate Stop on an accepted auto-submitted turn stays silent.

        Failure means the duplicate Stop overwrites the working state of the
        next turn that the accepted Enter already started.
        resident-fact: status: `delivery_status=accepted` 的重复 Stop 返回空帧。
        """
        target = self.root / "osc-dup-auto.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}
        transcript = write_transcript(
            self.root,
            "osc-dup-auto.jsonl",
            [
                {"type": "USER_INPUT", "content": "开始"},
                {
                    "type": "PLANNER_RESPONSE",
                    "content": suggestion("继续推进", gate="auto"),
                },
            ],
        )
        body = payload(
            "c-osc-dup-auto",
            transcriptPath=str(transcript),
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            workspacePaths=[str(self.workspace)],
        )
        for attempt in ("initial", "duplicate"):
            result = run_engine(
                self.root,
                self.gemini,
                self.state,
                "hook",
                "--event",
                "Stop",
                stdin=body,
                extra_env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(target.exists(), attempt)
        state = read_state(self.state, "c-osc-dup-auto")
        self.assertEqual(state["delivery_status"], "accepted")
        self.assertEqual(len(send_calls(self.root)), 1)

    def test_osc_repeated_stop_reports_each_prefill_outcome(self) -> None:
        """Every prefill outcome persists a status that a repeated Stop preserves.

        Failure means a duplicate Stop reports done while an unconfirmed draft
        still owns the composer, or holds mail after an explicit rejection.
        resident-fact: status: prefilled/prefill_unknown 保持 blocked:question；
        rejected/none 报告 done，重复 Stop 与首次一致。
        """
        cases = (
            ("accepted", {}, runtime.OSC_7501_WAITING_QUESTION),
            (
                "unknown",
                {"FAKE_SEND_RESULT": "invalid"},
                runtime.OSC_7501_WAITING_QUESTION,
            ),
            ("rejected", {"FAKE_SEND_ACCEPTED": "0"}, runtime.OSC_7501_DONE),
            ("no-terminal", {"FAKE_TERMINAL_COUNT": "2"}, runtime.OSC_7501_DONE),
        )
        for label, extra, expected in cases:
            with self.subTest(outcome=label):
                session = f"c-osc-repeat-{label}"
                target = self.root / f"osc-repeat-{label}.log"
                transcript = write_transcript(
                    self.root,
                    f"transcript-{session}.jsonl",
                    [
                        {"type": "USER_INPUT", "content": "开始"},
                        {
                            "type": "PLANNER_RESPONSE",
                            "content": suggestion("继续推进实施", gate="pause"),
                        },
                    ],
                )
                body = payload(
                    session,
                    transcriptPath=str(transcript),
                    terminationReason="NO_TOOL_CALL",
                    fullyIdle=True,
                    workspacePaths=[str(self.workspace)],
                )
                env = {"THE_PILOT_OSC_TARGET": str(target), **extra}
                for attempt, expected_frames in (
                    ("initial", expected),
                    ("repeated", expected * 2),
                ):
                    result = run_engine(
                        self.root,
                        self.gemini,
                        self.state,
                        "hook",
                        "--event",
                        "Stop",
                        stdin=body,
                        extra_env=env,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        target.read_text(encoding="utf-8"),
                        expected_frames,
                        attempt,
                    )

    def test_osc_new_turn_prefill_after_auto_submit_holds_mail(self) -> None:
        """A prior accepted auto-submit never masks the next turn's prefill.

        Failure means the persisted `accepted` status from the previous turn
        makes the new turn's initial and repeated Stop look like a working
        turn, so Orca presses Enter into the unconfirmed draft.
        resident-fact: status: 上一回合 accepted 自动投递后，新回合 gate=pause
        预填的首次与重复 Stop 都报告 blocked:question。
        """
        target = self.root / "osc-handoff.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}

        auto = self.stop(
            "c-osc-handoff",
            suggestion("继续推进实施", gate="auto"),
            extra_env=env,
        )
        self.assertEqual(auto.returncode, 0, auto.stderr)
        self.assertFalse(target.exists())
        self.assertEqual(
            read_state(self.state, "c-osc-handoff")["delivery_status"], "accepted"
        )

        self.pre("c-osc-handoff", "继续推进实施", extra_env=env)
        self.assertEqual(
            read_state(self.state, "c-osc-handoff")["delivery_status"], "none"
        )
        self.assertEqual(
            target.read_text(encoding="utf-8"), runtime.OSC_7501_WORKING
        )

        first = self.stop(
            "c-osc-handoff",
            suggestion("继续推进实施", gate="pause"),
            extra_env=env,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(
            read_state(self.state, "c-osc-handoff")["delivery_status"], "prefilled"
        )
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            runtime.OSC_7501_WORKING + runtime.OSC_7501_WAITING_QUESTION,
        )

        transcript = self.root / "transcript-c-osc-handoff.jsonl"
        repeated = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                "c-osc-handoff",
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=env,
        )
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            runtime.OSC_7501_WORKING + runtime.OSC_7501_WAITING_QUESTION * 2,
        )

    def test_status_reports_active_mode_scenes_and_hook_group(self) -> None:
        status = run_engine(self.root, self.gemini, self.state, "status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        report = json.loads(status.stdout)
        self.assertEqual(report["mode"], "gate")
        self.assertEqual(len(report["scenes"]), 4)
        self.assertTrue(report["hooks_group"])

    def test_picker_tool_hooks_emit_osc_7501_without_state_or_stdout_leak(self) -> None:
        """Interactive picker tool hooks emit symmetric OSC 7501 frames with neutral stdout and zero state.

        Failure means opening an interactive picker leaves Orca seeing working
        (allowing mid-turn mail to hit Option #1), closing it leaves Orca stuck
        blocked, non-picker tools spuriously flip status, or PreToolUse stdout
        triggers agy unrecognized-decision warnings or overrides approval hooks.
        resident-fact: status: 5 个同步交互弹窗工具在 PreToolUse 写 blocked:question 且零字节 stdout，PostToolUse 写 working 且输出 {}，非弹窗工具与缺失工具名零 OSC 写入且不落盘会话状态。
        """
        for tool in sorted(runtime.INTERACTIVE_PICKER_TOOLS):
            with self.subTest(phase="PreToolUse", tool=tool):
                target = self.root / f"osc-pre-{tool}.log"
                cid = f"c-picker-pre-{tool}"
                result = run_engine(
                    self.root,
                    self.gemini,
                    self.state,
                    "hook",
                    "--event",
                    "PreToolUse",
                    stdin=payload(cid, toolCall={"name": tool, "arguments": "{}"}),
                    extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    target.read_text(encoding="utf-8"),
                    runtime.OSC_7501_WAITING_QUESTION,
                )
                self.assertFalse((self.state / f"{cid}.json").exists())

            for case_label, extra_fields in (
                ("normal", {"result": "A1: Option 1"}),
                ("cancelled", {"error": "cancelled"}),
            ):
                with self.subTest(phase="PostToolUse", tool=tool, case=case_label):
                    target = self.root / f"osc-post-{tool}-{case_label}.log"
                    cid = f"c-picker-post-{tool}-{case_label}"
                    result = run_engine(
                        self.root,
                        self.gemini,
                        self.state,
                        "hook",
                        "--event",
                        "PostToolUse",
                        stdin=payload(
                            cid,
                            toolCall={"name": tool, "arguments": "{}"},
                            **extra_fields,
                        ),
                        extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, "{}\n")
                    self.assertEqual(
                        target.read_text(encoding="utf-8"),
                        runtime.OSC_7501_WORKING,
                    )
                    self.assertFalse((self.state / f"{cid}.json").exists())

        # Flat toolName / tool_name fallbacks also work when toolCall is absent.
        for field in ("toolName", "tool_name"):
            with self.subTest(fallback=field):
                target = self.root / f"osc-fallback-{field}.log"
                result = run_engine(
                    self.root,
                    self.gemini,
                    self.state,
                    "hook",
                    "--event",
                    "PreToolUse",
                    stdin=payload(f"c-fallback-{field}", **{field: " ask_question "}),
                    extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    target.read_text(encoding="utf-8"),
                    runtime.OSC_7501_WAITING_QUESTION,
                )

        # Non-picker tools and missing/empty toolCall emit zero OSC bytes.
        non_picker_payloads = (
            ("run_command", {"toolCall": {"name": "run_command"}}),
            ("request_user_input_async", {"toolCall": {"name": "request_user_input_async"}}),
            ("missing_toolCall", {}),
            ("empty_toolCall", {"toolCall": {}}),
            ("empty_name", {"toolCall": {"name": "   "}}),
            ("non_dict_toolCall", {"toolCall": "ask_question"}),
        )
        for label, fields in non_picker_payloads:
            for event, expected_stdout in (("PreToolUse", ""), ("PostToolUse", "{}\n")):
                with self.subTest(non_picker=label, event=event):
                    target = self.root / f"osc-noop-{label}-{event}.log"
                    result = run_engine(
                        self.root,
                        self.gemini,
                        self.state,
                        "hook",
                        "--event",
                        event,
                        stdin=payload(f"c-noop-{label}-{event}", **fields),
                        extra_env={"THE_PILOT_OSC_TARGET": str(target)},
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, expected_stdout)
                    self.assertFalse(target.exists())

    def test_picker_tool_hooks_full_turn_sequence_and_happens_before_order(self) -> None:
        """Full turn emits WORKING -> WAITING_QUESTION -> WORKING -> DONE with strict happens-before ordering.

        Failure means Orca can observe a race window where the picker renders
        before blocked:kind=question is written, or tool hooks acquire locks or
        re-exec the engine on the hot path.
        resident-fact: status: 回合内 OSC 序列严格为 WORKING+WAITING_QUESTION+WORKING+DONE，且弹窗 Hook 先写 OSC 再刷新 stdout、零锁零 sync。
        """
        target = self.root / "osc-full-turn.log"
        env = {"THE_PILOT_OSC_TARGET": str(target)}
        cid = "c-picker-full-turn"

        pre_res = self.pre(cid, "继续排查", extra_env=env)
        self.assertEqual(pre_res.returncode, 0, pre_res.stderr)

        pre_tool = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PreToolUse",
            stdin=payload(cid, toolCall={"name": "ask_question"}),
            extra_env=env,
        )
        self.assertEqual(pre_tool.returncode, 0, pre_tool.stderr)
        self.assertEqual(pre_tool.stdout, "")

        post_tool = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PostToolUse",
            stdin=payload(cid, toolCall={"name": "ask_question"}, result="A1: Option 1"),
            extra_env=env,
        )
        self.assertEqual(post_tool.returncode, 0, post_tool.stderr)
        self.assertEqual(post_tool.stdout, "{}\n")

        stop_res = self.stop(cid, "已收束。\n<!-- pilot: scene=NONE -->", extra_env=env)
        self.assertEqual(stop_res.returncode, 0, stop_res.stderr)

        self.assertEqual(
            target.read_text(encoding="utf-8"),
            runtime.OSC_7501_WORKING
            + runtime.OSC_7501_WAITING_QUESTION
            + runtime.OSC_7501_WORKING
            + runtime.OSC_7501_DONE,
        )

        # Verify in-process happens-before ordering and zero lock/state/sync calls.
        for event, expected_frame, expected_order in (
            (
                "PreToolUse",
                runtime.OSC_7501_WAITING_QUESTION,
                [("osc", runtime.OSC_7501_WAITING_QUESTION)],
            ),
            (
                "PostToolUse",
                runtime.OSC_7501_WORKING,
                [
                    ("osc", runtime.OSC_7501_WORKING),
                    ("stdout", "{}"),
                    ("stdout", "\n"),
                    ("flush", ""),
                ],
            ),
        ):
            with self.subTest(order_event=event):
                events: list[tuple[str, str]] = []

                class SpyStdout(io.StringIO):
                    def write(self, text: str) -> int:
                        if text:
                            events.append(("stdout", text))
                        return super().write(text)

                    def flush(self) -> None:
                        events.append(("flush", ""))
                        super().flush()

                def spy_emit(frame: str, *, boot: bool = False) -> bool:
                    self.assertEqual(frame, expected_frame)
                    self.assertFalse(boot)
                    events.append(("osc", frame))
                    return True

                spy_out = SpyStdout()
                stdin_data = json.dumps({"toolCall": {"name": "ask_question"}})
                with mock.patch.dict(os.environ, {"AGY_CLI_OSC7501": "off"}), mock.patch.object(
                    sys, "stdin", io.StringIO(stdin_data)
                ), mock.patch.object(sys, "stdout", spy_out), mock.patch.object(
                    runtime, "emit_osc_7501", side_effect=spy_emit
                ), mock.patch.object(
                    runtime, "_sync_and_maybe_reexec"
                ) as sync_mock, mock.patch.object(
                    runtime, "request_background_update"
                ) as bg_mock, mock.patch.object(
                    runtime, "_file_lock"
                ) as lock_mock, mock.patch.object(
                    runtime, "load_state"
                ) as load_mock, mock.patch.object(
                    runtime, "save_state"
                ) as save_mock:
                    code = runtime.run_hook(event)
                self.assertEqual(code, 0)
                self.assertEqual(events, expected_order)
                self.assertEqual(
                    spy_out.getvalue(), "" if event == "PreToolUse" else "{}\n"
                )
                sync_mock.assert_not_called()
                bg_mock.assert_not_called()
                lock_mock.assert_not_called()
                load_mock.assert_not_called()
                save_mock.assert_not_called()

    def test_picker_tool_hooks_guard_dispatched_workers_and_yield_to_native_osc(self) -> None:
        """Dispatched workers get the same picker guard, while AGY_CLI_OSC7501=on yields PTY writes.

        Failure means dispatched workers can suffer mid-turn mail misfires on
        permission/question pickers, or the-pilot races with agy's native OSC
        7501 emitter when AGY_CLI_OSC7501=on.
        resident-fact: status: Orca 子会话与主会话同等享受弹窗 OSC 守卫；AGY_CLI_OSC7501=on 时 PreToolUse、PostToolUse 与 announce-boot 均让渡 PTY 写入且返回 0。
        """
        worker_prompt = (
            "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n"
            "Your task ID is: task_picker_1\n"
            "Dispatch ID: ctx_picker_1\n"
        )
        worker_transcript = write_transcript(
            self.root,
            "worker-picker.jsonl",
            [{"type": "USER_INPUT", "content": worker_prompt}],
        )
        worker_target = self.root / "osc-worker-picker.log"
        worker_env = {
            "THE_PILOT_OSC_TARGET": str(worker_target),
            "ORCA_TASK_ID": "task_picker_1",
            "ORCA_DISPATCH_ID": "ctx_picker_1",
        }
        worker_pre = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PreToolUse",
            stdin=payload(
                "c-worker-picker",
                transcriptPath=str(worker_transcript),
                toolCall={"name": "ask_permission"},
            ),
            extra_env=worker_env,
        )
        self.assertEqual(worker_pre.returncode, 0, worker_pre.stderr)
        self.assertEqual(worker_pre.stdout, "")

        worker_post = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PostToolUse",
            stdin=payload(
                "c-worker-picker",
                transcriptPath=str(worker_transcript),
                toolCall={"name": "ask_permission"},
            ),
            extra_env=worker_env,
        )
        self.assertEqual(worker_post.returncode, 0, worker_post.stderr)
        self.assertEqual(worker_post.stdout, "{}\n")
        self.assertEqual(
            worker_target.read_text(encoding="utf-8"),
            runtime.OSC_7501_WAITING_QUESTION + runtime.OSC_7501_WORKING,
        )

        # AGY_CLI_OSC7501=on yields PTY OSC writes for PreToolUse, PostToolUse, and announce-boot.
        native_target = self.root / "osc-native-on.log"
        native_env = {
            "AGY_CLI_OSC7501": "on",
            "THE_PILOT_OSC_TARGET": str(native_target),
        }
        native_pre = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PreToolUse",
            stdin=payload("c-native-pre", toolCall={"name": "ask_question"}),
            extra_env=native_env,
        )
        self.assertEqual(native_pre.returncode, 0, native_pre.stderr)
        self.assertEqual(native_pre.stdout, "")

        native_post = run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PostToolUse",
            stdin=payload("c-native-post", toolCall={"name": "ask_question"}),
            extra_env=native_env,
        )
        self.assertEqual(native_post.returncode, 0, native_post.stderr)
        self.assertEqual(native_post.stdout, "{}\n")

        native_boot = run_engine(
            self.root,
            self.gemini,
            self.state,
            "announce-boot",
            "--",
            "-c",
            extra_env=native_env,
        )
        self.assertEqual(native_boot.returncode, 0, native_boot.stderr)
        self.assertFalse(native_target.exists())

    def test_prune_stale_state_files_enforces_age_locks_and_throttle(self) -> None:
        # Failure means stale session-*.json/.lock files accumulate forever,
        # fresh or actively locked sessions get deleted, or 24h throttling fails.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing_dir = root / "missing-state"
            with mock.patch.object(runtime, "STATE_DIR", missing_dir):
                self.assertEqual(runtime._prune_stale_state_files(), 0)
                self.assertFalse(missing_dir.exists())

            state_dir = root / "state"
            state_dir.mkdir()
            now = time.time()
            old_ts = now - 20 * 86400
            fresh_ts = now - 2 * 86400

            def touch(name: str, mtime: float, content: str = "{}") -> Path:
                path = state_dir / name
                path.write_text(content, encoding="utf-8")
                os.utime(path, (mtime, mtime))
                return path

            stale_json = touch("session-stale001.json", old_ts)
            stale_lock = touch("session-stale001.lock", old_ts, "")
            stale_json_no_lock = touch("session-nolock01.json", old_ts)
            stale_json_no_lock_lock = state_dir / "session-nolock01.lock"
            stale_json_fresh_lock = touch("session-stale002.json", old_ts)
            fresh_paired_lock = touch("session-stale002.lock", fresh_ts, "")
            orphan_stale_lock = touch("session-orphan01.lock", old_ts, "")
            orphan_fresh_lock = touch("session-orphan02.lock", fresh_ts, "")
            fresh_json = touch("session-fresh001.json", fresh_ts)
            fresh_lock = touch("session-fresh001.lock", fresh_ts, "")
            locked_stale_json = touch("session-locked01.json", old_ts)
            locked_stale_lock = touch("session-locked01.lock", old_ts, "")
            locked_orphan_lock = touch("session-locked02.lock", old_ts, "")
            pilot_log = touch("pilot.log", old_ts, "log\n")
            corrupt_backup = touch("session-stale001.json.corrupt-123", old_ts)

            with (
                locked_stale_lock.open("a+", encoding="utf-8") as hold_session,
                locked_orphan_lock.open("a+", encoding="utf-8") as hold_orphan,
                mock.patch.object(runtime, "STATE_DIR", state_dir),
            ):
                fcntl.flock(hold_session.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(hold_orphan.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    pruned = runtime._prune_stale_state_files(
                        max_age_days=14, min_interval_seconds=86400
                    )
                finally:
                    fcntl.flock(hold_session.fileno(), fcntl.LOCK_UN)
                    fcntl.flock(hold_orphan.fileno(), fcntl.LOCK_UN)

            self.assertEqual(pruned, 4)
            self.assertFalse(stale_json.exists())
            self.assertFalse(stale_lock.exists())
            self.assertFalse(stale_json_no_lock.exists())
            self.assertFalse(stale_json_no_lock_lock.exists())
            self.assertFalse(stale_json_fresh_lock.exists())
            self.assertTrue(fresh_paired_lock.exists())
            self.assertFalse(orphan_stale_lock.exists())
            self.assertTrue(orphan_fresh_lock.exists())
            self.assertTrue(fresh_json.exists())
            self.assertTrue(fresh_lock.exists())
            self.assertTrue(locked_stale_json.exists())
            self.assertTrue(locked_stale_lock.exists())
            self.assertTrue(locked_orphan_lock.exists())
            self.assertTrue(pilot_log.exists())
            self.assertTrue(corrupt_backup.exists())
            stamp = state_dir / ".prune.stamp"
            self.assertTrue(stamp.is_file())

            # Second sweep within 24h throttle skips even unlocked stale files.
            with mock.patch.object(runtime, "STATE_DIR", state_dir):
                self.assertEqual(
                    runtime._prune_stale_state_files(
                        max_age_days=14, min_interval_seconds=86400
                    ),
                    0,
                )
            self.assertTrue(locked_stale_json.exists())
            self.assertTrue(locked_orphan_lock.exists())

            # Aging .prune.stamp past 24h allows SessionStart to prune them.
            os.utime(stamp, (old_ts, old_ts))
            osc_target = root / "osc.log"
            proc = run_engine(
                self.root,
                self.gemini,
                state_dir,
                "hook",
                "--event",
                "SessionStart",
                stdin="{}",
                extra_env={"THE_PILOT_OSC_TARGET": str(osc_target)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), {})
            self.assertFalse(locked_stale_json.exists())
            self.assertFalse(locked_stale_lock.exists())
            self.assertFalse(locked_orphan_lock.exists())

    def test_file_lock_reacquires_live_inode_when_unlinked_and_replaced(self) -> None:
        # Failure means a writer blocked on a lock file unlinked by pruning can
        # enter its critical section on the detached inode while another writer
        # locks the replacement pathname concurrently.
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / "session-race.lock"
            real_flock = fcntl.flock
            waiting_on_detached = threading.Event()
            waiting_on_replacement = threading.Event()
            entered = threading.Event()
            release_writer = threading.Event()
            writer_inodes: list[tuple[int, int]] = []
            writer_errors: list[BaseException] = []

            first_handle = lock_path.open("a+", encoding="utf-8")
            try:
                real_flock(first_handle.fileno(), fcntl.LOCK_EX)
                detached_id = (
                    os.fstat(first_handle.fileno()).st_dev,
                    os.fstat(first_handle.fileno()).st_ino,
                )
                replacement_id: list[tuple[int, int]] = []

                def tracked_flock(fd: int, op: int) -> None:
                    if op == fcntl.LOCK_EX:
                        st = os.fstat(fd)
                        ident = (st.st_dev, st.st_ino)
                        if ident == detached_id:
                            waiting_on_detached.set()
                        elif replacement_id and ident == replacement_id[0]:
                            waiting_on_replacement.set()
                    real_flock(fd, op)

                def writer() -> None:
                    try:
                        with runtime._file_lock(lock_path) as fd:
                            st = os.fstat(fd)
                            writer_inodes.append((st.st_dev, st.st_ino))
                            entered.set()
                            self.assertTrue(release_writer.wait(timeout=5.0))
                    except BaseException as exc:
                        writer_errors.append(exc)

                with mock.patch.object(runtime.fcntl, "flock", side_effect=tracked_flock):
                    thread = threading.Thread(target=writer)
                    thread.start()
                    self.assertTrue(waiting_on_detached.wait(timeout=5.0))

                    # Keep first_handle open until replacement_handle exists so POSIX
                    # cannot recycle detached_id's inode number for the replacement.
                    lock_path.unlink()
                    replacement_handle = lock_path.open("a+", encoding="utf-8")
                    try:
                        real_flock(replacement_handle.fileno(), fcntl.LOCK_EX)
                        replacement_id.append(
                            (
                                os.fstat(replacement_handle.fileno()).st_dev,
                                os.fstat(replacement_handle.fileno()).st_ino,
                            )
                        )
                        self.assertNotEqual(replacement_id[0], detached_id)

                        real_flock(first_handle.fileno(), fcntl.LOCK_UN)
                        first_handle.close()

                        self.assertTrue(waiting_on_replacement.wait(timeout=5.0))
                        self.assertFalse(entered.is_set())
                    finally:
                        real_flock(replacement_handle.fileno(), fcntl.LOCK_UN)
                        replacement_handle.close()

                    self.assertTrue(entered.wait(timeout=5.0))
                    release_writer.set()
                    thread.join(timeout=5.0)
                    self.assertFalse(thread.is_alive())
            finally:
                if not first_handle.closed:
                    try:
                        real_flock(first_handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                    first_handle.close()

            self.assertEqual(writer_errors, [])
            live_stat = lock_path.stat()
            self.assertEqual(writer_inodes, [(live_stat.st_dev, live_stat.st_ino)])


class OscTargetResolutionTest(unittest.TestCase):
    """Control-terminal facts for the OSC 7501 program-status channel."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)

    def isolated_env(self, **values: str):
        """Patch the process environment down to the OSC-relevant keys."""
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in {
                "THE_PILOT_GEMINI_DIR",
                "ORCA_AUTOPILOT_GEMINI_DIR",
                "THE_PILOT_OSC_TARGET",
                "ORCA_PANE_KEY",
                "ORCA_TERMINAL_HANDLE",
            }
        }
        env.update(values)
        return mock.patch.dict(os.environ, env, clear=True)

    @staticmethod
    def ps_result(stdout: str) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(["ps"], 0, stdout, "")

    def resolve_from(self, first: str, second: str | None = None):
        responses = [first] if second is None else [first, second]

        def fake_run(command, **kwargs):
            stdout = responses.pop(0) if responses else ""
            return self.ps_result(stdout)

        with self.isolated_env(ORCA_PANE_KEY="pane-1"), mock.patch.object(
            runtime.os, "getppid", return_value=5150
        ), mock.patch.object(runtime.subprocess, "run", side_effect=fake_run):
            return runtime._resolve_osc_target()

    def test_frames_match_orca_program_status_contract(self) -> None:
        """Orca receives activity before the title, together in one write.

        Failure means a dropped activity signal can stall delivery or a Ready
        title can briefly allow delivery over a pending question.
        resident-fact: status: OSC 7501 在前，OSC 2 在后，阻塞时标题为中性。
        """
        cases = (
            (runtime.OSC_7501_WORKING,
             b"\x1b]7501;state=working:app=antigravity\x07\x1b]2;\xe2\xa0\x8b Antigravity Working\x07"),
            (runtime.OSC_7501_DONE,
             b"\x1b]7501;state=done:app=antigravity\x07\x1b]2;Antigravity Ready\x07"),
            (runtime.OSC_7501_WAITING_QUESTION,
             b"\x1b]7501;state=blocked:kind=question:app=antigravity\x07\x1b]2;Antigravity\x07"),
        )
        target = self.root / "osc.log"
        with self.isolated_env(
            THE_PILOT_GEMINI_DIR=str(self.root / "gemini"), THE_PILOT_OSC_TARGET=str(target)
        ), mock.patch.object(runtime.os, "write", wraps=os.write) as write:
            for frame, expected in cases:
                with self.subTest(frame=frame):
                    self.assertTrue(runtime.emit_osc_7501(frame))
                    write.assert_called_once_with(mock.ANY, expected)
                    write.reset_mock()
        self.assertEqual(target.read_bytes(), b"".join(expected for _, expected in cases))

    def test_boot_prefers_agent_tty_but_can_find_the_predecessor_shell(self) -> None:
        """Boot can reach Orca's pane before the agent process exists.

        Failure means shell resumes leave the pane unannounced or an internal
        shell PTY is preferred over an existing agent's pane.
        resident-fact: status: 启动优先使用 agy 的 TTY，否则在三层 Shell 内解析。
        """
        for parent, grandparent, expected in (
            ((40, "ttys041", "-/bin/zsh"), (1, "ttys042", "/bin/agy"), "ttys042"),
            ((40, "ttys041", "-/bin/zsh"), (1, "?", "orca"), "ttys041"),
            ((40, "??", "/bin/sh"), (1, "ttys042", "/bin/bash"), "ttys042"),
            ((40, "../../etc/passwd", "/bin/sh"), (1, "ttys042", "python3"), None),
            ((40, "ttys041", "python3"), (1, "ttys042", "/bin/zsh"), "ttys042"),
        ):
            with self.subTest(parent=parent, grandparent=grandparent), self.isolated_env(
                ORCA_PANE_KEY="pane-1"
            ), mock.patch.object(runtime.os, "getppid", return_value=50), mock.patch.object(
                runtime, "_ps_process", side_effect={50: parent, 40: grandparent}.get
            ):
                self.assertEqual(
                    runtime._resolve_boot_osc_target(),
                    (Path("/dev") / expected, False) if expected else None,
                )

    def test_boot_isolation_and_opt_out_leave_the_terminal_untouched(self) -> None:
        """A sandbox, non-Orca shell, or built-in emitter owns no boot write.

        Failure means boot probes a host terminal from a test or competes
        with the user's explicitly enabled built-in emitter.
        resident-fact: status: 无显式目标时隔离环境和非 Orca shell 不探测终端。
        """
        for env in (
            {},
            {"ORCA_PANE_KEY": "pane-1", "THE_PILOT_GEMINI_DIR": str(self.root)},
            {"ORCA_PANE_KEY": "pane-1", "ORCA_AUTOPILOT_GEMINI_DIR": str(self.root)},
            {"ORCA_PANE_KEY": "pane-1", "THE_PILOT_OSC_TARGET": " NONE "},
            {"AGY_CLI_OSC7501": " ON ", "THE_PILOT_OSC_TARGET": str(self.root / "osc.log")},
        ):
            with self.subTest(env=env), self.isolated_env(AGY_CLI_OSC7501="off"), mock.patch.dict(
                os.environ, env
            ), mock.patch.object(runtime.os, "getppid") as getppid:
                self.assertEqual(runtime.main(["announce-boot"]), 0)
                getppid.assert_not_called()
        self.assertFalse((self.root / "osc.log").exists())

    def test_announce_boot_writes_the_interactive_entry_state(self) -> None:
        """Boot honors agy's flag arity and stops parsing flags at the first prompt.

        Failure means Orca can see a false Ready signal for a fresh or prompted
        launch, or an idle resume can lose its Ready signal.
        resident-fact: status: 带初始提示词时宣告 working，仅恢复空闲会话时宣告 done。
        """
        cases = (
            ([], ""),
            (["--dangerously-skip-permissions", "--model", "gemini-4-neon-high", "--effort", "high"], ""),
            (["-c"], runtime.OSC_7501_DONE),
            (["--continue"], runtime.OSC_7501_DONE),
            (["-c=false"], ""),
            (["--continue=F"], ""),
            (["--continue=0"], ""),
            (["-r", "cid"], runtime.OSC_7501_DONE),
            (["--resume", "cid"], runtime.OSC_7501_DONE),
            (["--resume=cid"], runtime.OSC_7501_DONE),
            (["--resume="], ""),
            (["--conversation=cid"], runtime.OSC_7501_DONE),
            (["--conversation", "cid"], runtime.OSC_7501_DONE),
            (["-model", "Gemini 4 Carbon (High)", "-conversation", "cid"], runtime.OSC_7501_DONE),
            (["--dangerously-skip-permissions", "--model", "Gemini 4 Carbon (High)",
              "--conversation", "cid"], runtime.OSC_7501_DONE),
            (["--prompt-interactive", "   "], ""),
            (["--prompt-interactive", "go"], runtime.OSC_7501_WORKING),
            (["--resume", "cid", "--prompt-interactive", "go"], runtime.OSC_7501_WORKING),
            (["-i=go"], runtime.OSC_7501_WORKING),
            (["-"], runtime.OSC_7501_WORKING),
            (["go", "--help"], runtime.OSC_7501_WORKING),
            (["go", "--", "mcp"], runtime.OSC_7501_WORKING),
            (["--", "mcp"], runtime.OSC_7501_WORKING),
            (["--model", "--help"], ""),
            *(([flag], "") for flag in ("-h", "--help", "-help", "-v", "--version", "-version")),
            *(([flag, "go"], "") for flag in ("-p", "--print", "-print", "--prompt", "-prompt")),
            *(([subcommand, "list"], "") for subcommand in ("mcp", "models", "update")),
        )
        target = self.root / "osc.log"
        with self.isolated_env(
            THE_PILOT_GEMINI_DIR=str(self.root / "gemini"), THE_PILOT_OSC_TARGET=str(target)
        ):
            os.environ.pop("AGY_CLI_OSC7501", None)
            for args, frame in cases:
                with self.subTest(args=args):
                    target.unlink(missing_ok=True)
                    self.assertEqual(runtime.main(["announce-boot", "--", *args]), 0)
                    if frame:
                        self.assertEqual(target.read_bytes(), frame.encode("utf-8"))
                    else:
                        self.assertFalse(target.exists())
            self.assertNotIn("announce-boot", runtime.build_parser().format_help())

    def test_shell_wrapper_walks_up_to_the_agy_process(self) -> None:
        """Only the ancestor agy's tty names Orca's pane, not a child PTY.

        Failure means the hook writes status into an internal PTY created by
        agy, where Orca never sees it.
        resident-fact: status: `sh -> agy` 祖先链解析到 agy 的控制终端。
        """
        calls: list[list[str]] = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command[2] == "5150":
                return self.ps_result("  4800 ttys999 -/bin/zsh\n")
            if command[2] == "4800":
                return self.ps_result("  4700 ttys999 /opt/homebrew/bin/agy\n")
            return subprocess.CompletedProcess(command, 1, "", "")

        with self.isolated_env(ORCA_PANE_KEY="pane-1"), mock.patch.object(
            runtime.os, "getppid", return_value=5150
        ), mock.patch.object(runtime.subprocess, "run", side_effect=fake_run):
            resolved = runtime._resolve_osc_target()
        self.assertEqual(resolved, (Path("/dev/ttys999"), False))
        self.assertEqual([command[2] for command in calls], ["5150", "4800"])

    def test_non_agy_lineage_and_invalid_ttys_are_rejected(self) -> None:
        """A shell without an agy parent or a detached tty never targets a device.

        Failure means status could be written to an unrelated process's
        terminal or a non-terminal `ps` placeholder.
        resident-fact: status: 非 agy 祖先、`?`/`??`/`-` tty 与越界路径一律拒绝。
        """
        cases = (
            (
                "shell-to-python",
                "  4800 ttys999 /bin/bash\n",
                "  4700 ttys999 /usr/bin/python3\n",
            ),
            ("direct-python", "  4700 ttys999 /usr/bin/python3\n", None),
            ("detached-tty", "  4700 ?? /opt/homebrew/bin/agy\n", None),
            ("unknown-tty", "  4700 - /opt/homebrew/bin/agy\n", None),
            ("parent-gone", "", None),
            (
                "tty-traversal",
                "  4700 ../../etc/passwd /opt/homebrew/bin/agy\n",
                None,
            ),
        )
        for label, first, second in cases:
            with self.subTest(case=label):
                self.assertIsNone(self.resolve_from(first, second))

    def test_gemini_isolation_never_probes_processes_or_devices(self) -> None:
        """Isolated unit tests and explicit installs resolve no control terminal.

        Failure means the installed runtime probes host processes or writes to
        host `/dev/tty*` during a test run inside a live Orca terminal.
        resident-fact: status: 设置 THE_PILOT_GEMINI_DIR 且无显式目标时解析立即
        返回 None，绝不运行 `ps`。
        """
        with self.isolated_env(
            THE_PILOT_GEMINI_DIR=str(self.root / "gemini"),
            ORCA_PANE_KEY="pane-1",
        ), mock.patch.object(runtime.os, "getppid") as getppid, mock.patch.object(
            runtime.subprocess, "run"
        ) as run:
            self.assertIsNone(runtime._resolve_osc_target())
        run.assert_not_called()
        getppid.assert_not_called()

        with self.isolated_env(), mock.patch.object(
            runtime.os, "getppid"
        ) as getppid, mock.patch.object(runtime.subprocess, "run") as run:
            self.assertIsNone(runtime._resolve_osc_target())
        run.assert_not_called()
        getppid.assert_not_called()

    def test_explicit_override_wins_and_none_disables_emission(self) -> None:
        """An explicit target overrides isolation; empty or `none` disables it.

        Failure means tests or users cannot redirect the status channel, or a
        disabled channel silently falls back to probing the host.
        resident-fact: status: THE_PILOT_OSC_TARGET 优先于一切隔离，空值与
        `none` 表示不输出。
        """
        with self.isolated_env(
            THE_PILOT_OSC_TARGET=str(self.root / "osc.log"),
            THE_PILOT_GEMINI_DIR=str(self.root / "gemini"),
        ):
            self.assertEqual(
                runtime._resolve_osc_target(), (self.root / "osc.log", True)
            )
        for value in ("", "   ", "none", "NONE"):
            with self.subTest(value=value):
                with self.isolated_env(
                    THE_PILOT_OSC_TARGET=value, ORCA_PANE_KEY="pane-1"
                ):
                    self.assertIsNone(runtime._resolve_osc_target())

    def test_explicit_file_target_receives_frames_with_private_mode(self) -> None:
        """The explicit target appends raw frames and creates missing parents.

        Failure means the observable status sequence cannot be asserted under
        test isolation without touching a host terminal.
        resident-fact: status: 显式文件目标按帧追加且权限为 0600。
        """
        target = self.root / "nested" / "osc.log"
        log = self.root / "state" / "pilot.log"
        with self.isolated_env(THE_PILOT_OSC_TARGET=str(target)), mock.patch.object(
            runtime, "STATE_DIR", log.parent
        ), mock.patch.object(runtime, "LOG_PATH", log):
            self.assertTrue(runtime.emit_osc_7501(runtime.OSC_7501_DONE))
            self.assertTrue(
                runtime.emit_osc_7501(runtime.OSC_7501_WAITING_QUESTION)
            )
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            runtime.OSC_7501_DONE + runtime.OSC_7501_WAITING_QUESTION,
        )
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_unwritable_explicit_target_is_logged_not_raised(self) -> None:
        """A failed status write stays out of hook JSON and leaves a log record.

        Failure means a status write error can break the hook's stdout JSON or
        disappear without evidence.
        resident-fact: status: 写入失败只记录 `osc_status_write_failed` 并返回
        False。
        """
        target = self.root / "blocked"
        target.mkdir()
        log = self.root / "state" / "pilot.log"
        with self.isolated_env(THE_PILOT_OSC_TARGET=str(target)), mock.patch.object(
            runtime, "STATE_DIR", log.parent
        ), mock.patch.object(runtime, "LOG_PATH", log):
            self.assertFalse(runtime.emit_osc_7501(runtime.OSC_7501_DONE))
        self.assertIn("osc_status_write_failed", log.read_text(encoding="utf-8"))

    def test_production_target_must_be_an_owned_character_device(self) -> None:
        """A non-tty path can never receive program status.

        Failure means production could write escape sequences into a regular
        file or a device owned by another user.
        resident-fact: status: 生产目标只接受当前用户拥有的字符设备。
        """
        target = self.root / "regular"
        target.write_text("", encoding="utf-8")
        log = self.root / "state" / "pilot.log"
        with self.isolated_env(), mock.patch.object(
            runtime, "_resolve_osc_target", return_value=(target, False)
        ), mock.patch.object(runtime, "STATE_DIR", log.parent), mock.patch.object(
            runtime, "LOG_PATH", log
        ):
            self.assertFalse(runtime.emit_osc_7501(runtime.OSC_7501_DONE))
        self.assertIn("osc_status_target_rejected", log.read_text(encoding="utf-8"))

        with mock.patch.object(runtime, "_resolve_osc_target") as resolve:
            self.assertFalse(runtime.emit_osc_7501(""))
        resolve.assert_not_called()

    def test_production_target_rechecks_the_opened_descriptor(self) -> None:
        """A target swapped between stat and open is rejected after opening.

        Failure means a replaced path could let escape bytes reach a regular
        file or another user's device even though the pre-open check passed.
        resident-fact: status: 生产目标在 `os.open` 后用 `fstat` 复核字符设备与
        所有者，不一致时记录 `osc_status_target_rejected`、关闭描述符且不写入。
        """
        target = self.root / "swapped-tty"
        log = self.root / "state" / "pilot.log"
        owned_char = os.stat_result(
            (stat.S_IFCHR | 0o600, 0, 0, 0, os.getuid(), 0, 0, 0, 0, 0)
        )
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            if os.fspath(path) == os.fspath(target):
                return owned_char
            return real_stat(path, *args, **kwargs)

        cases = (
            (
                "not-character",
                os.stat_result(
                    (stat.S_IFREG | 0o600, 0, 0, 0, os.getuid(), 0, 0, 0, 0, 0)
                ),
            ),
            (
                "wrong-owner",
                os.stat_result(
                    (stat.S_IFCHR | 0o600, 0, 0, 0, os.getuid() + 1, 0, 0, 0, 0, 0)
                ),
            ),
        )
        real_fstat = os.fstat

        for label, opened in cases:
            with self.subTest(case=label):
                if log.exists():
                    log.unlink()
                with self.isolated_env(), mock.patch.object(
                    runtime, "_resolve_osc_target", return_value=(target, False)
                ), mock.patch.object(
                    runtime, "STATE_DIR", log.parent
                ), mock.patch.object(
                    runtime, "LOG_PATH", log
                ), mock.patch.object(
                    runtime.os, "stat", side_effect=fake_stat
                ), mock.patch.object(
                    runtime.os, "open", return_value=99
                ), mock.patch.object(
                    runtime.os,
                    "fstat",
                    side_effect=lambda fd, result=opened: result if fd == 99 else real_fstat(fd),
                ), mock.patch.object(
                    runtime.os, "close"
                ) as close, mock.patch.object(
                    runtime.os, "write"
                ) as write:
                    self.assertFalse(runtime.emit_osc_7501(runtime.OSC_7501_DONE))
                write.assert_not_called()
                close.assert_called_once_with(99)
                self.assertIn(
                    "osc_status_target_rejected", log.read_text(encoding="utf-8")
                )

    def test_delayed_frame_requires_the_bound_tty_device_and_inode(self) -> None:
        """Failure means a reused pane path can receive stale waiting bytes, or a valid binding rejects the frame."""
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.set_blocking(master, False)
        opened = os.fstat(slave)
        log = self.root / "state" / "pilot.log"
        frame = runtime.OSC_7501_WAITING_QUESTION
        cases = (
            (str(opened.st_dev + 1), str(opened.st_ino)),
            (str(opened.st_dev), str(opened.st_ino + 1)),
            ("invalid", str(opened.st_ino)),
            ("", str(opened.st_ino)),
        )
        env = {
            "THE_PILOT_GEMINI_DIR": str(self.root / "gemini"),
            "THE_PILOT_OSC_TARGET": os.ttyname(slave),
            "THE_PILOT_OSC_TARGET_IS_PANE": "1",
        }
        with mock.patch.multiple(runtime, STATE_DIR=log.parent, LOG_PATH=log):
            for dev, ino in cases:
                with self.subTest(dev=dev, ino=ino), self.isolated_env(
                    **env, THE_PILOT_OSC_DEV=dev, THE_PILOT_OSC_INO=ino,
                ):
                    self.assertFalse(runtime.emit_osc_7501(frame))
                    with self.assertRaises(BlockingIOError):
                        os.read(master, 4096)
            with self.isolated_env(
                **env, THE_PILOT_OSC_DEV=str(opened.st_dev), THE_PILOT_OSC_INO=str(opened.st_ino),
            ):
                self.assertTrue(runtime.emit_osc_7501(frame))
                self.assertEqual(os.read(master, 4096), frame.encode())
        self.assertEqual(log.read_text(encoding="utf-8").count("osc_status_target_rejected"), len(cases))

    def test_zero_byte_write_is_logged_not_spun(self) -> None:
        """A write that reports zero bytes fails instead of looping forever.

        Failure means a degenerate terminal write can spin the hook and block
        every turn end.
        resident-fact: status: `os.write` 返回 0 时立即以 `short_osc_write`
        失败并记录 `osc_status_write_failed`，不重试自旋。
        """
        target = self.root / "short-write.log"
        log = self.root / "state" / "pilot.log"
        with self.isolated_env(THE_PILOT_OSC_TARGET=str(target)), mock.patch.object(
            runtime, "STATE_DIR", log.parent
        ), mock.patch.object(runtime, "LOG_PATH", log), mock.patch.object(
            runtime.os, "write", return_value=0
        ) as write:
            self.assertFalse(runtime.emit_osc_7501(runtime.OSC_7501_DONE))
        self.assertEqual(write.call_count, 1)
        record = log.read_text(encoding="utf-8")
        self.assertIn("osc_status_write_failed", record)
        self.assertIn("short_osc_write", record)

    def test_transient_eagain_after_partial_write_drains_the_frame(self) -> None:
        """A full PTY output buffer delays bytes instead of truncating the frame.

        Failure means a multi-KB agy redraw at turn end makes the status frame
        drop with `EAGAIN` instead of draining once the slave is writable.
        resident-fact: status: 非阻塞 PTY 的瞬时 `EAGAIN` 在
        `OSC_WRITE_TIMEOUT_SECONDS` 内经 `select` 等待可写并补齐整帧。
        """
        target = self.root / "osc.log"
        log = self.root / "state" / "pilot.log"
        frame = runtime.OSC_7501_DONE
        data = frame.encode("utf-8")
        chunks: list[bytes] = []
        attempts: list[bytes] = []
        selected: list[tuple] = []

        def fake_write(fd, payload):
            attempts.append(payload)
            if len(attempts) == 1:
                chunks.append(payload[:4])
                return 4
            if len(attempts) == 2:
                raise BlockingIOError(
                    errno.EAGAIN, "Resource temporarily unavailable"
                )
            chunks.append(payload)
            return len(payload)

        def fake_select(readable, writable, exceptional, timeout):
            selected.append((readable, writable, exceptional, timeout))
            return ([], writable, [])

        with self.isolated_env(THE_PILOT_OSC_TARGET=str(target)), mock.patch.object(
            runtime, "STATE_DIR", log.parent
        ), mock.patch.object(runtime, "LOG_PATH", log), mock.patch.object(
            runtime.os, "write", side_effect=fake_write
        ) as write, mock.patch.object(
            runtime.select, "select", side_effect=fake_select
        ):
            self.assertTrue(runtime.emit_osc_7501(frame))
        self.assertEqual(b"".join(chunks), data)
        self.assertEqual(attempts[2], data[4:])
        self.assertEqual(write.call_count, 3)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0][1], [write.call_args_list[0].args[0]])
        self.assertGreater(selected[0][3], 0)
        self.assertLessEqual(selected[0][3], runtime.OSC_WRITE_TIMEOUT_SECONDS)
        self.assertFalse(log.exists())

    def test_persistent_eagain_fails_closed_and_closes_the_descriptor(self) -> None:
        """When the PTY never drains, the frame fails closed and frees the fd.

        Failure means a full slave can spin the hook or leak a descriptor
        instead of recording `osc_status_write_failed` and returning False.
        resident-fact: status: `select` 超时仍不可写时重新抛出 `EAGAIN`、关闭
        描述符、记录 `osc_status_write_failed` 并返回 False。
        """
        target = self.root / "osc.log"
        log = self.root / "state" / "pilot.log"
        opened: list[int] = []
        selected: list[tuple] = []

        def fake_write(fd, payload):
            opened.append(fd)
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

        def fake_select(readable, writable, exceptional, timeout):
            selected.append((readable, writable, exceptional, timeout))
            return ([], [], [])

        with self.isolated_env(THE_PILOT_OSC_TARGET=str(target)), mock.patch.object(
            runtime, "STATE_DIR", log.parent
        ), mock.patch.object(runtime, "LOG_PATH", log), mock.patch.object(
            runtime.os, "write", side_effect=fake_write
        ), mock.patch.object(runtime.select, "select", side_effect=fake_select):
            self.assertFalse(runtime.emit_osc_7501(runtime.OSC_7501_DONE))
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0][1], [opened[0]])
        self.assertGreater(selected[0][3], 0)
        self.assertLessEqual(selected[0][3], runtime.OSC_WRITE_TIMEOUT_SECONDS)
        with self.assertRaises(OSError):
            os.fstat(opened[0])
        record = log.read_text(encoding="utf-8")
        self.assertIn("osc_status_write_failed", record)
        self.assertIn("Resource temporarily unavailable", record)

    def test_nested_shell_wrappers_resolve_only_through_three_hops(self) -> None:
        """Nested shims still reach agy; runaway shell chains resolve to None.

        Failure means a doubly wrapped hook loses the pane status, or a shell
        chain without agy is mistaken for the owning terminal.
        resident-fact: status: 祖先链最多跨过 3 层 shell wrapper，之后第一个
        非 shell 进程必须是 `agy`，否则解析为 None。
        """

        def resolve_with(responses: dict[int, str]):
            def fake_run(command, **kwargs):
                stdout = responses.get(int(command[2]))
                if stdout is None:
                    return subprocess.CompletedProcess(command, 1, "", "")
                return self.ps_result(stdout)

            with self.isolated_env(ORCA_PANE_KEY="pane-1"), mock.patch.object(
                runtime.os, "getppid", return_value=5150
            ), mock.patch.object(runtime.subprocess, "run", side_effect=fake_run):
                return runtime._resolve_osc_target()

        self.assertEqual(
            resolve_with(
                {
                    5150: "  5140 ttys010 /bin/sh\n",
                    5140: "  5130 ttys010 /bin/bash\n",
                    5130: "  5100 ttys042 /opt/homebrew/bin/agy\n",
                }
            ),
            (Path("/dev/ttys042"), False),
        )
        self.assertIsNone(
            resolve_with(
                {
                    5150: "  5140 ttys010 /bin/sh\n",
                    5140: "  5130 ttys010 /bin/bash\n",
                    5130: "  5120 ttys010 /bin/zsh\n",
                    5120: "  5100 ttys010 /bin/dash\n",
                }
            )
        )
        self.assertIsNone(
            resolve_with(
                {
                    5150: "  5140 ttys010 /bin/sh\n",
                    5140: "  5130 ttys010 /bin/bash\n",
                    5130: "  5100 ttys042 /usr/bin/python3\n",
                }
            )
        )


    def test_reexecuted_hook_can_resolve_its_original_pane(self) -> None:
        """Failure means an authorized re-exec can lose its original Orca pane.

        resident-fact: status: an authorized re-exec can cross its one Python
        parent while retaining the agy ancestor requirement.
        """
        processes = {
            5150: (5140, "ttys010", "/usr/bin/python3"),
            5140: (5130, "ttys010", "/bin/sh"),
            5130: (5120, "ttys010", "/bin/bash"),
            5120: (5100, "ttys010", "/bin/zsh"),
            5100: (5000, "ttys042", "/opt/homebrew/bin/agy"),
        }
        for reexec, expected in (("0", None), ("1", (Path("/dev/ttys042"), False))):
            with self.subTest(reexec=reexec), self.isolated_env(
                HOME=str(self.root), ORCA_PANE_KEY="pane-1", THE_PILOT_REEXEC=reexec,
                ORCA_AUTOPILOT_REEXEC="0",
            ), mock.patch.object(runtime.os, "getppid", return_value=5150), mock.patch.object(
                runtime, "_ps_process", side_effect=processes.get
            ):
                self.assertEqual(runtime._resolve_osc_target(), expected)


class GlobalGuidanceTest(unittest.TestCase):
    """Default-install ownership of user guidance and shell startup blocks."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.home = self.root / "home"
        self.gemini = self.home / ".gemini"
        self.state = self.root / "state"
        fake_orca(self.root)
        self.guidance = {
            self.home
            / ".claude/CLAUDE.md": "# Claude 全局规则\n\n保留 Claude 用户规则。\n",
            self.home
            / ".codex/AGENTS.md": "# Codex 全局规则\n\n保留 Codex 用户规则。\n",
        }

    def seed_guidance(self) -> None:
        for path, text in self.guidance.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def default_apply(self, *args: str) -> dict:
        result = run_setup_default(self.root, "apply", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_default_install_creates_private_zshenv_and_uninstall_empties_it(self) -> None:
        """The default install owns the export from apply until uninstall strips it."""
        zshenv = self.home / ".zshenv"
        self.assertFalse(zshenv.exists())
        result = run_setup_default(self.root, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["drift"], ["profile.json 缺失"])

        report = self.default_apply("--preset", "recommended")
        self.assertEqual(report["shell_env"], [str(zshenv.resolve())])
        self.assertEqual(zshenv.read_text(encoding="utf-8"), SHELL_ENV_BLOCK)
        self.assertEqual(stat.S_IMODE(zshenv.stat().st_mode), 0o600)

        result = run_setup_default(self.root, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["drift"], [])

        result = run_setup_default(self.root, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(".zshenv:managed-block", json.loads(result.stdout)["removed"])
        self.assertTrue(zshenv.is_file())
        self.assertEqual(zshenv.read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(zshenv.stat().st_mode), 0o600)

        result = run_setup_default(self.root, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["drift"], ["profile.json 缺失"])

    def test_existing_profile_is_updated_without_creating_bash_startup_files(self) -> None:
        """Apply updates existing shell files and reports only the ones it changed."""
        self.home.mkdir()
        profile = self.home / ".profile"
        original = b"export USER_SETTING=1\r\n"
        profile.write_bytes(original + b"\r\n" + LEGACY_SHELL_ENV_BLOCK.encode())
        report = self.default_apply("--preset", "recommended")
        self.assertEqual(report["shell_env"], [
            str((self.home / ".zshenv").resolve()), str(profile.resolve()),
        ])
        self.assertTrue(profile.read_bytes().startswith(original))
        self.assertIn(SHELL_ENV_BLOCK.encode(), profile.read_bytes())
        for name in (".bash_profile", ".bashrc"):
            self.assertFalse((self.home / name).exists())
        self.assertEqual(self.default_apply()["shell_env"], [])

        result = run_setup_default(self.root, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(profile.read_bytes(), original)

    def test_shell_boot_wrapper_announces_before_interactive_agy_only(self) -> None:
        """POSIX shells forward argv and preserve status ownership at startup.

        Failure means a resume starts without pane status, its arguments
        change, or a script or built-in emitter is wrapped unexpectedly.
        resident-fact: status: 交互包装先宣告再启动 agy，保留参数且尊重开关。
        """
        self.default_apply("--preset", "recommended")
        block = self.root / "pilot-shell-env"
        block.write_text((self.home / ".zshenv").read_text())
        target = self.root / "osc.log"
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        agy = bin_dir / "agy"
        agy.write_text('#!/bin/sh\nif [ -f "$THE_PILOT_OSC_TARGET" ]; then\n'
                       '  cat "$THE_PILOT_OSC_TARGET"\nfi\n'
                       'printf "[%s]\\n" "$AGY_CLI_OSC7501" "$@"\n')
        agy.chmod(0o755)
        env = {"HOME": str(self.home), "ZDOTDIR": str(self.root), "PILOT_BLOCK": str(block),
               "PATH": f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin",
               "THE_PILOT_GEMINI_DIR": str(self.gemini), "THE_PILOT_OSC_TARGET": str(target)}
        invocation = '. "$PILOT_BLOCK"; agy --model "Gemini model" --conversation "id 1"'
        for shell in ("/bin/sh", "/bin/bash", "/bin/zsh"):
            if not Path(shell).is_file():
                continue
            subprocess.run([shell, "-n", str(block)], env=env, check=True, capture_output=True)
            for mode, override, frame in (
                ("-ic", {}, runtime.OSC_7501_DONE),
                ("-ic", {"AGY_CLI_OSC7501": "on"}, ""),
                ("-c", {}, ""),
            ):
                with self.subTest(shell=shell, mode=mode, override=override):
                    target.unlink(missing_ok=True)
                    result = subprocess.run([shell, mode, invocation], env={**env, **override},
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    setting = override.get("AGY_CLI_OSC7501", "off")
                    self.assertEqual(result.stdout, frame + f"[{setting}]\n[--model]\n"
                                     "[Gemini model]\n[--conversation]\n[id 1]\n")

    def test_status_reports_residual_shell_blocks_without_profile(self) -> None:
        """A missing profile must leave residual shell blocks and invalid markers visible."""
        self.home.mkdir()
        bashrc = self.home / ".bashrc"
        bashrc.touch()
        self.default_apply("--preset", "recommended")
        (self.gemini / PROFILE_REL).unlink()
        (self.home / ".profile").write_text(SHELL_ENV_BLOCK.splitlines()[0] + "\n", encoding="utf-8")

        result = run_setup_default(self.root, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        drift = json.loads(result.stdout)["drift"]
        self.assertIn("profile.json 缺失", drift)
        for name in (".zshenv", ".bashrc"):
            self.assertIn(f"{name} 仍包含托管块", drift)
            self.assertEqual((self.home / name).read_text(encoding="utf-8"), SHELL_ENV_BLOCK)
        self.assertTrue(any(item.startswith(".profile 托管块异常：") for item in drift), drift)

    def test_shell_env_writes_preserve_symlinks_and_target_modes(self) -> None:
        """Apply and uninstall must preserve the symlinks and private modes of dotfiles."""
        self.home.mkdir()
        files = {}
        for name in (".zshenv", ".bashrc"):
            path = self.home / name
            target = self.home / f"{name}.target"
            target.touch(mode=0o600)
            path.symlink_to(target.name)
            files[path] = target

        self.default_apply("--preset", "recommended")
        for path, target in files.items():
            self.assertEqual(path.readlink(), Path(target.name))
            self.assertEqual(target.read_text(encoding="utf-8"), SHELL_ENV_BLOCK)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

        result = run_setup_default(self.root, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, target in files.items():
            self.assertEqual(path.readlink(), Path(target.name))
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), b"")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_broken_shell_env_targets_reject_apply_and_surface_in_status(self) -> None:
        """An invalid target must be reported even when no profile could be installed."""
        self.home.mkdir()
        for name in (".zshenv", ".bashrc"):
            for kind in ("dangling", "directory"):
                with self.subTest(name=name, kind=kind):
                    path = self.home / name
                    if kind == "dangling":
                        path.symlink_to("missing-target")
                    else:
                        path.mkdir()
                    result = run_setup_default(self.root, "apply")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"{name} 托管块异常", result.stderr)
                    for artifact in (PROFILE_REL, CONFIG_REL, GEMINI_REL, HOOKS_REL):
                        self.assertFalse((self.gemini / artifact).exists())
                    if name != ".zshenv":
                        self.assertFalse((self.home / ".zshenv").exists())

                    result = run_setup_default(self.root, "status")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    drift = json.loads(result.stdout)["drift"]
                    self.assertTrue(any(item.startswith(f"{name} 托管块异常：") for item in drift), drift)
                    if kind == "dangling":
                        self.assertEqual(path.readlink(), Path("missing-target"))
                        path.unlink()
                    else:
                        path.rmdir()

    def test_uninstall_preflights_every_shell_file_before_writing(self) -> None:
        """An invalid or malformed shell file must leave all installed artifacts in place."""
        self.default_apply("--preset", "recommended")
        zshenv = self.home / ".zshenv"
        bashrc = self.home / ".bashrc"
        artifacts = (PROFILE_REL, CONFIG_REL, GEMINI_REL, HOOKS_REL)
        paths = [zshenv, *(self.gemini / rel for rel in artifacts)]
        before = {path: path.read_bytes() for path in paths}
        for kind in ("dangling", "malformed"):
            with self.subTest(kind=kind):
                if kind == "dangling":
                    bashrc.symlink_to("missing-target")
                else:
                    bashrc.write_text(SHELL_ENV_BLOCK.splitlines()[0] + "\n", encoding="utf-8")
                commands = ("uninstall", "apply") if kind == "malformed" else ("uninstall",)
                for command in commands:
                    result = run_setup_default(self.root, command)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(".bashrc 托管块异常", result.stderr)
                    for path, original in before.items():
                        self.assertEqual(path.read_bytes(), original)
                result = run_setup_default(self.root, "status")
                self.assertEqual(result.returncode, 0, result.stderr)
                drift = json.loads(result.stdout)["drift"]
                self.assertTrue(any(item.startswith(".bashrc 托管块异常：") for item in drift), drift)
                bashrc.unlink()

    def test_shell_env_drift_is_repaired_by_upgrade_and_self_update(self) -> None:
        """Drift must be visible and repairable from the existing upgrade and update paths."""
        self.default_apply("--preset", "recommended")
        zshenv = self.home / ".zshenv"
        zshenv.write_text(SHELL_ENV_BLOCK.replace(":-off", ":-on"), encoding="utf-8")
        result = run_setup_default(self.root, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(".zshenv 托管块缺失或已漂移", json.loads(result.stdout)["drift"])
        self.default_apply("--upgrade")
        self.assertEqual(zshenv.read_text(encoding="utf-8"), SHELL_ENV_BLOCK)

        zshenv.unlink()
        result = run_setup_default(self.root, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(".zshenv 托管块缺失或已漂移", json.loads(result.stdout)["drift"])
        checkout = self.make_checkout()
        skill_root = self.root / "skill-root"
        skill_root.mkdir()
        (skill_root / ".zshenv").symlink_to("missing-target")
        result = run_setup_default(
            self.root, "self-update", "--local-only", "--checkout-dir", str(checkout),
            "--home-dir", str(skill_root),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(zshenv.read_text(encoding="utf-8"), SHELL_ENV_BLOCK)
        self.assertEqual((skill_root / ".zshenv").readlink(), Path("missing-target"))
        self.assertFalse((skill_root / "missing-target").exists())
        result = run_setup_default(self.root, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["drift"], [])

    def test_shell_env_is_untouched_by_redirected_installations(self) -> None:
        """Both Gemini-root overrides and the skill-only home must leave shell files alone."""
        homes = (self.home, self.root / "skill-root", self.root / "sandbox")
        for home in homes:
            home.mkdir()
            (home / ".zshenv").symlink_to("missing-target")
            (home / ".bashrc").write_text(SHELL_ENV_BLOCK, encoding="utf-8")

        skill_root, sandbox = homes[1:]
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                env = base_env(self.root)
                root_args = []
                if explicit:
                    root_args = ["--gemini-dir", str(sandbox)]
                else:
                    env["THE_PILOT_GEMINI_DIR"] = str(sandbox)
                for command, options in (
                    ("apply", []),
                    ("status", []),
                    ("self-update", ["--local-only", "--home-dir", str(skill_root)]),
                    ("uninstall", []),
                ):
                    result = subprocess.run(
                        [sys.executable, str(SETUP_SCRIPT), command, *options, *root_args, "--no-project", "--json"],
                        capture_output=True, text=True, env=env, timeout=60,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    report = json.loads(result.stdout)
                    if command == "apply":
                        self.assertEqual(report["shell_env"], [])
                    elif command == "status":
                        self.assertEqual(report["drift"], [])
                    elif command == "uninstall":
                        self.assertNotIn(".bashrc:managed-block", report["removed"])
                for home in homes:
                    self.assertEqual((home / ".zshenv").readlink(), Path("missing-target"))
                    self.assertFalse((home / "missing-target").exists())
                    self.assertEqual((home / ".bashrc").read_text(encoding="utf-8"), SHELL_ENV_BLOCK)

    def test_default_install_syncs_and_uninstalls_managed_blocks(self) -> None:
        # Failure means a default install leaves stale global guidance behind,
        # status hides that drift, or uninstall deletes unrelated user prose.
        self.seed_guidance()
        self.default_apply("--preset", "recommended")
        for path, original in self.guidance.items():
            text = path.read_text(encoding="utf-8")
            self.assertIn(original, text)
            if path.name == "AGENTS.md":
                self.assertIn(profile_compiler.GEMINI_BEGIN, text)
                self.assertIn(profile_compiler.GEMINI_END, text)
                self.assertIn(profile_compiler.SCENES_BEGIN, text)
                self.assertNotIn(profile_compiler.ORCHESTRATION_BEGIN, text)
            else:
                self.assertIn(profile_compiler.ORCHESTRATION_BEGIN, text)
                self.assertIn(profile_compiler.ORCHESTRATION_END, text)
            self.assertIn("Tier-1 主会话", text)
            self.assertIn("agy --dangerously-skip-permissions", text)
        report = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertEqual(report["drift"], [], report["drift"])

        tampered = next(iter(self.guidance))
        text = tampered.read_text(encoding="utf-8")
        tampered.write_text(
            text.replace("Tier-1 主会话", "Tier-1 已被篡改"), encoding="utf-8"
        )
        drift = json.loads(run_setup_default(self.root, "status").stdout)["drift"]
        self.assertTrue(any(".claude/CLAUDE.md" in item for item in drift), drift)

        result = run_setup_default(self.root, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, original in self.guidance.items():
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(profile_compiler.ORCHESTRATION_BEGIN, text)
            self.assertNotIn(profile_compiler.ORCHESTRATION_END, text)
            self.assertNotIn(profile_compiler.GEMINI_BEGIN, text)
            self.assertNotIn(profile_compiler.GEMINI_END, text)
            self.assertEqual(text, original)

    def test_worker_switch_refreshes_managed_blocks_without_drift(self) -> None:
        # Failure means `,worker codex` leaves stale Tier-1/Tier-2 slots in the
        # managed global blocks, or runtime rewriting disagrees with recompiling.
        self.seed_guidance()
        self.default_apply("--preset", "recommended")
        result = run_default_engine(
            self.root, self.gemini, self.state, "worker", "codex", "--json"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["worker_agents"], ["codex", "claude"])
        for path, original in self.guidance.items():
            text = path.read_text(encoding="utf-8")
            self.assertIn(original, text)
            self.assertIn("Orca Orchestration：Codex > Claude Code", text)
            self.assertIn(
                'worker-start --spec "<任务契约>" --worktree new-child --repo '
                "path:<目标仓库根> --name <name> --agent codex --setup run --json",
                text,
            )
        report = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertEqual(report["drift"], [], report["drift"])

    def test_worker_fast_tier_hot_switch_round_trips_across_all_guidance_files(self) -> None:
        # Failure means `,worker` hot-switching corrupts or drifts the compact
        # fast-tier executor clause across GEMINI.md, ~/.claude/CLAUDE.md, or
        # ~/.codex/AGENTS.md, or drops fast-tier flags from hot-reload output.
        self.seed_guidance()
        self.default_apply(
            "--preset", "recommended",
            "--worker-agents", "agy,codex,claude",
            "--worker-model", "agy=gemini-4-neon-high",
            "--worker-model", "agy:fast=gemini-helium-high",
            "--worker-model", "codex:fast=gpt-6.2-sol:medium",
        )
        claude_path = self.home / ".claude/CLAUDE.md"
        codex_path = self.home / ".codex/AGENTS.md"
        gemini_path = self.gemini / GEMINI_REL
        claude_seed = self.guidance[claude_path]
        codex_seed = self.guidance[codex_path]

        for target, expected_order, expected_primary_fast in (
            ("codex", ["codex", "agy", "claude"], "--agent codex --model gpt-6.2-sol --effort medium"),
            ("agy", ["agy", "codex", "claude"], "--agent antigravity --model gemini-helium-high"),
        ):
            with self.subTest(target=target):
                result = run_default_engine(
                    self.root, self.gemini, self.state, "worker", target, "--json"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                payload_out = json.loads(result.stdout)
                self.assertEqual(payload_out["worker_agents"], expected_order)

                profile = read_json(self.gemini / PROFILE_REL)
                bundle = profile_compiler.compile_bundle(profile)
                expected_gemini = profile_compiler.merge_gemini_md("", bundle.gemini_block)
                expected_claude = profile_compiler.merge_orchestration_md(
                    claude_seed, profile_compiler.render_orchestration_block(profile)
                )
                expected_codex = profile_compiler.merge_codex_agents_md(
                    codex_seed, bundle.gemini_block
                )
                self.assertEqual(gemini_path.read_text(encoding="utf-8"), expected_gemini)
                self.assertEqual(claude_path.read_text(encoding="utf-8"), expected_claude)
                self.assertEqual(codex_path.read_text(encoding="utf-8"), expected_codex)
                report = json.loads(run_setup_default(self.root, "status").stdout)
                self.assertEqual(report["drift"], [], report["drift"])

                reload_msg = runtime.compile_worker_hot_reload(
                    expected_order, profile["orchestration"]["worker_models"]
                )
                self.assertIn(
                    runtime.format_worker_launch_flags(
                        expected_order[0], profile["orchestration"]["worker_models"]
                    ),
                    reload_msg,
                )
                self.assertIn(expected_primary_fast, reload_msg)

    def test_invalid_installed_worker_models_block_hooks_and_guidance_writes(self) -> None:
        """Corrupt launch preferences must be reported without publishing fallback guidance."""
        self.seed_guidance()
        self.default_apply("--worker-agents", "agy,codex", "--worker-model", "agy=neon:high")
        guidance = {path: path.read_bytes() for path in (self.gemini / GEMINI_REL, *self.guidance)}
        profile_path = self.gemini / PROFILE_REL
        profile = read_json(profile_path)
        command = ",worker codex"
        transcript = write_transcript(self.root, "invalid-worker-models.jsonl", [
            {"type": "USER_INPUT", "content": command},
        ])
        hook_payload = payload("invalid-worker-models", lastUserInput=command, transcriptPath=str(transcript))
        invalid = (
            [], {"agy": None}, {"agy": "bad"}, {"agy": {}}, {"agy": {"model": 123}},
            {"agy": {"model": "bad\nvalue"}}, {"agy": {"model": "neon", "effort": "extreme"}},
            {"agy": {"model": "neon", "extra": True}}, {"unknown": {"model": "neon"}},
            {"agy": {"model": "neon"}, "antigravity": {"model": "neon"}},
            {"agy": {"effort": None}}, {"agy": {"fast": None}},
            {"agy": {"fast": {"effort": "low"}}}, {"agy": {"model": "neon", "fast": None}},
        )
        for models in invalid:
            with self.subTest(models=models):
                profile["orchestration"]["worker_models"] = models
                write_json(profile_path, profile)
                profile_before = profile_path.read_bytes()
                hook = run_engine(self.root, self.gemini, self.state, "hook", "--event",
                                  "PreInvocation", stdin=hook_payload)
                self.assertEqual(hook.returncode, 2, hook.stdout)
                self.assertEqual(hook.stdout, "")
                self.assertEqual(json.loads(hook.stderr)["error"], "config_corrupt")
                for target in ("status", "codex"):
                    worker = run_engine(self.root, self.gemini, self.state, "worker", target, "--json")
                    self.assertEqual(worker.returncode, 2, worker.stdout)
                    report = json.loads(worker.stdout)
                    self.assertEqual(report["status"], "corrupt")
                    self.assertIn("orchestration.worker_models", report["error"])
                self.assertEqual(profile_path.read_bytes(), profile_before)
                self.assertEqual({path: path.read_bytes() for path in guidance}, guidance)
        self.assertIn("profile_worker_models_invalid", (self.state / "pilot.log").read_text())

    def test_explicit_gemini_dir_leaves_global_guidance_untouched(self) -> None:
        # Failure means a sandboxed apply, uninstall, or status reads or edits
        # the user's real Claude Code / Codex global guidance.
        self.seed_guidance()
        sandbox = self.root / "sandbox-gemini"
        apply_profile(self.root, sandbox, "--preset", "recommended")
        for path, original in self.guidance.items():
            self.assertEqual(path.read_text(encoding="utf-8"), original)
        report = json.loads(run_setup(self.root, sandbox, "status").stdout)
        self.assertEqual(report["drift"], [], report["drift"])
        result = run_setup(self.root, sandbox, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, original in self.guidance.items():
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_gemini_dir_env_override_leaves_global_guidance_untouched(self) -> None:
        # Failure means an environment-redirected root is mistaken for the
        # default install and edits the user's global agent guidance.
        self.seed_guidance()
        sandbox = self.root / "env-gemini"
        env = base_env(self.root)
        env["THE_PILOT_GEMINI_DIR"] = str(sandbox)
        result = subprocess.run(
            [
                sys.executable,
                str(SETUP_SCRIPT),
                "apply",
                "--preset",
                "recommended",
                "--project",
                str(PROJECT_PATH),
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, original in self.guidance.items():
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_upgrade_normalizes_profile_without_coordinator_agent(self) -> None:
        # Failure means an installed profile written before the two-tier
        # contract cannot upgrade, or its coordinator agent stays undefined.
        self.default_apply("--preset", "recommended")
        profile_path = self.gemini / PROFILE_REL
        profile = read_json(profile_path)
        profile["orchestration"].pop("coordinator_agent", None)
        write_json(profile_path, profile)
        self.default_apply("--upgrade")
        upgraded = read_json(profile_path)
        self.assertEqual(upgraded["orchestration"]["coordinator_agent"], "agy")

    def test_apply_coordinator_agent_codex_syncs_global_guidance_without_drift(self) -> None:
        # Failure means `pilot apply --coordinator-agent codex` fails to persist
        # or report codex, leaves GEMINI.md/CLAUDE.md/AGENTS.md out of sync, or
        # omits the Tier-1 coordinator from missing-CLI warnings.
        self.seed_guidance()
        report = self.default_apply("--preset", "recommended", "--coordinator-agent", "codex")
        self.assertEqual(report["coordinator_agent"], "codex")

        persisted = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(persisted["orchestration"]["coordinator_agent"], "codex")

        expected_section = profile_compiler.render_orchestration_section(persisted)
        expected_block = profile_compiler.render_orchestration_block(persisted)
        gemini_text = (self.gemini / GEMINI_REL).read_text(encoding="utf-8")
        self.assertIn(expected_section, gemini_text)
        for forbidden in ("agy-switch", "trustedWorkspaces", "magpie agy"):
            self.assertNotIn(forbidden, gemini_text)

        for path, original in self.guidance.items():
            text = path.read_text(encoding="utf-8")
            self.assertIn(original, text)
            if path.name == "AGENTS.md":
                self.assertIn(runtime.adapt_guidance_for_host(expected_section, "codex"), text)
                self.assertIn(profile_compiler.GEMINI_BEGIN, text)
                self.assertIn(profile_compiler.SCENES_BEGIN, text)
                self.assertNotIn("ask_question", text)
            else:
                self.assertIn(expected_block, text)
            for forbidden in ("agy-switch", "trustedWorkspaces", "magpie agy"):
                self.assertNotIn(forbidden, text)

        status_result = run_setup_default(self.root, "status")
        self.assertEqual(status_result.returncode, 0, status_result.stderr)
        self.assertEqual(json.loads(status_result.stdout)["drift"], [])

        codex_only_coordinator = {
            **persisted,
            "orchestration": {
                **persisted["orchestration"],
                "coordinator_agent": "codex",
                "worker_agents": ["claude"],
                "review_agents": ["claude"],
            },
        }
        with mock.patch.object(
            installer.shutil,
            "which",
            side_effect=lambda name: "" if name == "codex" else f"/usr/bin/{name}",
        ):
            warnings = installer.missing_cli_warnings(codex_only_coordinator)
        self.assertTrue(
            any("`codex`" in warning for warning in warnings),
            warnings,
        )

    def test_apply_coordinator_agent_both_syncs_global_guidance_without_drift(self) -> None:
        # Failure means `pilot apply --coordinator-agent agy,codex` fails to
        # persist "both", leaves GEMINI.md/CLAUDE.md/AGENTS.md out of sync, or
        # emits contradictory Tier-1 exclusions.
        self.seed_guidance()
        report = self.default_apply("--preset", "recommended", "--coordinator-agent", "agy,codex")
        self.assertEqual(report["coordinator_agent"], "both")

        persisted = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(persisted["orchestration"]["coordinator_agent"], "both")

        expected_section = profile_compiler.render_orchestration_section(persisted)
        gemini_text = (self.gemini / GEMINI_REL).read_text(encoding="utf-8")
        self.assertIn(expected_section, gemini_text)
        self.assertIn("两者均为合法 Tier-1 主会话按任务切换。", gemini_text)
        self.assertIn("**严禁以 `claude` 启动或降级充当 Tier-1 主会话**。", gemini_text)

        agents_text = (self.home / ".codex/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("两者均为合法 Tier-1 主会话按任务切换。", agents_text)
        self.assertNotIn("ask_question", agents_text)

        claude_text = (self.home / ".claude/CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("两者均为合法 Tier-1 主会话按任务切换。", claude_text)

        status_result = run_setup_default(self.root, "status")
        self.assertEqual(status_result.returncode, 0, status_result.stderr)
        self.assertEqual(json.loads(status_result.stdout)["drift"], [])

    def strip_managed_blocks(self) -> None:
        for path in self.guidance:
            stripper = (
                profile_compiler.strip_codex_agents_md
                if path.name == "AGENTS.md"
                else profile_compiler.strip_orchestration_md
            )
            path.write_text(
                stripper(path.read_text(encoding="utf-8")),
                encoding="utf-8",
            )

    def seed_legacy_guidance(self) -> None:
        heading = profile_compiler.LEGACY_ORCHESTRATION_HEADING
        for path in self.guidance:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "# 用户规则\n\n保留段落。\n\n"
                f"{heading}AGY > Claude Code）\n\n"
                "5. 旧交互说明。\n\n6. 旧收尾说明。\n\n"
                "## 用户后续章节\n\n也必须保留。\n",
                encoding="utf-8",
            )

    def make_checkout(self) -> Path:
        checkout = self.root / "checkout"
        subprocess.run(
            ["git", "init", "-b", "main", str(checkout)], check=True, capture_output=True
        )
        for key, value in (("user.email", "test@example.com"), ("user.name", "Test")):
            subprocess.run(["git", "-C", str(checkout), "config", key, value], check=True)
        launcher = checkout / "bin/pilot"
        launcher.parent.mkdir()
        launcher.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
            "from the_pilot.cli import main\n"
            "raise SystemExit(main())\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        subprocess.run(["git", "-C", str(checkout), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(checkout), "commit", "-m", "checkout"],
            check=True,
            capture_output=True,
        )
        return checkout

    def test_legacy_unmanaged_heading_migrates_on_apply_and_worker_switch(self) -> None:
        # Failure means an upgraded default install keeps the stale unmanaged
        # orchestration section beside the managed block, so a later ,worker
        # switch leaves two diverging owners and status hides the drift.
        self.seed_legacy_guidance()
        self.default_apply("--preset", "recommended")
        for path in self.guidance:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                text.count(profile_compiler.LEGACY_ORCHESTRATION_HEADING), 1, text
            )
            self.assertNotIn("6. 旧收尾说明", text)
            self.assertIn("保留段落。", text)
            self.assertIn("## 用户后续章节\n\n也必须保留。", text)
        result = run_default_engine(
            self.root, self.gemini, self.state, "worker", "codex", "--json"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.guidance:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                text.count(profile_compiler.LEGACY_ORCHESTRATION_HEADING), 1, text
            )
            self.assertIn("Orca Orchestration：Codex > Claude Code", text)
            self.assertNotIn("Orca Orchestration：AGY > Claude Code", text)
        report = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertEqual(report["drift"], [], report["drift"])

    def test_worker_switch_does_not_rewrite_markerless_global_files(self) -> None:
        # Failure means the runtime still owns whole legacy files, editing user
        # prose instead of reporting the unmanaged file as drift.
        self.seed_guidance()
        self.default_apply("--preset", "recommended")
        self.strip_managed_blocks()
        before = {path: path.read_text(encoding="utf-8") for path in self.guidance}
        result = run_default_engine(
            self.root, self.gemini, self.state, "worker", "codex", "--json"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.guidance:
            self.assertEqual(path.read_text(encoding="utf-8"), before[path])
        drift = json.loads(run_setup_default(self.root, "status").stdout)["drift"]
        self.assertTrue(any(".claude/CLAUDE.md" in item for item in drift), drift)

    def test_managed_writes_preserve_existing_file_mode(self) -> None:
        # Failure means a default install widens a user's 0600 global guidance
        # file to installer-artifact mode across apply, ,worker, or uninstall.
        self.seed_guidance()
        for path in self.guidance:
            path.chmod(0o600)
        self.default_apply("--preset", "recommended")
        run_default_engine(self.root, self.gemini, self.state, "worker", "codex", "--json")
        result = run_setup_default(self.root, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, original in self.guidance.items():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_managed_writes_preserve_symlinked_guidance_targets(self) -> None:
        # Failure means the default install replaces a user's symlinked dotfile
        # with a regular file instead of rewriting its resolved target.
        targets: dict[Path, Path] = {}
        for path, original in self.guidance.items():
            target = self.root / "dotfiles" / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(original, encoding="utf-8")
            target.chmod(0o600)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(target)
            targets[path] = target
        self.default_apply("--preset", "recommended")
        run_default_engine(self.root, self.gemini, self.state, "worker", "codex", "--json")
        for path, target in targets.items():
            self.assertTrue(path.is_symlink())
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            expected_marker = (
                profile_compiler.GEMINI_BEGIN
                if path.name == "AGENTS.md"
                else profile_compiler.ORCHESTRATION_BEGIN
            )
            self.assertIn(expected_marker, target.read_text(encoding="utf-8"))
        result = run_setup_default(self.root, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, target in targets.items():
            self.assertTrue(path.is_symlink())
            self.assertEqual(target.read_text(encoding="utf-8"), self.guidance[path])

    def test_uninstall_keeps_empty_pre_existing_guidance_file(self) -> None:
        # Failure means uninstall deletes a user-created empty dotfile that the
        # installer never created.
        for path in self.guidance:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
        self.default_apply("--preset", "recommended")
        result = run_setup_default(self.root, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.guidance:
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_text(encoding="utf-8"), "")

    def test_explicit_default_gemini_dir_owns_global_guidance(self) -> None:
        # Failure means `--gemini-dir $HOME/.gemini` is misclassified as a
        # sandbox, so a re-apply, status, or uninstall silently skips the blocks.
        self.seed_guidance()
        apply_profile(self.root, self.gemini, "--preset", "recommended")
        for path in self.guidance:
            expected_marker = (
                profile_compiler.GEMINI_BEGIN
                if path.name == "AGENTS.md"
                else profile_compiler.ORCHESTRATION_BEGIN
            )
            self.assertIn(expected_marker, path.read_text(encoding="utf-8"))
        report = json.loads(run_setup(self.root, self.gemini, "status").stdout)
        self.assertEqual(report["drift"], [], report["drift"])
        result = run_setup(self.root, self.gemini, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, original in self.guidance.items():
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def run_in_process_self_update(self, *cli_args: str) -> dict:
        with mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "THE_PILOT_GEMINI_DIR": "",
                "ORCA_AUTOPILOT_GEMINI_DIR": "",
                "THE_PILOT_STATE_DIR": str(self.state),
                "ORCA_AUTOPILOT_STATE_DIR": str(self.state),
                "THE_PILOT_DISABLE_AUTO_UPDATE": "1",
            },
        ), mock.patch.object(
            installer, "_discover_checkout", return_value=(None, False)
        ):
            args = installer.build_parser().parse_args(
                ["self-update", "--local-only", *cli_args, "--json"]
            )
            return installer.self_update(args)

    def test_bare_self_update_without_checkout_syncs_global_guidance(self) -> None:
        # Failure means a default install updated without a local checkout
        # skips the managed blocks, leaving stale priority guidance behind.
        self.seed_guidance()
        self.default_apply("--preset", "recommended")
        self.strip_managed_blocks()
        report = self.run_in_process_self_update()
        self.assertEqual(report["status"], "skipped_no_source", report)
        for path in self.guidance:
            expected_marker = (
                profile_compiler.GEMINI_BEGIN
                if path.name == "AGENTS.md"
                else profile_compiler.ORCHESTRATION_BEGIN
            )
            self.assertIn(expected_marker, path.read_text(encoding="utf-8"))

    def test_self_update_without_checkout_preserves_codex_coordinator(self) -> None:
        # Failure means self_update's synthetic apply Namespace omits
        # coordinator_agent (raising AttributeError) or resets codex to agy.
        self.seed_guidance()
        self.default_apply("--preset", "recommended", "--coordinator-agent", "codex")
        self.strip_managed_blocks()
        report = self.run_in_process_self_update()
        self.assertEqual(report["status"], "skipped_no_source", report)
        persisted = read_json(self.gemini / PROFILE_REL)
        self.assertEqual(persisted["orchestration"]["coordinator_agent"], "codex")
        expected_block = profile_compiler.render_orchestration_block(persisted)
        expected_section = profile_compiler.render_orchestration_section(persisted)
        for path in self.guidance:
            text = path.read_text(encoding="utf-8")
            if path.name == "AGENTS.md":
                self.assertIn(profile_compiler.GEMINI_BEGIN, text)
                self.assertIn(runtime.adapt_guidance_for_host(expected_section, "codex"), text)
                self.assertNotIn("ask_question", text)
            else:
                self.assertIn(expected_block, text)

    def test_self_update_home_dir_is_not_a_guidance_root(self) -> None:
        # Failure means `self-update --home-dir` (documented as the skill-link
        # root) reclassifies the same default install, so guidance is skipped
        # or redirected away from the resolved default home.
        self.seed_guidance()
        self.default_apply("--preset", "recommended")
        self.strip_managed_blocks()
        skill_root = self.root / "skill-root"
        skill_root.mkdir()
        report = self.run_in_process_self_update("--home-dir", str(skill_root))
        self.assertEqual(report["status"], "skipped_no_source", report)
        for path in self.guidance:
            expected_marker = (
                profile_compiler.GEMINI_BEGIN
                if path.name == "AGENTS.md"
                else profile_compiler.ORCHESTRATION_BEGIN
            )
            self.assertIn(expected_marker, path.read_text(encoding="utf-8"))
        self.assertFalse((skill_root / ".claude/CLAUDE.md").exists())
        self.assertFalse((skill_root / ".codex/AGENTS.md").exists())

    def test_self_update_with_checkout_syncs_global_guidance(self) -> None:
        # Failure means the checkout re-apply passes --gemini-dir explicitly and
        # is then mistaken for a sandbox, skipping the managed blocks.
        self.seed_guidance()
        self.default_apply("--preset", "recommended")
        self.strip_managed_blocks()
        checkout = self.make_checkout()
        result = run_setup_default(
            self.root, "self-update", "--local-only", "--checkout-dir", str(checkout)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in self.guidance:
            expected_marker = (
                profile_compiler.GEMINI_BEGIN
                if path.name == "AGENTS.md"
                else profile_compiler.ORCHESTRATION_BEGIN
            )
            self.assertIn(expected_marker, path.read_text(encoding="utf-8"))
        report = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertEqual(report["drift"], [], report["drift"])


class LoopAndReReviewTest(unittest.TestCase):
    """Contracts for `,rr`, bounded `,loop`, proactive B-class guidance, and distill filtering."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.gemini = self.root / "gemini"
        self.state = self.root / "state"
        self.workspace = self.root / "ws"
        write_json(self.workspace / ".pilot/project.json", PROJECT)
        fake_orca(self.root)
        apply_profile(self.root, self.gemini, "--preset", "recommended")

    def pre(
        self,
        conversation_id: str,
        text: str,
        *,
        steps: list[dict] | None = None,
        extra_env: dict | None = None,
    ) -> subprocess.CompletedProcess:
        transcript = write_transcript(
            self.root,
            f"transcript-{conversation_id}.jsonl",
            steps or [{"type": "USER_INPUT", "content": text}],
            append=True,
        )
        return run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "PreInvocation",
            stdin=payload(
                conversation_id,
                lastUserInput=text,
                transcriptPath=str(transcript),
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=extra_env,
        )

    def stop(
        self,
        conversation_id: str,
        text: str,
        *,
        extra_env: dict | None = None,
    ) -> subprocess.CompletedProcess:
        transcript = write_transcript(
            self.root,
            f"transcript-{conversation_id}.jsonl",
            [{"type": "PLANNER_RESPONSE", "content": text}],
            append=True,
        )
        return run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--event",
            "Stop",
            stdin=payload(
                conversation_id,
                transcriptPath=str(transcript),
                terminationReason="NO_TOOL_CALL",
                fullyIdle=True,
                workspacePaths=[str(self.workspace)],
            ),
            extra_env=extra_env,
        )

    def injection(self, result: subprocess.CompletedProcess) -> str:
        self.assertEqual(result.returncode, 0, result.stderr)
        body = json.loads(result.stdout or "{}")
        steps = body.get("injectSteps") or []
        return steps[0].get("ephemeralMessage", "") if steps else ""

    def log_events(self) -> list[dict]:
        log_file = self.state / "pilot.log"
        if not log_file.is_file():
            return []
        return [
            json.loads(line)
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_rr_expands_single_wave_clears_loop_and_reserves_aliases(self) -> None:
        # Failure means `,rr` stops anchoring single-wave re-review, leaves a
        # stale loop armed, or allows profiles/overlays to hijack `,rr`/`,loop`.
        cid = "rr-clear-loop"
        arm = self.injection(self.pre(cid, ",loop 3 瘦身"))
        self.assertIn("第 1/3 波", arm)
        self.assertEqual(read_state(self.state, cid)["loop"]["max_waves"], 3)

        bare = self.injection(self.pre(cid, ",rr"))
        self.assertIn("单波次主题复审", bare)
        self.assertIn("Anchor 0", bare)
        self.assertIn("目标/非目标真源", bare)
        self.assertIn("先审范式与可删减面", bare)
        self.assertIn("过渡适配层膨胀", bare)
        self.assertNotIn("补充聚焦", bare)
        self.assertNotIn("loop", read_state(self.state, cid))

        focused = self.injection(self.pre(cid, ",RR 聚焦 schema 边界"))
        self.assertIn("单波次主题复审", focused)
        self.assertIn("补充聚焦：聚焦 schema 边界", focused)
        events = [item["event"] for item in self.log_events() if item.get("cid") == cid]
        self.assertIn("loop_cleared_by_rr", events)
        self.assertEqual(events.count("rr_expanded"), 2)

        base = load_default_profile()
        for reserved in ("rr", "loop"):
            with self.subTest(reserved=reserved):
                with self.assertRaises(ProfileError):
                    resolve_user_profile(
                        base,
                        overrides={"shortcuts": {"enabled_entry": [reserved]}},
                    )
                with self.assertRaises(ProfileError):
                    resolve_user_profile(
                        base,
                        overrides={
                            "shortcuts": {
                                "custom_entry": {
                                    reserved: {
                                        "command_id": f"CMD_TEST_{reserved.upper()}",
                                        "description": "bad",
                                        "requires_arg": False,
                                        "usage": reserved,
                                        "template": "bad",
                                    }
                                }
                            }
                        },
                    )
                with self.assertRaises(ProfileError):
                    resolve_user_profile(
                        base,
                        overrides={
                            "shortcuts": {
                                "custom_comma": {
                                    reserved: {
                                        "command_id": f"CMD_COMMA_{reserved.upper()}",
                                        "aliases": [f",{reserved}"],
                                        "scene": "",
                                        "title": "bad",
                                        "template": "bad",
                                    }
                                }
                            }
                        },
                    )
                with self.assertRaises(ValueError):
                    runtime.validate_project_entries(
                        {
                            "schema": runtime.PROJECT_SCHEMA,
                            "projectId": "demo",
                            "entry_order": [reserved],
                            "entry_specs": {
                                reserved: {
                                    "command_id": f"CMD_PROJ_{reserved.upper()}",
                                    "description": "bad",
                                    "requires_arg": False,
                                    "usage": reserved,
                                    "template": "bad",
                                }
                            },
                        }
                    )

    def test_loop_command_parsing_and_fail_closed_boundaries(self) -> None:
        # Failure means out-of-range wave counts, trailing garbage on control
        # verbs, or disabled mode/scene silently arm an unbounded or broken loop.
        self.assertEqual(runtime.parse_re_review_command(",rr"), (True, ""))
        self.assertEqual(runtime.parse_re_review_command(",RR 查锁"), (True, "查锁"))
        self.assertEqual(runtime.parse_re_review_command(",rr-x"), (False, ""))
        self.assertEqual(runtime.parse_re_review_command("rr"), (False, ""))

        self.assertEqual(
            runtime.parse_loop_command(",loop"),
            {"action": "start", "max_waves": 3, "goal": ""},
        )
        self.assertEqual(
            runtime.parse_loop_command(",LOOP 5 清理旧概念"),
            {"action": "start", "max_waves": 5, "goal": "清理旧概念"},
        )
        self.assertEqual(
            runtime.parse_loop_command(",loop +2"),
            {"action": "start", "max_waves": 2, "goal": ""},
        )
        self.assertEqual(
            runtime.parse_loop_command(",loop 收敛状态机"),
            {"action": "start", "max_waves": 3, "goal": "收敛状态机"},
        )
        self.assertEqual(runtime.parse_loop_command(",loop status"), {"action": "status"})
        for verb in ("off", "stop", "cancel"):
            self.assertEqual(runtime.parse_loop_command(f",loop {verb}"), {"action": "off"})
        for bad in (
            ",loop 0",
            ",loop -1",
            ",loop 6",
            ",loop 99",
            ",loop 0 目标",
            ",loop status extra",
            ",loop off extra",
            ",loop stop now",
            ",loop cancel all",
        ):
            parsed = runtime.parse_loop_command(bad)
            self.assertIsNotNone(parsed, bad)
            self.assertEqual(parsed["action"], "invalid", bad)
        self.assertIsNone(runtime.parse_loop_command(",looping"))
        self.assertIsNone(runtime.parse_loop_command("loop 2"))

        cid = "loop-boundaries"
        status_idle = self.injection(self.pre(cid, ",loop status"))
        self.assertIn("未开启", status_idle)
        self.assertNotIn("loop", read_state(self.state, cid))

        arm = self.injection(self.pre(cid, ",loop 2 瘦身 prompts"))
        self.assertIn("第 1/2 波", arm)
        self.assertIn("瘦身 prompts", arm)
        armed_loop = read_state(self.state, cid)["loop"]
        self.assertEqual(armed_loop["wave"], 1)
        self.assertEqual(armed_loop["max_waves"], 2)
        self.assertEqual(armed_loop["goal"], "瘦身 prompts")

        # Invalid commands must fail closed without mutating the armed loop.
        for bad in (",loop 0", ",loop 6", ",loop off extra", ",loop status extra"):
            msg = self.injection(self.pre(cid, bad))
            self.assertIn("循环命令无效", msg)
            self.assertEqual(read_state(self.state, cid)["loop"], armed_loop)

        # In mode=off, status notes pause, Stop preserves loop, and new arm fails closed.
        self.assertEqual(
            run_engine(self.root, self.gemini, self.state, "mode", "off").returncode, 0
        )
        paused_status = self.injection(self.pre(cid, ",loop status"))
        self.assertIn("第 1/2 波", paused_status)
        self.assertIn("已暂停", paused_status)
        stop_off = self.stop(
            cid,
            '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "下一波"} -->',
        )
        self.assertEqual(stop_off.returncode, 0, stop_off.stderr)
        self.assertEqual(read_state(self.state, cid)["loop"], armed_loop)
        self.assertEqual(send_calls(self.root), [])

        # Disarming works via stop/cancel/off.
        off_msg = self.injection(self.pre(cid, ",loop cancel"))
        self.assertIn("已关闭", off_msg)
        self.assertNotIn("loop", read_state(self.state, cid))

        # Arming while mode=off fails closed.
        rejected_off = self.injection(self.pre(cid, ",loop 2"))
        self.assertIn("未启动", rejected_off)
        self.assertNotIn("loop", read_state(self.state, cid))

        # Arming without `plan-and-orchestrate` scene fails closed.
        self.assertEqual(
            run_engine(self.root, self.gemini, self.state, "mode", "gate").returncode, 0
        )
        (self.gemini / SCENES_REL / "01-plan-and-orchestrate.md").unlink()
        rejected_scene = self.injection(self.pre(cid, ",loop 2"))
        self.assertIn("plan-and-orchestrate", rejected_scene)
        self.assertNotIn("loop", read_state(self.state, cid))

    def test_parse_suggestion_validates_loop_field_fail_closed(self) -> None:
        # Failure means invalid or conflicting `"loop"` tag values can trigger
        # unintended wave advancement or silent loop termination.
        done = runtime.parse_suggestion('完成。\n<!-- pilot: {"scene": "NONE", "loop": "done"} -->')
        self.assertEqual(done["invalid"], "")
        self.assertEqual(done["scene"], "NONE")
        self.assertEqual(done["loop"], "done")

        nxt = runtime.parse_suggestion(
            '下波。\n<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "第 2 波", "loop": "next"} -->'
        )
        self.assertEqual(nxt["invalid"], "")
        self.assertEqual(nxt["scene"], "plan-and-orchestrate")
        self.assertEqual(nxt["loop"], "next")

        empty_loop = runtime.parse_suggestion(
            '常规。\n<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "常规推进", "loop": ""} -->'
        )
        self.assertEqual(empty_loop["invalid"], "")
        self.assertEqual(empty_loop["loop"], "")

        for bad_val in ("bad", "continue", "stop"):
            parsed = runtime.parse_suggestion(
                f'<!-- pilot: {{"scene": "NONE", "loop": "{bad_val}"}} -->'
            )
            self.assertEqual(parsed["invalid"], "invalid_loop", bad_val)

        for tag, expected in (
            ('{"scene": "NONE", "loop": "next"}', "conflicting_loop"),
            (
                '{"scene": "closeout-and-sync", "gate": "auto", "1": "x", "loop": "next"}',
                "conflicting_loop",
            ),
            (
                '{"scene": "architecture-re-review", "gate": "auto", "1": "x", "loop": "next"}',
                "conflicting_loop",
            ),
            (
                '{"scene": "plan-and-orchestrate", "gate": "auto", "1": "x", "loop": "done"}',
                "conflicting_loop",
            ),
            (
                '{"scene": "closeout-and-sync", "gate": "auto", "1": "x", "loop": "done"}',
                "conflicting_loop",
            ),
        ):
            parsed = runtime.parse_suggestion(f"<!-- pilot: {tag} -->")
            self.assertEqual(parsed["invalid"], expected, tag)

    def test_multi_wave_loop_lifecycle_hard_cap_compaction_and_early_done(self) -> None:
        # Failure means Orca worker waits erase loop state, Stop burns waves
        # before a turn starts, compaction loses loop context, or the hard cap
        # fails to stop an over-budget `"loop": "next"`.
        cid = "loop-lifecycle"
        osc_log = self.root / "osc.log"
        osc_env = {"THE_PILOT_OSC_TARGET": str(osc_log)}

        # 1. Arm Wave 1/2.
        start_msg = self.injection(self.pre(cid, ",loop 2 瘦身架构", extra_env=osc_env))
        self.assertIn("第 1/2 波", start_msg)

        # 2. Ordinary `scene=NONE` (e.g., waiting on Orca worker) preserves loop state.
        res_wait = self.stop(cid, '已派发 worker。\n<!-- pilot: {"scene": "NONE"} -->', extra_env=osc_env)
        self.assertEqual(res_wait.returncode, 0, res_wait.stderr)
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 1)

        # 3. Worker wake-up turn without compaction neither advances wave nor spams context.
        wake_msg = self.injection(self.pre(cid, "worker 已回报，请评审", extra_env=osc_env))
        self.assertEqual(wake_msg, "")
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 1)

        # 4. Rejected `"loop": "next"` delivery must NOT burn a wave.
        next_prompt = "开启第 2 波全量复审与收敛"
        next_tag = (
            f'波次 1 收尾完成。\n<!-- pilot: {{"scene": "plan-and-orchestrate", '
            f'"gate": "auto", "loop": "next", "1": "{next_prompt}"}} -->'
        )
        res_refused = self.stop(
            cid, next_tag, extra_env={**osc_env, "FAKE_SEND_RESULT": "refused"}
        )
        self.assertEqual(res_refused.returncode, 0, res_refused.stderr)
        state_after_refusal = read_state(self.state, cid)
        self.assertEqual(state_after_refusal["loop"]["wave"], 1)
        self.assertTrue(state_after_refusal["candidates"][0]["loop_next"])

        # 5. Accepted `"loop": "next"` in gate mode still does NOT increment wave in Stop.
        self.pre(cid, "重试本轮收尾", extra_env=osc_env)
        res_next = self.stop(cid, next_tag, extra_env=osc_env)
        self.assertEqual(res_next.returncode, 0, res_next.stderr)
        state_after_stop = read_state(self.state, cid)
        self.assertEqual(state_after_stop["loop"]["wave"], 1)
        self.assertTrue(state_after_stop["candidates"][0]["loop_next"])
        sends_before_cap = len(send_calls(self.root))
        self.assertEqual(sends_before_cap, 2)  # 1 refused + 1 accepted

        # 6. Entering Wave 2 via PreInvocation atomically advances wave and injects context.
        wave2_msg = self.injection(self.pre(cid, next_prompt, extra_env=osc_env))
        self.assertIn("<pilot_loop_context>", wave2_msg)
        self.assertIn("第 2/2 波", wave2_msg)
        self.assertIn("瘦身架构", wave2_msg)
        state_wave2 = read_state(self.state, cid)
        self.assertEqual(state_wave2["loop"]["wave"], 2)
        self.assertEqual(state_wave2["loop"]["announced_wave"], 2)

        # 7. Compaction CHECKPOINT triggers `<pilot_loop_context>` re-injection.
        compact_msg = self.injection(
            self.pre(
                cid,
                "压缩后继续第 2 波",
                steps=[
                    {"type": "CHECKPOINT", "content": "compacted"},
                    {"type": "USER_INPUT", "content": "压缩后继续第 2 波"},
                ],
                extra_env=osc_env,
            )
        )
        self.assertIn("<pilot_loop_context>", compact_msg)
        self.assertIn("第 2/2 波", compact_msg)
        self.assertGreaterEqual(read_state(self.state, cid)["loop"]["context_checkpoint"], 0)

        # 8. Over-budget `"loop": "next"` at Wave 2/2 is hard-blocked without sending.
        osc_log.write_text("", encoding="utf-8")
        res_cap = self.stop(
            cid,
            '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "第 3 波"} -->',
            extra_env=osc_env,
        )
        self.assertEqual(res_cap.returncode, 0, res_cap.stderr)
        self.assertEqual(len(send_calls(self.root)), sends_before_cap)
        self.assertNotIn("loop", read_state(self.state, cid))
        self.assertEqual(read_state(self.state, cid)["candidates"], [])
        self.assertIn(runtime.OSC_7501_DONE, osc_log.read_text(encoding="utf-8"))
        events = [item["event"] for item in self.log_events() if item.get("cid") == cid]
        self.assertIn("loop_wave_advanced", events)
        self.assertIn("loop_budget_exhausted", events)

        # 9. Unarmed `"loop": "next"` is also hard-blocked without sending.
        self.pre(cid, "未开启循环的一轮", extra_env=osc_env)
        res_inactive = self.stop(
            cid,
            '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "越权推进"} -->',
            extra_env=osc_env,
        )
        self.assertEqual(res_inactive.returncode, 0, res_inactive.stderr)
        self.assertEqual(len(send_calls(self.root)), sends_before_cap)
        events = [item["event"] for item in self.log_events() if item.get("cid") == cid]
        self.assertIn("loop_inactive", events)

        # 10. Early convergence `"loop": "done"` clears loop immediately in every mode.
        for mode in ("gate", "confirm", "off"):
            with self.subTest(mode=mode):
                done_cid = f"loop-done-{mode}"
                self.assertEqual(
                    run_engine(self.root, self.gemini, self.state, "mode", "gate").returncode, 0
                )
                self.pre(done_cid, ",loop 3 提前收敛", extra_env=osc_env)
                self.assertIn("loop", read_state(self.state, done_cid))
                if mode != "gate":
                    self.assertEqual(
                        run_engine(self.root, self.gemini, self.state, "mode", mode).returncode, 0
                    )
                osc_log.write_text("", encoding="utf-8")
                res_done = self.stop(
                    done_cid,
                    '确认已清零。\n<!-- pilot: {"scene": "NONE", "loop": "done"} -->',
                    extra_env=osc_env,
                )
                self.assertEqual(res_done.returncode, 0, res_done.stderr)
                self.assertNotIn("loop", read_state(self.state, done_cid))
                self.assertIn(runtime.OSC_7501_DONE, osc_log.read_text(encoding="utf-8"))

    def test_confirm_mode_loop_next_advances_only_on_selection_or_prefill_submit(self) -> None:
        # Failure means confirm-mode prefill burns wave budget prematurely or
        # fails to advance when the user selects `,1` or submits the draft.
        cid = "loop-confirm"
        self.assertEqual(
            run_engine(self.root, self.gemini, self.state, "mode", "confirm").returncode, 0
        )
        self.injection(self.pre(cid, ",loop 3 验证 confirm"))
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 1)

        draft_1 = "开启第 2 波复审"
        res_prefill = self.stop(
            cid,
            f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{draft_1}"}} -->',
        )
        self.assertEqual(res_prefill.returncode, 0, res_prefill.stderr)
        self.assertEqual(len(send_calls(self.root)), 1)
        self.assertNotIn("--enter", send_calls(self.root)[0])
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 1)
        self.assertTrue(read_state(self.state, cid)["candidates"][0]["loop_next"])

        # Unrelated manual input does not burn wave budget.
        other_msg = self.injection(self.pre(cid, "先看看日志再决定"))
        self.assertEqual(other_msg, "")
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 1)

        # Prefill again, then select `,1` -> advances to Wave 2 and expands candidate.
        self.stop(
            cid,
            f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{draft_1}"}} -->',
        )
        select_msg = self.injection(self.pre(cid, ",1 重点查状态机"))
        self.assertIn("<pilot_loop_context>", select_msg)
        self.assertIn("第 2/3 波", select_msg)
        self.assertIn("候选指令 #1 展开", select_msg)
        self.assertIn("重点查状态机", select_msg)
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 2)

        # Prefill again, then submit exact prefilled draft text -> advances to Wave 3.
        draft_2 = "开启第 3 波最终复审"
        self.stop(
            cid,
            f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{draft_2}"}} -->',
        )
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 2)
        submit_msg = self.injection(self.pre(cid, draft_2))
        self.assertIn("<pilot_loop_context>", submit_msg)
        self.assertIn("第 3/3 波", submit_msg)
        self.assertIn("最终波次", submit_msg)
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 3)

    def test_distill_filters_account_switch_dealer_and_classifies_rr_loop_and_guidance_rules(self) -> None:
        # Failure means account-switch recovery / Dealer inbox notices pollute
        # manual distill patterns, `,rr`/`,loop` stop classifying under
        # `pilot_activity`, or compiled guidance drops proactive B-class rules.
        home = self.root / "distill-home"
        brain = self.gemini / "antigravity-cli/brain/session-clean/.system_generated/logs"
        brain.mkdir(parents=True, exist_ok=True)
        now = 1_760_000_000.0
        ts = "2025-10-09T12:00:00Z"
        steps = [
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\n刚才因本机切换 Antigravity 账号重启了 CLI，请继续刚才的任务。\n</USER_REQUEST>",
            },
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\nYou have 1 Dealer message(s) in thread peer-1. Please inspect.\n</USER_REQUEST>",
            },
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\n[2] You have 1 orchestration message pending. Run orca orchestration check --environment local --json\n</USER_REQUEST>",
            },
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\n,rr\n</USER_REQUEST>",
            },
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\n,rr 聚焦状态机\n</USER_REQUEST>",
            },
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\n,loop 3 瘦身提示词\n</USER_REQUEST>",
            },
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\n,loop status\n</USER_REQUEST>",
            },
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\n,loop off\n</USER_REQUEST>",
            },
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": ts,
                "content": "<USER_REQUEST>\n请帮我看下这个接口的超时逻辑\n</USER_REQUEST>",
            },
        ]
        transcript_path = brain / "transcript.jsonl"
        transcript_path.write_text(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in steps) + "\n",
            encoding="utf-8",
        )
        os.utime(transcript_path, (now, now))

        report = distill_chat_history(home, self.gemini, days=7, max_sessions_per_agent=10, now_ts=now)
        self.assertEqual(report["sources"]["antigravity"]["filtered_machine_messages"], 3)
        self.assertEqual(report["pilot_activity"].get("command:,rr"), 2)
        self.assertEqual(report["pilot_activity"].get("command:,loop"), 3)
        self.assertEqual(report["totals"]["manual_messages"], 1)
        self.assertEqual(report["totals"]["pilot_expanded_messages"], 5)

        # Verify compiled guidance carries proactive B-class clarification and loop contracts.
        universal = profile_compiler.compile_bundle(
            resolve_user_profile(load_default_profile(), preset="recommended")
        )
        for phrase in (
            "主动澄清",
            "利弊对比",
            "推荐理由",
            "(Recommended)",
            "`,rr [聚焦]`",
            "`,loop [1-5] [目标]`",
            '"loop": "next"|"done"',
        ):
            self.assertIn(phrase, universal.gemini_block)
        closeout = universal.scenes["04-closeout-and-sync.md"]
        self.assertIn('`"loop":"next"`', closeout)
        self.assertIn('`"scene":"NONE","loop":"done"`', closeout)

    def test_loop_next_alternatives_advance_wave_on_comma_selection_and_text_submission(self) -> None:
        # Failure means selecting `,2`/`,3` or submitting an alternative's text on
        # a `"loop": "next"` tag executes a next wave without advancing the counter,
        # bypassing the declared wave budget.
        cid = "loop-next-alts"
        self.assertEqual(
            run_engine(self.root, self.gemini, self.state, "mode", "confirm").returncode, 0
        )
        self.injection(self.pre(cid, ",loop 3 验证备选推进"))
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 1)

        tag_three = (
            '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", '
            '"1": "第 2 波主推", "2": "第 2 波备选二", "3": "第 2 波备选三"} -->'
        )
        self.assertEqual(self.stop(cid, tag_three).returncode, 0)
        candidates = read_state(self.state, cid)["candidates"]
        self.assertEqual(len(candidates), 3)
        self.assertTrue(all(item.get("loop_next") is True for item in candidates))

        # Selecting `,2` advances wave 1 -> 2 and injects loop context + candidate 2.
        alt2_msg = self.injection(self.pre(cid, ",2 聚焦核心"))
        self.assertIn("<pilot_loop_context>", alt2_msg)
        self.assertIn("第 2/3 波", alt2_msg)
        self.assertIn("候选指令 #2 展开", alt2_msg)
        self.assertIn("第 2 波备选二", alt2_msg)
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 2)

        # Two-candidate tag: selecting absent `,3` must NOT advance the wave.
        tag_two = (
            '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", '
            '"1": "第 3 波主推", "2": "第 3 波备选二"} -->'
        )
        self.assertEqual(self.stop(cid, tag_two).returncode, 0)
        self.assertEqual(self.injection(self.pre(cid, ",3")), "")
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 2)

        # Submitting alternative 3's exact text advances wave 2 -> 3.
        self.assertEqual(self.stop(cid, tag_three).returncode, 0)
        alt3_submit = self.injection(self.pre(cid, "第 2 波备选三"))
        self.assertIn("<pilot_loop_context>", alt3_submit)
        self.assertIn("第 3/3 波", alt3_submit)
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 3)

    def test_loop_state_write_failures_fail_closed_without_announcing_success(self) -> None:
        # Failure means a failed session-state write silently announces `,loop`
        # arming/off/rr clearing, wave advancement, completion, or budget exhaustion
        # while the persisted loop state on disk disagrees.
        cid = "loop-write-fail"
        self.addCleanup(lambda: os.chmod(self.state, 0o700) if self.state.exists() else None)
        # Seed session + lock file so `flock` still opens existing `.lock` while
        # creating temp files in `self.state` fails once the directory is 0o500.
        self.injection(self.pre(cid, "初始化会话"))
        self.assertTrue(state_path(self.state, cid).is_file())

        def assert_write_failure(res: subprocess.CompletedProcess) -> None:
            self.assertEqual(res.returncode, 2, res.stdout)
            self.assertEqual(res.stdout, "")
            err = json.loads(res.stderr)
            self.assertFalse(err["ok"])
            self.assertEqual(err["error"], "loop_state_save_failed")

        # 1. `,loop` arming fails closed when state cannot be written.
        os.chmod(self.state, 0o500)
        try:
            assert_write_failure(self.pre(cid, ",loop 2 瘦身"))
            self.assertNotIn("loop", read_state(self.state, cid))
        finally:
            os.chmod(self.state, 0o700)

        # Arm cleanly while writable.
        self.assertIn("第 1/2 波", self.injection(self.pre(cid, ",loop 2 瘦身")))
        armed = read_state(self.state, cid)["loop"]
        self.assertEqual(armed["wave"], 1)

        # 2. `,loop off` and 3. `,rr` clearing fail closed and preserve persisted loop.
        os.chmod(self.state, 0o500)
        try:
            assert_write_failure(self.pre(cid, ",loop off"))
            self.assertEqual(read_state(self.state, cid)["loop"], armed)

            assert_write_failure(self.pre(cid, ",rr"))
            self.assertEqual(read_state(self.state, cid)["loop"], armed)
        finally:
            os.chmod(self.state, 0o700)

        # 4. Stop `"loop": "done"` fails closed and preserves persisted loop.
        self.assertEqual(self.injection(self.pre(cid, "确认已收敛")), "")
        os.chmod(self.state, 0o500)
        try:
            assert_write_failure(
                self.stop(cid, '<!-- pilot: {"scene": "NONE", "loop": "done"} -->')
            )
            self.assertEqual(read_state(self.state, cid)["loop"], armed)
        finally:
            os.chmod(self.state, 0o700)

        # 5. Wave advancement in PreInvocation fails closed without announcing Wave 2.
        self.assertEqual(self.injection(self.pre(cid, "准备推进第 2 波")), "")
        next_prompt = "开启第 2 波复审"
        self.assertEqual(
            self.stop(
                cid,
                f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{next_prompt}"}} -->',
            ).returncode,
            0,
        )
        os.chmod(self.state, 0o500)
        try:
            assert_write_failure(self.pre(cid, next_prompt))
            self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 1)
        finally:
            os.chmod(self.state, 0o700)

        # Advance cleanly to Wave 2/2, then verify Stop budget exhaustion fails closed.
        self.assertIn("第 2/2 波", self.injection(self.pre(cid, next_prompt)))
        self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 2)
        sends_before = len(send_calls(self.root))
        os.chmod(self.state, 0o500)
        try:
            assert_write_failure(
                self.stop(
                    cid,
                    '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "第 3 波"} -->',
                )
            )
            self.assertEqual(len(send_calls(self.root)), sends_before)
            self.assertEqual(read_state(self.state, cid)["loop"]["wave"], 2)
        finally:
            os.chmod(self.state, 0o700)


class CodexCompilerAndInstallerTest(unittest.TestCase):
    """Codex AGENTS.md / hooks.json compilation, migration, drift, and sandbox isolation."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.home = self.root / "home"
        self.gemini = self.home / ".gemini"
        self.codex = self.home / ".codex"
        self.state = self.root / "state"
        fake_orca(self.root)

    def test_merge_and_strip_codex_agents_md_migrations_and_fail_closed(self) -> None:
        # Failure means Codex AGENTS.md loses unmanaged user rules (such as
        # PERSONAL_PILOT_SHORTCUTS), fails to upgrade THE_PILOT_ORCHESTRATION or
        # a legacy unmarked heading to THE_PILOT_PROFILE, or silently merges ambiguous blocks.
        profile = resolve_profile(load_default_profile(), preset="recommended")
        bundle = compile_bundle(profile)
        orch_block = profile_compiler.render_orchestration_block(profile)

        # Fresh user prose + idempotent re-merge + Codex live question tool adaptation.
        user_prose = (
            "# Personal Codex Rules\n\n"
            "<!-- BEGIN PERSONAL_PILOT_SHORTCUTS -->\nCustom user shortcuts.\n<!-- END PERSONAL_PILOT_SHORTCUTS -->\n"
        )
        merged = profile_compiler.merge_codex_agents_md(user_prose, bundle.gemini_block)
        self.assertIn(user_prose.strip(), merged)
        self.assertIn(profile_compiler.GEMINI_BEGIN, merged)
        self.assertIn(profile_compiler.SCENES_BEGIN, merged)
        self.assertIn("`request_user_input` / `request_user_input_async`", merged)
        self.assertNotIn("ask_question", merged)
        self.assertEqual(profile_compiler.merge_codex_agents_md(merged, bundle.gemini_block), merged)

        # In-place migration from THE_PILOT_ORCHESTRATION preserves surrounding prose.
        pre_orch = (
            "# Top Rules\n\n"
            + orch_block
            + "\n<!-- BEGIN PERSONAL_PILOT_SHORTCUTS -->\nKeep me.\n<!-- END PERSONAL_PILOT_SHORTCUTS -->\n"
        )
        upgraded = profile_compiler.merge_codex_agents_md(pre_orch, bundle.gemini_block)
        self.assertIn("# Top Rules", upgraded)
        self.assertIn("<!-- BEGIN PERSONAL_PILOT_SHORTCUTS -->\nKeep me.", upgraded)
        self.assertIn(profile_compiler.GEMINI_BEGIN, upgraded)
        self.assertNotIn(profile_compiler.ORCHESTRATION_BEGIN, upgraded)

        # In-place migration from a single legacy unmarked orchestration heading.
        legacy = (
            "# Intro\n\n"
            f"{profile_compiler.LEGACY_ORCHESTRATION_HEADING}AGY > Codex）\n\nOld text.\n\n"
            "## Keep Section\n\nStill here.\n"
        )
        migrated = profile_compiler.merge_codex_agents_md(legacy, bundle.gemini_block)
        self.assertIn("# Intro", migrated)
        self.assertIn("## Keep Section\n\nStill here.", migrated)
        self.assertNotIn("Old text.", migrated)
        self.assertEqual(migrated.count(profile_compiler.LEGACY_ORCHESTRATION_HEADING), 1)

        # Strip handles both profile and orchestration blocks and preserves user prose.
        self.assertEqual(profile_compiler.strip_codex_agents_md(merged), user_prose)
        self.assertEqual(
            profile_compiler.strip_codex_agents_md(pre_orch),
            "# Top Rules\n\n<!-- BEGIN PERSONAL_PILOT_SHORTCUTS -->\nKeep me.\n<!-- END PERSONAL_PILOT_SHORTCUTS -->\n",
        )

        # Fail closed when both blocks coexist, >1 legacy headings exist, or unmanaged scene markers exist.
        both = bundle.gemini_block + "\n" + orch_block
        with self.assertRaises(ValueError):
            profile_compiler.merge_codex_agents_md(both, bundle.gemini_block)
        with self.assertRaises(ValueError):
            profile_compiler.strip_codex_agents_md(both)
        dup_legacy = (
            f"{profile_compiler.LEGACY_ORCHESTRATION_HEADING}A）\n\n1\n\n"
            f"{profile_compiler.LEGACY_ORCHESTRATION_HEADING}B）\n\n2\n"
        )
        with self.assertRaises(ValueError):
            profile_compiler.merge_codex_agents_md(dup_legacy, bundle.gemini_block)
        unmanaged_scenes = (
            orch_block + "\n" + profile_compiler.SCENES_BEGIN + "\nold\n" + profile_compiler.SCENES_END + "\n"
        )
        with self.assertRaises(ValueError):
            profile_compiler.merge_codex_agents_md(unmanaged_scenes, bundle.gemini_block)

    def test_merge_and_strip_codex_hooks_json_preserves_orca_trust_indices(self) -> None:
        # Failure means Codex hooks.json reorders Orca's 0:0 hooks (invalidating
        # Codex /hooks trust indices), registers unsupported events, or fails to
        # strip pilot hooks cleanly without touching other hooks.
        orca_prompt = {"hooks": [{"type": "command", "command": "/Users/test/.orca/agent-hooks/codex-hook.sh"}]}
        orca_stop = {"hooks": [{"type": "command", "command": "/Users/test/.orca/agent-hooks/codex-hook.sh"}]}
        orca_session = {"hooks": [{"type": "command", "command": "/Users/test/.orca/agent-hooks/codex-hook.sh"}]}
        existing = {
            "customTopLevel": True,
            "hooks": {
                "SessionStart": [orca_session],
                "UserPromptSubmit": [orca_prompt],
                "Stop": [orca_stop],
            },
        }
        engine_a = str(self.root / "a/runtime.py")
        engine_b = str(self.root / "b/runtime.py")

        merged = profile_compiler.merge_codex_hooks_json(existing, engine_a)
        self.assertTrue(merged["customTopLevel"])
        self.assertEqual(set(merged["hooks"]), {"SessionStart", "UserPromptSubmit", "Stop"})
        self.assertEqual(merged["hooks"]["SessionStart"], [orca_session])
        self.assertEqual(merged["hooks"]["UserPromptSubmit"][0], orca_prompt)
        self.assertEqual(merged["hooks"]["Stop"][0], orca_stop)
        self.assertEqual(len(merged["hooks"]["UserPromptSubmit"]), 2)
        self.assertEqual(len(merged["hooks"]["Stop"]), 2)
        self.assertTrue(
            profile_compiler.is_codex_pilot_hook_command(
                merged["hooks"]["UserPromptSubmit"][1]["hooks"][0]["command"]
            )
        )
        self.assertFalse(
            profile_compiler.is_codex_pilot_hook_command(orca_prompt["hooks"][0]["command"])
        )
        self.assertEqual(profile_compiler.has_codex_pilot_hooks(merged, engine_a), (True, True))
        self.assertEqual(profile_compiler.has_codex_pilot_hooks(merged, engine_b), (True, False))

        # Updating engine path in place preserves both preceding (0) and following (2) hooks.
        custom_after = {"hooks": [{"type": "command", "command": "/usr/local/bin/custom-hook"}]}
        with_trailing_custom = copy.deepcopy(merged)
        with_trailing_custom["hooks"]["Stop"].append(custom_after)
        updated_in_place = profile_compiler.merge_codex_hooks_json(with_trailing_custom, engine_b)
        self.assertEqual(updated_in_place["hooks"]["Stop"][0], orca_stop)
        self.assertEqual(updated_in_place["hooks"]["Stop"][2], custom_after)
        self.assertIn(
            shlex.quote(str(Path(engine_b).resolve())),
            updated_in_place["hooks"]["Stop"][1]["hooks"][0]["command"],
        )
        self.assertEqual(profile_compiler.has_codex_pilot_hooks(updated_in_place, engine_b), (True, True))

        # Trailing duplicate pilot group after custom can be safely deduplicated without shifting custom (index 2).
        with_trailing_dup = copy.deepcopy(with_trailing_custom)
        with_trailing_dup["hooks"]["Stop"].append(copy.deepcopy(merged["hooks"]["Stop"][1]))
        deduped_trailing = profile_compiler.merge_codex_hooks_json(with_trailing_dup, engine_b)
        self.assertEqual(deduped_trailing["hooks"]["Stop"][0], orca_stop)
        self.assertEqual(deduped_trailing["hooks"]["Stop"][2], custom_after)
        self.assertEqual(len(deduped_trailing["hooks"]["Stop"]), 3)

        # Duplicate pilot group BEFORE custom would shift custom from index 3 to 2 -> MUST fail closed.
        with_shifting_dup = copy.deepcopy(merged)
        with_shifting_dup["hooks"]["Stop"].append(copy.deepcopy(merged["hooks"]["Stop"][1]))
        with_shifting_dup["hooks"]["Stop"].append(custom_after)
        with self.assertRaises(ValueError):
            profile_compiler.merge_codex_hooks_json(with_shifting_dup, engine_b)

        # Stripping a pilot group BEFORE custom would shift custom from index 2 to 1 -> MUST fail closed.
        with self.assertRaises(ValueError):
            profile_compiler.strip_codex_hooks_json(with_trailing_custom)

        # Mixed group: trailing pilot entry preserves Orca at (0, 0); leading pilot entry fails closed.
        mixed_trailing = {
            "hooks": {
                "UserPromptSubmit": [
                    {"hooks": [orca_prompt["hooks"][0], merged["hooks"]["UserPromptSubmit"][1]["hooks"][0]]}
                ],
                "Stop": [merged["hooks"]["Stop"][1]],
            }
        }
        stripped_mixed = profile_compiler.strip_codex_hooks_json(mixed_trailing)
        self.assertEqual(stripped_mixed["hooks"]["UserPromptSubmit"], [orca_prompt])
        self.assertNotIn("Stop", stripped_mixed["hooks"])
        mixed_leading = {
            "hooks": {
                "UserPromptSubmit": [
                    {"hooks": [merged["hooks"]["UserPromptSubmit"][1]["hooks"][0], orca_prompt["hooks"][0]]}
                ],
            }
        }
        with self.assertRaises(ValueError):
            profile_compiler.merge_codex_hooks_json(mixed_leading, engine_b)
        with self.assertRaises(ValueError):
            profile_compiler.strip_codex_hooks_json(mixed_leading)

        stripped_full = profile_compiler.strip_codex_hooks_json(merged)
        self.assertEqual(stripped_full, existing)

    def test_installer_codex_lifecycle_symmetry_trust_boundary_and_sandbox_isolation(self) -> None:
        # Failure means installer creates a missing ~/.codex directory, edits
        # ~/.codex/config.toml, reports Codex /hooks trust state as drift, or
        # leaks redirected --gemini-dir installs into real $HOME/.codex.
        self.home.mkdir(parents=True, exist_ok=True)
        # 1. Missing ~/.codex is never created.
        apply_no_codex = json.loads(run_setup_default(self.root, "apply", "--preset", "recommended").stdout)
        self.assertFalse(self.codex.exists())
        self.assertNotIn("codex_hooks", apply_no_codex)
        self.assertFalse(any("/hooks" in w for w in apply_no_codex["warnings"]))

        # 2. Existing ~/.codex with Orca hooks and untouched config.toml.
        self.codex.mkdir(parents=True, exist_ok=True)
        config_toml = self.codex / "config.toml"
        original_toml = 'model = "gpt-5.4"\n[features]\ncodex_hooks = true\n'
        config_toml.write_text(original_toml, encoding="utf-8")
        orca_hooks = {
            "hooks": {
                "UserPromptSubmit": [
                    {"hooks": [{"type": "command", "command": "/opt/orca/codex-hook.sh"}]}
                ],
                "Stop": [
                    {"hooks": [{"type": "command", "command": "/opt/orca/codex-hook.sh"}]}
                ],
            }
        }
        codex_hooks_path = self.codex / "hooks.json"
        write_json(codex_hooks_path, orca_hooks)
        # Seed pre-existing AGENTS.md with user prose to verify creation/update preservation.
        codex_agents_path = self.codex / "AGENTS.md"
        user_agents = "# User Codex Rules\n\nKeep personal guidance.\n"
        codex_agents_path.write_text(user_agents, encoding="utf-8")

        first_apply = json.loads(run_setup_default(self.root, "apply", "--upgrade").stdout)
        self.assertEqual(first_apply["codex_hooks"], str(codex_hooks_path.resolve()))
        self.assertTrue(any("/hooks" in w for w in first_apply["warnings"]), first_apply["warnings"])
        self.assertEqual(config_toml.read_text(encoding="utf-8"), original_toml)

        hooks_after = read_json(codex_hooks_path)
        self.assertEqual(hooks_after["hooks"]["UserPromptSubmit"][0], orca_hooks["hooks"]["UserPromptSubmit"][0])
        self.assertEqual(hooks_after["hooks"]["Stop"][0], orca_hooks["hooks"]["Stop"][0])
        self.assertEqual(len(hooks_after["hooks"]["UserPromptSubmit"]), 2)
        self.assertEqual(len(hooks_after["hooks"]["Stop"]), 2)
        self.assertIn(profile_compiler.GEMINI_BEGIN, codex_agents_path.read_text(encoding="utf-8"))
        self.assertIn(user_agents, codex_agents_path.read_text(encoding="utf-8"))

        # Second apply is idempotent and does not repeat the /hooks warning.
        second_apply = json.loads(run_setup_default(self.root, "apply", "--upgrade").stdout)
        self.assertFalse(any("/hooks" in w for w in second_apply["warnings"]), second_apply["warnings"])

        # Probe & status report codex_hooks with zero drift even with no [hooks.state] in config.toml.
        probe_report = json.loads(run_setup_default(self.root, "probe").stdout)
        self.assertTrue(probe_report["installed"]["codex_hooks"])
        status_report = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertEqual(status_report["drift"], [], status_report["drift"])
        self.assertEqual(
            status_report["codex_hooks"],
            {"path": str(codex_hooks_path.resolve()), "installed": True, "up_to_date": True},
        )

        # Redirected --gemini-dir sandbox never touches $HOME/.codex.
        sandbox = self.root / "sandbox-gemini"
        agents_snapshot = codex_agents_path.read_bytes()
        hooks_snapshot = codex_hooks_path.read_bytes()
        apply_profile(self.root, sandbox, "--preset", "recommended")
        run_setup(self.root, sandbox, "uninstall")
        self.assertEqual(codex_agents_path.read_bytes(), agents_snapshot)
        self.assertEqual(codex_hooks_path.read_bytes(), hooks_snapshot)

        # Tampering hooks.json shows up as drift and apply --upgrade repairs it.
        write_json(codex_hooks_path, orca_hooks)
        drift_report = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertFalse(drift_report["codex_hooks"]["installed"])
        self.assertTrue(any(".codex/hooks.json" in item for item in drift_report["drift"]), drift_report["drift"])
        run_setup_default(self.root, "apply", "--upgrade")
        self.assertEqual(json.loads(run_setup_default(self.root, "status").stdout)["drift"], [])

        # Existing hook AFTER pilot stays healthy during status/upgrade, and uninstall fails closed rather than shifting its trust index.
        custom_after_hook = {"hooks": [{"type": "command", "command": "/opt/custom/after-pilot.sh"}]}
        with_after = read_json(codex_hooks_path)
        with_after["hooks"]["Stop"].append(custom_after_hook)
        write_json(codex_hooks_path, with_after)
        after_status = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertEqual(after_status["drift"], [], after_status["drift"])
        blocked_uninstall = run_setup_default(self.root, "uninstall")
        self.assertEqual(blocked_uninstall.returncode, 2)
        self.assertIn("信任索引", blocked_uninstall.stderr)
        self.assertTrue((self.gemini / PROFILE_REL).is_file())
        self.assertEqual(read_json(codex_hooks_path), with_after)
        # Restore trailing pilot layout so uninstall can cleanly remove pilot hooks.
        with_after["hooks"]["Stop"].pop()
        write_json(codex_hooks_path, with_after)

        # Missing profile with residual Codex hooks surfaces residual drift symmetrically with shell_env.
        profile_backup = (self.gemini / PROFILE_REL).read_text(encoding="utf-8")
        (self.gemini / PROFILE_REL).unlink()
        residual_report = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertIn("profile.json 缺失", residual_report["drift"])
        self.assertIn(".codex/hooks.json 仍包含 Turn Pilot Hook", residual_report["drift"])
        (self.gemini / PROFILE_REL).write_text(profile_backup, encoding="utf-8")

        # Uninstall strips AGENTS.md block and pilot hooks while preserving Orca hooks and config.toml.
        uninstall_report = json.loads(run_setup_default(self.root, "uninstall").stdout)
        self.assertIn(".codex/AGENTS.md:managed-block", uninstall_report["removed"])
        self.assertIn(".codex/hooks.json:the-pilot", uninstall_report["removed"])
        self.assertEqual(codex_agents_path.read_text(encoding="utf-8"), user_agents)
        self.assertEqual(read_json(codex_hooks_path), orca_hooks)
        self.assertEqual(config_toml.read_text(encoding="utf-8"), original_toml)
        post_uninstall_status = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertNotIn(".codex/hooks.json 仍包含 Turn Pilot Hook", post_uninstall_status["drift"])

    def test_codex_async_picker_keepalive_guidance_is_codex_only_and_survives_sync(self) -> None:
        # Failure means Codex AGENTS.md lacks the clock.sleep keepalive rule or
        # shell-sleep distinction, leaks Codex-only clock.sleep wording into
        # AGY GEMINI.md or shortcut adaptation, or drifts across `pilot sync`.
        profile = resolve_profile(load_default_profile(), preset="recommended")
        bundle = compile_bundle(profile)

        # AGY GEMINI.md gets the clearer `shell sleep` phrasing without any Codex-only rule.
        self.assertIn("`shell sleep`", bundle.gemini_block)
        self.assertIn("，异步`提问未答`输出 `scene=NONE`；", bundle.gemini_block)
        self.assertNotIn("clock.sleep", bundle.gemini_block)
        self.assertNotIn("Codex 异步选单保活", bundle.gemini_block)

        # Generic host question-tool adaptation (used by shortcuts and scene sync) stays clean.
        adapted_shortcut = runtime.adapt_guidance_for_host(
            "同步调 `ask_question`，异步`提问未答`输出 `scene=NONE`；", "codex"
        )
        self.assertIn("`request_user_input` / `request_user_input_async`", adapted_shortcut)
        self.assertNotIn("clock.sleep", adapted_shortcut)
        self.assertNotIn("Codex 异步选单保活", adapted_shortcut)

        # Codex AGENTS.md gets the single keepalive rule above SCENES_BEGIN and drops the contradiction.
        merged = profile_compiler.merge_codex_agents_md("# Codex Header\n", bundle.gemini_block)
        self.assertIn("`shell sleep`", merged)
        self.assertIn("Codex 异步选单保活", merged)
        self.assertIn("`clock.sleep`", merged)
        self.assertIn(
            "，异步`提问未答`须先按下方 Codex 选单保活规则等待，超时未答再输出 `scene=NONE`；",
            merged,
        )
        self.assertNotIn("，异步`提问未答`输出 `scene=NONE`；", merged)
        self.assertLess(
            merged.index("Codex 异步选单保活"),
            merged.index(profile_compiler.SCENES_BEGIN),
        )
        self.assertEqual(profile_compiler.merge_codex_agents_md(merged, bundle.gemini_block), merged)

        # Full default install + `pilot sync` preserves the Codex rule above SCENES_BEGIN with zero drift.
        self.codex.mkdir(parents=True, exist_ok=True)
        codex_agents = self.codex / "AGENTS.md"
        codex_agents.write_text("# Codex User Header\n", encoding="utf-8")
        self.assertEqual(run_setup_default(self.root, "apply", "--preset", "recommended").returncode, 0)
        self.assertEqual(json.loads(run_setup_default(self.root, "status").stdout)["drift"], [])
        self.assertNotIn("clock.sleep", (self.gemini / GEMINI_REL).read_text(encoding="utf-8"))

        scene_file = self.gemini / SCENES_REL / "01-plan-and-orchestrate.md"
        original_scene = scene_file.read_text(encoding="utf-8")
        scene_file.write_text(original_scene + "\n- Keepalive sync check.\n", encoding="utf-8")
        sync_res = run_default_engine(self.root, self.gemini, self.state, "sync")
        self.assertEqual(sync_res.returncode, 0, sync_res.stderr)
        synced_agents = codex_agents.read_text(encoding="utf-8")
        self.assertIn("Keepalive sync check.", synced_agents)
        self.assertIn("Codex 异步选单保活", synced_agents)
        self.assertLess(
            synced_agents.index("Codex 异步选单保活"),
            synced_agents.index(profile_compiler.SCENES_BEGIN),
        )
        self.assertNotIn("clock.sleep", (self.gemini / GEMINI_REL).read_text(encoding="utf-8"))

        scene_file.write_text(original_scene, encoding="utf-8")
        self.assertEqual(run_default_engine(self.root, self.gemini, self.state, "sync").returncode, 0)
        self.assertEqual(json.loads(run_setup_default(self.root, "status").stdout)["drift"], [])


class CodexHostRuntimeTest(unittest.TestCase):
    """End-to-end runtime contracts for Codex CLI (`--host codex`) hooks and sync."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.gemini = self.root / "gemini"
        self.state = self.root / "state"
        self.workspace = self.root / "ws"
        self.osc_target = self.root / "codex-osc.log"
        write_json(self.workspace / ".pilot/project.json", PROJECT)
        fake_orca(self.root)
        apply_profile(self.root, self.gemini, "--preset", "recommended")

    def write_rollout(self, name: str, records: list[dict]) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
            encoding="utf-8",
        )
        return path

    def append_rollout(self, path: Path, *records: dict) -> None:
        with path.open("a", encoding="utf-8") as handle:
            for item in records:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")

    def codex_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "THE_PILOT_OSC_TARGET": str(self.osc_target),
            "FAKE_AGENT_IDENTITY": "codex",
            "FAKE_WORKTREE_PATH": str(self.workspace),
            "THE_PILOT_POST_STOP_SETTLE_MS": "400",
        }
        if extra:
            env.update(extra)
        return env

    def wait_for_sends(self, expected_count: int, *, timeout: float = 3.0) -> list[list[str]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            current = send_calls(self.root)
            if len(current) >= expected_count:
                return current
            time.sleep(0.02)
        return send_calls(self.root)

    def wait_for_delivery_settled(self, cid: str, *, timeout: float = 3.0) -> dict:
        deadline = time.monotonic() + timeout
        state: dict = {}
        while time.monotonic() < deadline:
            state = read_state(self.state, cid)
            if state and state.get("delivery_status") != "pending":
                return state
            time.sleep(0.02)
        return state

    def delivery_events(self, cid: str, name: str) -> list[dict]:
        log_file = self.state / "pilot.log"
        if not log_file.is_file():
            return []
        events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [item for item in events if item.get("cid") == cid and item.get("event") == name]

    def deferred_codex_deliver(
        self,
        cid: str,
        rollout: Path,
        *,
        turn_id: str = "t1",
        extra_env: dict[str, str] | None = None,
        spawn_fails: bool = False,
    ) -> list[str]:
        """Capture Codex Stop's detached `deliver` command without timing guesses."""
        command: list[str] = []
        real_popen = subprocess.Popen

        def defer_child(argv, **options):
            if argv[2:3] == ["deliver"]:
                command.extend(argv[2:])
                if spawn_fails:
                    raise OSError("cannot launch codex deliver")
                return None
            return real_popen(argv, **options)

        pilot_dir = self.gemini / "config/the-pilot"
        with mock.patch.dict(
            os.environ,
            engine_env(self.root, self.gemini, self.state, self.codex_env(extra_env)),
            clear=True,
        ), mock.patch.multiple(
            runtime,
            GEMINI_DIR=self.gemini,
            PILOT_DIR=pilot_dir,
            PROFILE_PATH=self.gemini / PROFILE_REL,
            SCENES_DIR=self.gemini / SCENES_REL,
            STATE_DIR=self.state,
            LOG_PATH=self.state / "pilot.log",
        ), mock.patch.object(subprocess, "Popen", side_effect=defer_child):
            result, frame = runtime._evaluate_stop(
                {
                    "session_id": cid,
                    "turn_id": turn_id,
                    "transcript_path": str(rollout),
                    "cwd": str(self.workspace),
                    "hook_event_name": "Stop",
                },
                host="codex",
            )
        self.assertEqual(result, {})
        self.assertEqual(frame, "")
        self.assertEqual(command[:1], ["deliver"], "Codex Stop did not spawn detached deliver")
        return command

    def run_codex_deliver(
        self,
        command: list[str],
        *,
        extra_env: dict[str, str] | None = None,
        parent_pid: int | None = None,
        script: Path | None = None,
    ) -> subprocess.CompletedProcess:
        argv = command.copy()
        argv[argv.index("--parent-pid") + 1] = str(2 ** 30 if parent_pid is None else parent_pid)
        if script is not None:
            return subprocess.run(
                [sys.executable, str(script), *argv],
                capture_output=True,
                text=True,
                env=engine_env(self.root, self.gemini, self.state, self.codex_env(extra_env)),
                timeout=30,
            )
        return run_engine(
            self.root,
            self.gemini,
            self.state,
            *argv,
            extra_env=self.codex_env(extra_env),
        )

    def prompt_hook(
        self,
        session_id: str,
        prompt: str,
        rollout: Path,
        *,
        turn_id: str = "turn-1",
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        body = {
            "session_id": session_id,
            "turn_id": turn_id,
            "transcript_path": str(rollout),
            "cwd": str(cwd or self.workspace),
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
        }
        return run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--host",
            "codex",
            "--event",
            "UserPromptSubmit",
            stdin=json.dumps(body, ensure_ascii=False),
            extra_env=self.codex_env(extra_env),
        )

    def stop_hook(
        self,
        session_id: str,
        rollout: Path,
        *,
        turn_id: str = "turn-1",
        stop_hook_active: bool = False,
        last_assistant_message: str = "",
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        body = {
            "session_id": session_id,
            "turn_id": turn_id,
            "transcript_path": str(rollout),
            "cwd": str(cwd or self.workspace),
            "hook_event_name": "Stop",
            "stop_hook_active": stop_hook_active,
            "last_assistant_message": last_assistant_message,
        }
        return run_engine(
            self.root,
            self.gemini,
            self.state,
            "hook",
            "--host",
            "codex",
            "--event",
            "Stop",
            stdin=json.dumps(body, ensure_ascii=False),
            extra_env=self.codex_env(extra_env),
        )

    def additional_context(self, result: subprocess.CompletedProcess) -> str:
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        if not data:
            return ""
        self.assertNotIn("injectSteps", data)
        output = data["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        return str(output["additionalContext"])

    def test_codex_prompt_entry_shortcuts_overlay_controls_turn1_complete_and_zero_osc(self) -> None:
        # Failure means Codex UserPromptSubmit breaks shortcut/overlay/control
        # expansion, uses AGY injectSteps format, treats a minimal Turn-1 rollout
        # as incomplete, emits AGY OSC frames, or accepts unsupported events.
        cid = "codex-prompt-1"
        minimal_rollout = self.write_rollout(
            "turn1.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"type": "turn_context", "payload": {"turn_id": "t1"}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "# AGENTS.md bootstrap"}],
                    },
                },
            ],
        )

        # Universal entry shortcut + workspace .pilot/project.json overlay via cwd.
        r_ctx = self.additional_context(self.prompt_hook(cid, "r auth", minimal_rollout, turn_id="t1"))
        self.assertIn("【Pilot 启动口令 `r` 展开】", r_ctx)
        self.assertIn("auth", r_ctx)

        fb_ctx = self.additional_context(self.prompt_hook(cid, ",fb 42", minimal_rollout, turn_id="t2"))
        self.assertIn("【Pilot 快捷命令 `,fb` 展开】", fb_ctx)
        self.assertIn("42", fb_ctx)

        # Control commands: ,mode, ,worker, ,rr, ,loop.
        mode_ctx = self.additional_context(self.prompt_hook(cid, ",mode confirm", minimal_rollout, turn_id="t3"))
        self.assertIn("`confirm`", mode_ctx)
        worker_ctx = self.additional_context(self.prompt_hook(cid, ",worker codex", minimal_rollout, turn_id="t4"))
        self.assertIn("--agent codex", worker_ctx)
        loop_ctx = self.additional_context(self.prompt_hook(cid, ",loop 2 检查架构", minimal_rollout, turn_id="t5"))
        self.assertIn("第 1/2 波", loop_ctx)
        self.assertIn("`request_user_input` / `request_user_input_async`", loop_ctx)
        self.assertNotIn("ask_question", loop_ctx)
        rr_ctx = self.additional_context(self.prompt_hook(cid, ",rr 边界", minimal_rollout, turn_id="t6"))
        self.assertIn("单波次主题复审", rr_ctx)
        self.assertNotIn("loop", read_state(self.state, cid))

        # Minimal Turn-1 rollout is complete=True so no incomplete warning is logged
        # and `,pilot recover` works on a corrupt session file.
        log_text = (self.state / "pilot.log").read_text(encoding="utf-8")
        self.assertNotIn("pre_invocation_transcript_incomplete", log_text)
        state_path(self.state, cid).write_text("{corrupt", encoding="utf-8")
        rec_ctx = self.additional_context(self.prompt_hook(cid, ",pilot recover", minimal_rollout, turn_id="t7"))
        self.assertIn("会话状态已恢复", rec_ctx)

        # Codex never writes OSC 7501.
        self.assertFalse(self.osc_target.exists())

        # Unsupported events fail closed on host=codex.
        for bad_event in ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse"):
            bad = run_engine(
                self.root,
                self.gemini,
                self.state,
                "hook",
                "--host",
                "codex",
                "--event",
                bad_event,
                stdin="{}",
            )
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(json.loads(bad.stderr)["error"], "unsupported_event")

    def test_codex_stop_delivery_confirm_delivery_and_pause_prefill(self) -> None:
        # Failure means Codex Stop sends to an antigravity terminal instead of
        # codex, emits OSC 7501, fails to verify delivery on Codex rollout, or
        # presses Enter on gate=pause / confirm mode.
        cid = "codex-delivery-1"
        prompt_text = "进入下一阶段收敛"
        mixed_terminals = json.dumps(
            [
                {
                    "handle": "term_agy",
                    "agentIdentity": "antigravity",
                    "connected": True,
                    "writable": True,
                    "worktreePath": str(self.workspace),
                    "incarnationId": "agy-1",
                },
                {
                    "handle": "term_codex",
                    "agentIdentity": "codex",
                    "connected": True,
                    "writable": True,
                    "worktreePath": str(self.workspace),
                    "incarnationId": "codex-1",
                },
            ]
        )
        turn1_rollout = self.write_rollout(
            "delivery.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
            ],
        )
        self.additional_context(
            self.prompt_hook(cid, "开始", turn1_rollout, turn_id="t1")
        )
        tag = f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{prompt_text}", "2": "备选"}} -->'
        self.write_rollout(
            "delivery.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "开始", "turn_id": "t1"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": f"完成分析。\n{tag}"}],
                    },
                },
            ],
        )
        prompt_receipt = json.dumps(
            {
                "requestId": "req-codex-1",
                "observation": "supported",
                "stages": ["submitted"],
                "processIncarnation": "codex-1",
            }
        )
        # Stop returns immediately without invoking `orca terminal send` synchronously;
        # detached `deliver` waits for Stop exit + `event_msg/task_complete`, then sends
        # once and confirms in-process without spawning a second child.
        stop_res = self.stop_hook(
            cid,
            turn1_rollout,
            turn_id="t1",
            extra_env={
                "FAKE_TERMINALS_JSON": mixed_terminals,
                "FAKE_SEND_PROMPT": prompt_receipt,
                "THE_PILOT_POST_STOP_SETTLE_MS": "2000",
                "THE_PILOT_CONFIRM_TIMEOUT_MS": "1000",
                "THE_PILOT_STOP_EXIT_TIMEOUT_MS": "300",
            },
        )
        self.assertEqual(stop_res.returncode, 0, stop_res.stderr)
        self.assertEqual(json.loads(stop_res.stdout), {})
        # Stop exited immediately while `deliver` waits for `task_complete` (no deadlock).
        self.assertEqual(send_calls(self.root), [])
        self.assertEqual(read_state(self.state, cid)["delivery_status"], "pending")

        # Codex writes `event_msg/task_complete` after Stop exits -> `deliver` wakes and sends once.
        self.append_rollout(turn1_rollout, {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}})
        sends = self.wait_for_sends(1, timeout=1.5)
        self.assertEqual(len(sends), 1)
        self.assertIn("term_codex", sends[0])
        self.assertIn("--enter", sends[0])
        self.assertIn(prompt_text, sends[0])

        # Append the new Codex UserMessage to rollout so in-process confirmation verifies it.
        with turn1_rollout.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "t2",
                            "item": {
                                "type": "UserMessage",
                                "content": [{"type": "text", "text": prompt_text}],
                            },
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.delivery_events(cid, "auto_submitted"):
                break
            time.sleep(0.03)
        self.assertEqual(read_state(self.state, cid).get("delivery_request_id"), "")
        self.assertTrue(self.delivery_events(cid, "auto_submitted"))
        self.assertFalse(self.osc_target.exists())

        # gate=pause also waits for `task_complete` (no send before, prompt send after),
        # prefills without --enter, and stores candidates for `,2`.
        cid2 = "codex-pause-1"
        pause_rollout = self.write_rollout(
            "pause.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid2}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "设计方案"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "pause", "1": "按主推实施", "2": "只先做阶段一"} -->',
                            }
                        ],
                    },
                },
            ],
        )
        sends_before = len(send_calls(self.root))
        pause_res = self.stop_hook(
            cid2,
            pause_rollout,
            turn_id="t1",
            extra_env={"FAKE_TERMINALS_JSON": mixed_terminals, "THE_PILOT_POST_STOP_SETTLE_MS": "2000"},
        )
        self.assertEqual(pause_res.returncode, 0, pause_res.stderr)
        self.assertEqual(json.loads(pause_res.stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)
        self.assertEqual(read_state(self.state, cid2)["delivery_status"], "pending")
        self.append_rollout(pause_rollout, {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}})
        new_sends = self.wait_for_sends(sends_before + 1, timeout=1.5)[sends_before:]
        self.assertEqual(len(new_sends), 1)
        self.assertIn("term_codex", new_sends[0])
        self.assertNotIn("--enter", new_sends[0])
        self.assertEqual(self.wait_for_delivery_settled(cid2)["delivery_status"], "prefilled")

        cand2 = self.additional_context(self.prompt_hook(cid2, ",2 补充单测", pause_rollout, turn_id="t2"))
        self.assertIn("只先做阶段一", cand2)
        self.assertIn("补充单测", cand2)
        self.assertFalse(self.osc_target.exists())

    def test_codex_receiptless_unknown_unfreezes_on_matching_prompt_and_preserves_pending_crash_freeze(self) -> None:
        """Failure means Codex stays frozen after a timed-out send whose prompt later lands, or unfreezes a crashed pending delivery prematurely."""
        cid = "codex-unknown-unfreeze"
        prompt1 = "进入下一波审查"
        rollout = self.write_rollout(
            "codex-unknown.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{prompt1}"}} -->',
                            }
                        ],
                    },
                },
            ],
        )
        cmd = self.deferred_codex_deliver(cid, rollout, turn_id="t1")
        with rollout.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}}) + "\n")
        res = self.run_codex_deliver(
            cmd,
            extra_env={"FAKE_SEND_SLEEP_MS": "250", "THE_PILOT_SEND_TIMEOUT_MS": "50"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        state = read_state(self.state, cid)
        self.assertEqual(state["delivery_status"], "unknown")
        self.assertEqual(state["unconfirmed_request_id"], "")
        self.assertEqual(state["consecutive_auto_turns"], 1)

        # Prompt arrives as next UserPromptSubmit -> unfreezes delivery_status to "none".
        self.assertEqual(self.prompt_hook(cid, prompt1, rollout, turn_id="t2").returncode, 0)
        after_entry = read_state(self.state, cid)
        self.assertEqual(after_entry["delivery_status"], "none")
        self.assertEqual(after_entry["consecutive_auto_turns"], 1)
        events = self.delivery_events(cid, "auto_submitted")
        self.assertEqual(len(events), 1)
        self.assertIs(events[0]["verified"], True)
        self.assertIs(events[0]["late"], True)
        self.assertNotIn("request_id", events[0])

        # Next Stop is unfrozen and spawns deliver cleanly.
        with rollout.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "t2",
                            "item": {"type": "UserMessage", "content": [{"type": "text", "text": prompt1}]},
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "第三波收敛"} -->',
                                }
                            ],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        cmd2 = self.deferred_codex_deliver(cid, rollout, turn_id="t2")
        self.assertEqual(cmd2[:1], ["deliver"])
        self.assertEqual(read_state(self.state, cid)["consecutive_auto_turns"], 2)

        # Crashed `deliver` leaving `delivery_status == "pending"` MUST remain frozen on matching input until manual input.
        cid_crash = "codex-pending-crash"
        crash_prompt = "自动续跑"
        crash_rollout = self.write_rollout(
            "codex-crash.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid_crash}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{crash_prompt}"}} -->',
                            }
                        ],
                    },
                },
            ],
        )
        self.deferred_codex_deliver(cid_crash, crash_rollout, turn_id="t1")
        self.assertEqual(read_state(self.state, cid_crash)["delivery_status"], "pending")
        self.assertEqual(self.prompt_hook(cid_crash, crash_prompt, crash_rollout, turn_id="t2").returncode, 0)
        self.assertEqual(read_state(self.state, cid_crash)["delivery_status"], "pending")
        with crash_rollout.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "t2",
                            "item": {"type": "UserMessage", "content": [{"type": "text", "text": crash_prompt}]},
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "不应发送"} -->',
                                }
                            ],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        sends_before = len(send_calls(self.root))
        frozen = self.stop_hook(cid_crash, crash_rollout, turn_id="t2")
        self.assertEqual(json.loads(frozen.stdout), {})
        self.assertEqual(read_state(self.state, cid_crash)["delivery_status"], "pending")
        self.assertEqual(len(send_calls(self.root)), sends_before)
        self.assertTrue(self.delivery_events(cid_crash, "stop_delivery_frozen"))
        self.assertEqual(self.prompt_hook(cid_crash, "我自己处理", crash_rollout, turn_id="t3").returncode, 0)
        self.assertEqual(read_state(self.state, cid_crash)["delivery_status"], "cleared")

    def test_codex_deliver_spawn_failure_stop_still_running_and_hidden_parser(self) -> None:
        """Failure means failed Codex deliver launch or live Stop parent leaves delivery stuck in pending or leaks `deliver` into CLI help."""
        self.assertNotIn("deliver", runtime.build_parser().format_help())
        for gate, expected_status in (("auto", "rejected"), ("pause", "none")):
            with self.subTest(phase="spawn_failure", gate=gate):
                cid = f"codex-spawn-fail-{gate}"
                rollout = self.write_rollout(
                    f"spawn-fail-{gate}.jsonl",
                    [
                        {"type": "session_meta", "payload": {"id": cid}},
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "turn_id": "t1",
                                "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                            },
                        },
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "{gate}", "1": "继续"}} -->',
                                    }
                                ],
                            },
                        },
                    ],
                )
                self.deferred_codex_deliver(cid, rollout, spawn_fails=True)
                state = read_state(self.state, cid)
                self.assertEqual(state["delivery_status"], expected_status)
                self.assertEqual(state.get("consecutive_auto_turns", 0), 0)
                self.assertEqual(state["last_settled_turn_id"], "")
                if gate == "auto":
                    self.assertTrue(self.delivery_events(cid, "auto_submit_rejected"))
                else:
                    self.assertTrue(self.delivery_events(cid, "prefill_not_accepted"))
                    self.assertTrue(self.delivery_events(cid, "prefilled_only"))

        # Parent Stop still alive -> deliver aborts without sending and clears pending.
        cid_live = "codex-stop-still-running"
        live_rollout = self.write_rollout(
            "stop-live.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid_live}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "不应发送"} -->',
                            }
                        ],
                    },
                },
            ],
        )
        cmd = self.deferred_codex_deliver(cid_live, live_rollout)
        sends_before = len(send_calls(self.root))
        res = self.run_codex_deliver(
            cmd,
            parent_pid=os.getpid(),
            extra_env={"THE_PILOT_STOP_EXIT_TIMEOUT_MS": "20"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(send_calls(self.root)), sends_before)
        state = read_state(self.state, cid_live)
        self.assertEqual(state["delivery_status"], "rejected")
        self.assertEqual(state["consecutive_auto_turns"], 0)
        self.assertEqual(self.delivery_events(cid_live, "auto_submit_rejected")[-1]["reason"], "stop_still_running")

    def test_codex_deliver_pre_send_races_abort_or_downgrade_without_leaving_pending(self) -> None:
        """Failure means a mode change, uninstall, abort, incarnation swap, or manual input before Codex deliver sends either sends stale input or leaves delivery stuck in pending."""
        def make_rollout(cid: str, name: str) -> Path:
            return self.write_rollout(
                name,
                [
                    {"type": "session_meta", "payload": {"id": cid}},
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "t1",
                            "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                        },
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "继续推进"} -->',
                                }
                            ],
                        },
                    },
                ],
            )

        # 1. mode switched to off before send -> zero sends, cleared suggestion, delivery_status="none".
        cid_off = "codex-race-off"
        r_off = make_rollout(cid_off, "race-off.jsonl")
        cmd_off = self.deferred_codex_deliver(cid_off, r_off)
        apply_profile(self.root, self.gemini, "--mode", "off")
        sends_before = len(send_calls(self.root))
        self.assertEqual(self.run_codex_deliver(cmd_off).returncode, 0)
        self.assertEqual(len(send_calls(self.root)), sends_before)
        st_off = read_state(self.state, cid_off)
        self.assertEqual(st_off["delivery_status"], "none")
        self.assertEqual(st_off["consecutive_auto_turns"], 0)
        self.assertEqual(st_off["candidates"], [])

        # 2. mode switched to confirm before send -> downgrades to prefill (no --enter), count rolled back.
        apply_profile(self.root, self.gemini, "--mode", "gate")
        cid_confirm = "codex-race-confirm"
        r_confirm = make_rollout(cid_confirm, "race-confirm.jsonl")
        cmd_confirm = self.deferred_codex_deliver(cid_confirm, r_confirm)
        self.append_rollout(r_confirm, {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}})
        apply_profile(self.root, self.gemini, "--mode", "confirm")
        sends_before = len(send_calls(self.root))
        self.assertEqual(self.run_codex_deliver(cmd_confirm).returncode, 0)
        new_sends = send_calls(self.root)[sends_before:]
        self.assertEqual(len(new_sends), 1)
        self.assertNotIn("--enter", new_sends[0])
        st_confirm = read_state(self.state, cid_confirm)
        self.assertEqual(st_confirm["delivery_status"], "prefilled")
        self.assertEqual(st_confirm["consecutive_auto_turns"], 0)
        self.assertEqual(st_confirm["auto_submitted_text"], "")

        # 2b. t1 task_complete followed by t2 task_started (no UserMessage yet) -> aborts with zero sends.
        apply_profile(self.root, self.gemini, "--mode", "gate")
        cid_next = "codex-race-next-task-started"
        r_next = make_rollout(cid_next, "race-next.jsonl")
        cmd_next = self.deferred_codex_deliver(cid_next, r_next)
        self.append_rollout(
            r_next,
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}},
        )
        sends_before = len(send_calls(self.root))
        self.assertEqual(self.run_codex_deliver(cmd_next).returncode, 0)
        self.assertEqual(len(send_calls(self.root)), sends_before)
        st_next = read_state(self.state, cid_next)
        self.assertEqual(st_next["delivery_status"], "none")
        self.assertEqual(st_next["consecutive_auto_turns"], 0)
        self.assertTrue(self.delivery_events(cid_next, "stop_transcript_changed"))

        # 2c. Missing task_complete until settle timeout -> aborts with zero sends and stop_turn_incomplete.
        cid_incomp = "codex-race-no-task-complete"
        r_incomp = make_rollout(cid_incomp, "race-incomp.jsonl")
        cmd_incomp = self.deferred_codex_deliver(cid_incomp, r_incomp)
        sends_before = len(send_calls(self.root))
        self.assertEqual(
            self.run_codex_deliver(cmd_incomp, extra_env={"THE_PILOT_POST_STOP_SETTLE_MS": "30"}).returncode, 0
        )
        self.assertEqual(len(send_calls(self.root)), sends_before)
        st_incomp = read_state(self.state, cid_incomp)
        self.assertEqual(st_incomp["delivery_status"], "none")
        self.assertEqual(st_incomp["consecutive_auto_turns"], 0)
        self.assertTrue(self.delivery_events(cid_incomp, "stop_turn_incomplete"))

        # 3. turn_aborted before send -> zero sends, delivery_status="none".
        apply_profile(self.root, self.gemini, "--mode", "gate")
        cid_abort = "codex-race-abort"
        r_abort = make_rollout(cid_abort, "race-abort.jsonl")
        cmd_abort = self.deferred_codex_deliver(cid_abort, r_abort)
        with r_abort.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t1"}}) + "\n")
        sends_before = len(send_calls(self.root))
        self.assertEqual(self.run_codex_deliver(cmd_abort).returncode, 0)
        self.assertEqual(len(send_calls(self.root)), sends_before)
        st_abort = read_state(self.state, cid_abort)
        self.assertEqual(st_abort["delivery_status"], "none")
        self.assertEqual(st_abort["consecutive_auto_turns"], 0)

        # 4. incarnation replaced before send -> zero sends, delivery_status="rejected".
        cid_inc = "codex-race-incarnation"
        r_inc = make_rollout(cid_inc, "race-inc.jsonl")
        cmd_inc = self.deferred_codex_deliver(cid_inc, r_inc, extra_env={"FAKE_TERMINAL_INCARNATION": "codex-1"})
        sends_before = len(send_calls(self.root))
        self.assertEqual(
            self.run_codex_deliver(cmd_inc, extra_env={"FAKE_TERMINAL_INCARNATION": "codex-2"}).returncode, 0
        )
        self.assertEqual(len(send_calls(self.root)), sends_before)
        st_inc = read_state(self.state, cid_inc)
        self.assertEqual(st_inc["delivery_status"], "rejected")
        self.assertEqual(st_inc["consecutive_auto_turns"], 0)
        self.assertEqual(self.delivery_events(cid_inc, "auto_submit_rejected")[-1]["reason"], "incarnation_replaced")

        # 5. manual UserPromptSubmit arrives before send -> zero sends, new manual turn untouched.
        cid_manual = "codex-race-manual"
        r_manual = make_rollout(cid_manual, "race-manual.jsonl")
        cmd_manual = self.deferred_codex_deliver(cid_manual, r_manual)
        self.assertEqual(self.prompt_hook(cid_manual, "改做别的任务", r_manual, turn_id="t2").returncode, 0)
        expected_state = read_state(self.state, cid_manual)
        sends_before = len(send_calls(self.root))
        self.assertEqual(self.run_codex_deliver(cmd_manual).returncode, 0)
        self.assertEqual(len(send_calls(self.root)), sends_before)
        self.assertEqual(read_state(self.state, cid_manual), expected_state)

        # 6. uninstall before send -> zero sends, catches config_missing and clears pending + candidates.
        cid_uninst = "codex-race-uninstall"
        r_uninst = make_rollout(cid_uninst, "race-uninstall.jsonl")
        cmd_uninst = self.deferred_codex_deliver(cid_uninst, r_uninst)
        uninst_res = run_setup(self.root, self.gemini, "uninstall")
        self.assertEqual(uninst_res.returncode, 0, uninst_res.stderr)
        sends_before = len(send_calls(self.root))
        # In production `deliver` is already loaded in memory when `uninstall` removes the installed copy.
        self.assertEqual(
            self.run_codex_deliver(cmd_uninst, script=SCRIPTS_DIR / "assets/runtime.py").returncode, 0
        )
        self.assertEqual(len(send_calls(self.root)), sends_before)
        st_uninst = read_state(self.state, cid_uninst)
        self.assertEqual(st_uninst["delivery_status"], "none")
        self.assertEqual(st_uninst["consecutive_auto_turns"], 0)
        self.assertEqual(st_uninst["candidates"], [])

    def test_codex_deliver_inflight_prompt_arrival_unfreezes_auto_submit_and_preserves_manual(self) -> None:
        """Failure means UserPromptSubmit arriving while `orca terminal send` is in flight either deadlocks on locks, leaves auto-submit frozen in pending, or gets overwritten when manual."""
        for case, incoming_prompt, extra_send in (
            ("auto-accepted", "自动推进下一步", {}),
            ("auto-unknown", "自动推进下一步", {"FAKE_SEND_RESULT": "invalid"}),
            ("manual-accepted", "用户手动打断输入", {}),
        ):
            with self.subTest(case=case):
                cid = f"codex-inflight-{case}"
                auto_prompt = "自动推进下一步"
                rollout = self.write_rollout(
                    f"inflight-{case}.jsonl",
                    [
                        {"type": "session_meta", "payload": {"id": cid}},
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "turn_id": "t1",
                                "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                            },
                        },
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{auto_prompt}"}} -->',
                                    }
                                ],
                            },
                        },
                        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
                    ],
                )
                cmd = self.deferred_codex_deliver(cid, rollout, turn_id="t1")
                hook_cmd = [
                    sys.executable, str(self.gemini / ENGINE_REL),
                    "hook", "--host", "codex", "--event", "UserPromptSubmit",
                ]
                hook_stdin = json.dumps(
                    {
                        "session_id": cid,
                        "turn_id": "t2",
                        "transcript_path": str(rollout),
                        "cwd": str(self.workspace),
                        "hook_event_name": "UserPromptSubmit",
                        "prompt": incoming_prompt,
                    },
                    ensure_ascii=False,
                )
                res = self.run_codex_deliver(
                    cmd,
                    extra_env={
                        "FAKE_SEND_MUTATION": json.dumps(hook_cmd),
                        "FAKE_SEND_MUTATION_STDIN": hook_stdin,
                        **extra_send,
                    },
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                state = read_state(self.state, cid)
                if incoming_prompt == auto_prompt:
                    self.assertEqual(state["delivery_status"], "none")
                    self.assertEqual(state["consecutive_auto_turns"], 1)
                    events = self.delivery_events(cid, "auto_submitted")
                    self.assertEqual(len(events), 1)
                    self.assertIs(events[0]["verified"], True)
                else:
                    self.assertEqual(state["delivery_status"], "cleared")
                    self.assertEqual(state["consecutive_auto_turns"], 0)
                    self.assertEqual(state["last_settled_turn_id"], "")
                    self.assertTrue(self.delivery_events(cid, "auto_submit_superseded"))

    def test_codex_deliver_empty_catchup_stays_frozen_and_fast_turn2_settles_once(self) -> None:
        """Failure means empty-input catch-up falsely verifies pending delivery, or a fast Turn 2 Stop that froze behind in-flight Turn 1 deliver drops its suggestion (including ,loop wave 2)."""
        # 1. Empty-input Stop catch-up leaving `pending` followed by `deliver` returning `unknown`
        # must NOT log `auto_submitted(verified=True)` and must keep `delivery_status == "pending"`.
        cid_empty = "codex-empty-catchup-pending"
        auto_prompt = "自动推进下一步"
        r_empty = self.write_rollout(
            "empty-catchup.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid_empty}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{auto_prompt}"}} -->',
                            }
                        ],
                    },
                },
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        cmd_empty = self.deferred_codex_deliver(cid_empty, r_empty, turn_id="t1")
        mut_script = self.root / "mut_empty_catchup.py"
        mut_script.write_text(
            "import json, pathlib, subprocess, sys\n"
            f"rollout = pathlib.Path({str(r_empty)!r})\n"
            "with rollout.open('a', encoding='utf-8') as h:\n"
            "    h.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'item_completed', 'turn_id': 't2', 'item': {'type': 'UserMessage', 'content': [{'type': 'text', 'text': ''}]}}}) + '\\n')\n"
            "    h.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '<!-- pilot: {\"scene\": \"NONE\"} -->'}]}}) + '\\n')\n"
            f"body = json.dumps({{'session_id': {cid_empty!r}, 'turn_id': 't2', 'transcript_path': str(rollout), 'cwd': {str(self.workspace)!r}, 'hook_event_name': 'Stop'}})\n"
            f"subprocess.run([sys.executable, {str(self.gemini / ENGINE_REL)!r}, 'hook', '--host', 'codex', '--event', 'Stop'], input=body, text=True, check=True)\n",
            encoding="utf-8",
        )
        res_empty = self.run_codex_deliver(
            cmd_empty,
            extra_env={
                "FAKE_SEND_MUTATION": json.dumps([sys.executable, str(mut_script)]),
                "FAKE_SEND_RESULT": "invalid",
            },
        )
        self.assertEqual(res_empty.returncode, 0, res_empty.stderr)
        self.assertEqual(read_state(self.state, cid_empty)["delivery_status"], "pending")
        self.assertEqual(self.delivery_events(cid_empty, "auto_submitted"), [])

        # 2. Fast Turn 2 completing during in-flight Turn 1 deliver settles Turn 2 once — including when
        # task_complete(t2) is flushed AFTER deliver(t1) receives its receipt and unfreezes delivery_status,
        # across both normal UserPromptSubmit and missed-UserPromptSubmit catch-up with ,loop wave 2.
        for mode_label, use_loop_catchup, delayed_task_complete in (
            ("normal-prompt", False, False),
            ("loop-catchup", True, False),
            ("normal-delayed-task-complete", False, True),
            ("catchup-delayed-task-complete", True, True),
        ):
            with self.subTest(mode=mode_label):
                cid = f"codex-fast-t2-{mode_label}"
                t2_prompt = "第 2 波自动推进"
                t3_prompt = "第 3 波自动推进"
                rollout = self.write_rollout(
                    f"fast-t2-{mode_label}.jsonl",
                    [{"type": "session_meta", "payload": {"id": cid}}],
                )
                t1_input = ",loop 3 目标" if use_loop_catchup else "开始"
                self.assertEqual(self.prompt_hook(cid, t1_input, rollout, turn_id="t1").returncode, 0)
                t1_tag = (
                    f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{t2_prompt}"}} -->'
                    if use_loop_catchup
                    else f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{t2_prompt}"}} -->'
                )
                self.append_rollout(
                    rollout,
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "t1",
                            "item": {"type": "UserMessage", "content": [{"type": "text", "text": t1_input}]},
                        },
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": t1_tag}],
                        },
                    },
                    {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
                )
                cmd1 = self.deferred_codex_deliver(cid, rollout, turn_id="t1")
                t2_tag = (
                    f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{t3_prompt}"}} -->'
                    if use_loop_catchup
                    else f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{t3_prompt}"}} -->'
                )
                marker = self.root / f"ran-t2-{mode_label}"
                mut = self.root / f"mut_fast_t2_{mode_label}.py"
                mut.write_text(
                    "import json, pathlib, subprocess, sys\n"
                    f"marker = pathlib.Path({str(marker)!r})\n"
                    "if marker.exists():\n"
                    "    raise SystemExit(0)\n"
                    "marker.write_text('1', encoding='utf-8')\n"
                    f"rollout = pathlib.Path({str(rollout)!r})\n"
                    f"engine = {str(self.gemini / ENGINE_REL)!r}\n"
                    + (
                        ""
                        if use_loop_catchup
                        else (
                            f"up_body = json.dumps({{'session_id': {cid!r}, 'turn_id': 't2', 'transcript_path': str(rollout), 'cwd': {str(self.workspace)!r}, 'hook_event_name': 'UserPromptSubmit', 'prompt': {t2_prompt!r}}})\n"
                            "subprocess.run([sys.executable, engine, 'hook', '--host', 'codex', '--event', 'UserPromptSubmit'], input=up_body, text=True, check=True)\n"
                        )
                    )
                    + "with rollout.open('a', encoding='utf-8') as h:\n"
                    f"    h.write(json.dumps({{'type': 'event_msg', 'payload': {{'type': 'task_started', 'turn_id': 't2'}}}}) + '\\n')\n"
                    f"    h.write(json.dumps({{'type': 'event_msg', 'payload': {{'type': 'item_completed', 'turn_id': 't2', 'item': {{'type': 'UserMessage', 'content': [{{'type': 'text', 'text': {t2_prompt!r}}}]}}}}}}) + '\\n')\n"
                    f"    h.write(json.dumps({{'type': 'response_item', 'payload': {{'type': 'message', 'role': 'assistant', 'content': [{{'type': 'output_text', 'text': {t2_tag!r}}}]}}}}) + '\\n')\n"
                    f"stop_body = json.dumps({{'session_id': {cid!r}, 'turn_id': 't2', 'transcript_path': str(rollout), 'cwd': {str(self.workspace)!r}, 'hook_event_name': 'Stop'}})\n"
                    "subprocess.run([sys.executable, engine, 'hook', '--host', 'codex', '--event', 'Stop'], input=stop_body, text=True, check=True)\n"
                    + (
                        ""
                        if delayed_task_complete
                        else "with rollout.open('a', encoding='utf-8') as h:\n"
                        "    h.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 't2'}}) + '\\n')\n"
                    ),
                    encoding="utf-8",
                )
                sends_before = len(send_calls(self.root))
                if delayed_task_complete:
                    argv1 = cmd1.copy()
                    argv1[argv1.index("--parent-pid") + 1] = str(2 ** 30)
                    proc = subprocess.Popen(
                        [sys.executable, str(self.gemini / ENGINE_REL), *argv1],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        env=engine_env(
                            self.root,
                            self.gemini,
                            self.state,
                            self.codex_env(
                                {
                                    "FAKE_SEND_MUTATION": json.dumps([sys.executable, str(mut)]),
                                    "THE_PILOT_POST_STOP_SETTLE_MS": "2000",
                                }
                            ),
                        ),
                    )
                    # Wait deterministically until deliver(t1) got its receipt and unfroze delivery_status == "none".
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if read_state(self.state, cid).get("delivery_status") == "none":
                            break
                        time.sleep(0.02)
                    self.assertEqual(read_state(self.state, cid).get("delivery_status"), "none")
                    self.assertEqual(len(send_calls(self.root)), sends_before + 1)
                    # Now flush task_complete(t2) -> replay loop wakes and settles Turn 2 once!
                    self.append_rollout(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2"}})
                    _, stderr = proc.communicate(timeout=5)
                    self.assertEqual(proc.returncode, 0, stderr)
                else:
                    res1 = self.run_codex_deliver(
                        cmd1,
                        extra_env={"FAKE_SEND_MUTATION": json.dumps([sys.executable, str(mut)])},
                    )
                    self.assertEqual(res1.returncode, 0, res1.stderr)
                new_sends = self.wait_for_sends(sends_before + 2, timeout=3.0)[sends_before:]
                self.assertEqual([text_argument(call) for call in new_sends], [t2_prompt, t3_prompt])
                settled = self.wait_for_delivery_settled(cid)
                self.assertEqual(settled["delivery_status"], "accepted")
                if use_loop_catchup:
                    self.assertEqual(settled["loop"]["wave"], 2)

        # 3. Replay refused when terminal incarnation changed between Turn 1 send and Turn 2 replay.
        cid_inc = "codex-replay-incarnation-mismatch"
        t2_inc_prompt = "第二轮推进"
        t3_inc_prompt = "绝不可发往新化身"
        inc_file = self.root / "incarnation.txt"
        inc_file.write_text("codex-1\n", encoding="utf-8")
        r_inc = self.write_rollout(
            "replay-inc.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid_inc}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{t2_inc_prompt}"}} -->',
                            }
                        ],
                    },
                },
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        cmd_inc = self.deferred_codex_deliver(
            cid_inc, r_inc, turn_id="t1", extra_env={"FAKE_TERMINAL_INCARNATION_FILE": str(inc_file)}
        )
        mut_inc = self.root / "mut_replay_inc.py"
        mut_inc.write_text(
            "import json, pathlib, subprocess, sys\n"
            f"rollout = pathlib.Path({str(r_inc)!r})\n"
            f"engine = {str(self.gemini / ENGINE_REL)!r}\n"
            f"up = json.dumps({{'session_id': {cid_inc!r}, 'turn_id': 't2', 'transcript_path': str(rollout), 'cwd': {str(self.workspace)!r}, 'hook_event_name': 'UserPromptSubmit', 'prompt': {t2_inc_prompt!r}}})\n"
            "subprocess.run([sys.executable, engine, 'hook', '--host', 'codex', '--event', 'UserPromptSubmit'], input=up, text=True, check=True)\n"
            "with rollout.open('a', encoding='utf-8') as h:\n"
            f"    h.write(json.dumps({{'type': 'event_msg', 'payload': {{'type': 'item_completed', 'turn_id': 't2', 'item': {{'type': 'UserMessage', 'content': [{{'type': 'text', 'text': {t2_inc_prompt!r}}}]}}}}}}) + '\\n')\n"
            f"    h.write(json.dumps({{'type': 'response_item', 'payload': {{'type': 'message', 'role': 'assistant', 'content': [{{'type': 'output_text', 'text': '<!-- pilot: {{\"scene\": \"plan-and-orchestrate\", \"gate\": \"auto\", \"1\": \"{t3_inc_prompt}\"}} -->'}}]}}}}) + '\\n')\n"
            f"stop_b = json.dumps({{'session_id': {cid_inc!r}, 'turn_id': 't2', 'transcript_path': str(rollout), 'cwd': {str(self.workspace)!r}, 'hook_event_name': 'Stop'}})\n"
            "subprocess.run([sys.executable, engine, 'hook', '--host', 'codex', '--event', 'Stop'], input=stop_b, text=True, check=True)\n"
            "with rollout.open('a', encoding='utf-8') as h:\n"
            "    h.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 't2'}}) + '\\n')\n"
            f"pathlib.Path({str(inc_file)!r}).write_text('codex-2\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        sends_before = len(send_calls(self.root))
        res_inc = self.run_codex_deliver(
            cmd_inc,
            extra_env={
                "FAKE_TERMINAL_INCARNATION_FILE": str(inc_file),
                "FAKE_SEND_MUTATION": json.dumps([sys.executable, str(mut_inc)]),
            },
        )
        self.assertEqual(res_inc.returncode, 0, res_inc.stderr)
        self.assertEqual([text_argument(call) for call in send_calls(self.root)[sends_before:]], [t2_inc_prompt])
        self.assertIn("terminal_incarnation_mismatch", (self.state / "pilot.log").read_text(encoding="utf-8"))
        self.assertEqual(read_state(self.state, cid_inc)["delivery_status"], "none")

        # 4. Matching prompt arrives in-flight followed by definitive rejection (plain refused, permission,
        # incarnation_replaced): obsolete pending reservation is cleared so Turn 2 Stop is NOT frozen,
        # auto-turn count resets to 0, rejection reason is preserved, and replay runs ONLY for plain rejection
        # (never for permission or incarnation_replaced).
        for rej_label, extra_rej, expect_reason, expect_replay in (
            ("plain-rejected", {"FAKE_SEND_ACCEPTED": "0"}, "", True),
            (
                "permission-rejected",
                {"FAKE_SEND_PROMPT": json.dumps({"observation": "permission", "requestId": "R-perm", "stages": ["input_accepted"]})},
                "permission",
                False,
            ),
            (
                "incarnation-rejected",
                {"FAKE_SEND_PROMPT": json.dumps({"observation": "incarnation_replaced", "requestId": "R-inc", "stages": ["input_accepted"]})},
                "incarnation_replaced",
                False,
            ),
        ):
            with self.subTest(rejection=rej_label):
                cid_rej = f"codex-inflight-rej-{rej_label}"
                t2_p = "匹配提示词"
                t3_p = "第二轮后续推进"
                r_rej = self.write_rollout(
                    f"inflight-rej-{rej_label}.jsonl",
                    [
                        {"type": "session_meta", "payload": {"id": cid_rej}},
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "turn_id": "t1",
                                "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                            },
                        },
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "1": "{t2_p}"}} -->',
                                    }
                                ],
                            },
                        },
                        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
                    ],
                )
                cmd_rej = self.deferred_codex_deliver(cid_rej, r_rej, turn_id="t1")
                marker_rej = self.root / f"ran-rej-{rej_label}"
                mut_rej = self.root / f"mut_rej_{rej_label}.py"
                mut_rej.write_text(
                    "import json, pathlib, subprocess, sys\n"
                    f"marker = pathlib.Path({str(marker_rej)!r})\n"
                    "if marker.exists():\n"
                    "    raise SystemExit(0)\n"
                    "marker.write_text('1', encoding='utf-8')\n"
                    f"rollout = pathlib.Path({str(r_rej)!r})\n"
                    f"engine = {str(self.gemini / ENGINE_REL)!r}\n"
                    f"up = json.dumps({{'session_id': {cid_rej!r}, 'turn_id': 't2', 'transcript_path': str(rollout), 'cwd': {str(self.workspace)!r}, 'hook_event_name': 'UserPromptSubmit', 'prompt': {t2_p!r}}})\n"
                    "subprocess.run([sys.executable, engine, 'hook', '--host', 'codex', '--event', 'UserPromptSubmit'], input=up, text=True, check=True)\n"
                    "with rollout.open('a', encoding='utf-8') as h:\n"
                    f"    h.write(json.dumps({{'type': 'event_msg', 'payload': {{'type': 'item_completed', 'turn_id': 't2', 'item': {{'type': 'UserMessage', 'content': [{{'type': 'text', 'text': {t2_p!r}}}]}}}}}}) + '\\n')\n"
                    f"    h.write(json.dumps({{'type': 'response_item', 'payload': {{'type': 'message', 'role': 'assistant', 'content': [{{'type': 'output_text', 'text': '<!-- pilot: {{\"scene\": \"plan-and-orchestrate\", \"gate\": \"auto\", \"1\": \"{t3_p}\"}} -->'}}]}}}}) + '\\n')\n"
                    f"stop_b = json.dumps({{'session_id': {cid_rej!r}, 'turn_id': 't2', 'transcript_path': str(rollout), 'cwd': {str(self.workspace)!r}, 'hook_event_name': 'Stop'}})\n"
                    "subprocess.run([sys.executable, engine, 'hook', '--host', 'codex', '--event', 'Stop'], input=stop_b, text=True, check=True)\n"
                    "with rollout.open('a', encoding='utf-8') as h:\n"
                    "    h.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 't2'}}) + '\\n')\n",
                    encoding="utf-8",
                )
                sends_before = len(send_calls(self.root))
                res_rej = self.run_codex_deliver(
                    cmd_rej,
                    extra_env={
                        "FAKE_SEND_MUTATION": json.dumps([sys.executable, str(mut_rej)]),
                        **extra_rej,
                    },
                )
                self.assertEqual(res_rej.returncode, 0, res_rej.stderr)
                rej_events = self.delivery_events(cid_rej, "auto_submit_rejected")
                self.assertTrue(rej_events)
                if expect_reason:
                    self.assertEqual(rej_events[0].get("reason"), expect_reason)
                    self.assertTrue(rej_events[0].get("request_id"))
                if expect_replay:
                    new_sends = self.wait_for_sends(sends_before + 2, timeout=3.0)[sends_before:]
                    self.assertEqual([text_argument(call) for call in new_sends], [t2_p, t3_p])
                    settled = self.wait_for_delivery_settled(cid_rej)
                    self.assertNotEqual(settled["delivery_status"], "pending")
                else:
                    # Replay skipped on permission/incarnation_replaced, AND Turn 2 is unfrozen for a subsequent Stop!
                    self.assertEqual([text_argument(call) for call in send_calls(self.root)[sends_before:]], [t2_p])
                    st_after = read_state(self.state, cid_rej)
                    self.assertEqual(st_after["delivery_status"], "none")
                    self.assertEqual(st_after["last_settled_turn_id"], "")
                    self.assertEqual(st_after["consecutive_auto_turns"], 0)
                    # A subsequent Stop on Turn 2 is NOT frozen and spawns deliver cleanly.
                    cmd_next = self.deferred_codex_deliver(cid_rej, r_rej, turn_id="t2")
                    self.assertEqual(cmd_next[:1], ["deliver"])
                    self.assertEqual(read_state(self.state, cid_rej)["consecutive_auto_turns"], 1)

    def test_codex_deliver_persistence_failures_fail_closed_with_exit_2(self) -> None:
        """Failure means a state-write error during Codex deliver downgrade or rollback returns 0, skips rollback, or logs a false success event."""
        for label, loop_next in (("downgrade-plain", False), ("downgrade-loop", True)):
            with self.subTest(case=label):
                apply_profile(self.root, self.gemini, "--mode", "gate")
                cid = f"codex-persist-{label}"
                rollout = self.write_rollout(
                    f"persist-{label}.jsonl",
                    [{"type": "session_meta", "payload": {"id": cid}}],
                )
                if loop_next:
                    self.assertEqual(self.prompt_hook(cid, ",loop 3 目标", rollout, turn_id="t1").returncode, 0)
                tag = (
                    '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "继续"} -->'
                    if loop_next
                    else '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "继续"} -->'
                )
                self.append_rollout(
                    rollout,
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "item_completed",
                            "turn_id": "t1",
                            "item": {"type": "UserMessage", "content": [{"type": "text", "text": ",loop 3 目标" if loop_next else "开始"}]},
                        },
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": tag}],
                        },
                    },
                    {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
                )
                cmd = self.deferred_codex_deliver(cid, rollout, turn_id="t1")
                apply_profile(self.root, self.gemini, "--mode", "confirm")
                sends_before = len(send_calls(self.root))
                # Pre-create log + log lock so log_event can append while atomic session temp-file creation fails in 0o555 dir.
                (self.state / "pilot.log").touch()
                (self.state / "pilot.log.lock").touch()
                self.state.chmod(0o555)
                try:
                    res = self.run_codex_deliver(cmd)
                finally:
                    self.state.chmod(0o755)
                self.assertEqual(res.returncode, 2)
                self.assertEqual(len(send_calls(self.root)), sends_before)
                self.assertEqual(self.delivery_events(cid, "prefilled_only"), [])
                self.assertEqual(self.delivery_events(cid, "auto_submitted"), [])
                self.assertTrue(self.delivery_events(cid, "auto_submit_state_failed"))
                if loop_next:
                    self.assertTrue(self.delivery_events(cid, "loop_state_save_failed"))

        # Transient downgrade save failure followed by successful rollback still exits 2 and clears pending + count.
        apply_profile(self.root, self.gemini, "--mode", "gate")
        cid_trans = "codex-persist-transient-downgrade"
        r_trans = self.write_rollout(
            "persist-trans.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid_trans}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "继续"} -->',
                            }
                        ],
                    },
                },
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        cmd_trans = self.deferred_codex_deliver(cid_trans, r_trans, turn_id="t1")
        apply_profile(self.root, self.gemini, "--mode", "confirm")
        argv_trans = cmd_trans.copy()
        argv_trans[argv_trans.index("--parent-pid") + 1] = str(2 ** 30)
        parsed = runtime.build_parser().parse_args(argv_trans)
        real_save = runtime.save_state
        calls_seen = {"n": 0}

        def fail_once(cid_arg, state_arg):
            calls_seen["n"] += 1
            if calls_seen["n"] == 1:
                return False
            return real_save(cid_arg, state_arg)

        pilot_dir = self.gemini / "config/the-pilot"
        with mock.patch.dict(
            os.environ,
            engine_env(self.root, self.gemini, self.state, self.codex_env()),
            clear=True,
        ), mock.patch.multiple(
            runtime,
            GEMINI_DIR=self.gemini,
            PILOT_DIR=pilot_dir,
            PROFILE_PATH=self.gemini / PROFILE_REL,
            SCENES_DIR=self.gemini / SCENES_REL,
            STATE_DIR=self.state,
            LOG_PATH=self.state / "pilot.log",
        ), mock.patch.object(runtime, "save_state", side_effect=fail_once):
            rc = runtime.command_deliver(parsed)
        self.assertEqual(rc, 2)
        self.assertEqual(calls_seen["n"], 2)
        st_trans = read_state(self.state, cid_trans)
        self.assertEqual(st_trans["delivery_status"], "none")
        self.assertEqual(st_trans["consecutive_auto_turns"], 0)
        self.assertEqual(st_trans["last_settled_turn_id"], "")
        self.assertEqual(self.delivery_events(cid_trans, "prefilled_only"), [])

        # Rollback persistence failure (incarnation_replaced with unwritable state dir) exits 2 and emits no false rejected log.
        apply_profile(self.root, self.gemini, "--mode", "gate")
        cid_rb = "codex-persist-rollback"
        r_rb = self.write_rollout(
            "persist-rb.jsonl",
            [
                {"type": "session_meta", "payload": {"id": cid_rb}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "继续"} -->',
                            }
                        ],
                    },
                },
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        cmd_rb = self.deferred_codex_deliver(cid_rb, r_rb, extra_env={"FAKE_TERMINAL_INCARNATION": "codex-1"})
        self.state.chmod(0o555)
        try:
            res_rb = self.run_codex_deliver(cmd_rb, extra_env={"FAKE_TERMINAL_INCARNATION": "codex-2"})
        finally:
            self.state.chmod(0o755)
        self.assertEqual(res_rb.returncode, 2)
        self.assertEqual(self.delivery_events(cid_rb, "auto_submit_rejected"), [])
        self.assertTrue(self.delivery_events(cid_rb, "auto_submit_state_failed"))

        # Non-loop Stop spawn failure + rollback write failure MUST fail closed with exit code 2 (never exit 0 with stranded pending).
        for gate in ("auto", "pause"):
            with self.subTest(case=f"non-loop-spawn-rollback-fail-{gate}"):
                cid_sf = f"codex-spawn-rb-fail-{gate}"
                r_sf = self.write_rollout(
                    f"spawn-rb-fail-{gate}.jsonl",
                    [
                        {"type": "session_meta", "payload": {"id": cid_sf}},
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "turn_id": "t1",
                                "item": {"type": "UserMessage", "content": [{"type": "text", "text": "开始"}]},
                            },
                        },
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "{gate}", "1": "继续"}} -->',
                                    }
                                ],
                            },
                        },
                    ],
                )
                real_save_sf = runtime.save_state
                save_calls = {"n": 0}

                def fail_second_save(cid_arg, state_arg):
                    save_calls["n"] += 1
                    if save_calls["n"] == 2:
                        return False
                    return real_save_sf(cid_arg, state_arg)

                body = json.dumps(
                    {
                        "session_id": cid_sf,
                        "turn_id": "t1",
                        "transcript_path": str(r_sf),
                        "cwd": str(self.workspace),
                        "hook_event_name": "Stop",
                    },
                    ensure_ascii=False,
                )
                stderr_buf = io.StringIO()
                pilot_dir = self.gemini / "config/the-pilot"
                with mock.patch.dict(
                    os.environ,
                    engine_env(self.root, self.gemini, self.state, self.codex_env()),
                    clear=True,
                ), mock.patch.multiple(
                    runtime,
                    GEMINI_DIR=self.gemini,
                    PILOT_DIR=pilot_dir,
                    PROFILE_PATH=self.gemini / PROFILE_REL,
                    SCENES_DIR=self.gemini / SCENES_REL,
                    STATE_DIR=self.state,
                    LOG_PATH=self.state / "pilot.log",
                ), mock.patch.object(sys, "stdin", io.StringIO(body)), mock.patch.object(
                    sys, "stderr", stderr_buf
                ), mock.patch.object(
                    runtime, "save_state", side_effect=fail_second_save
                ), mock.patch.object(
                    runtime, "_spawn_detached", side_effect=OSError("spawn failed")
                ):
                    rc_sf = runtime.run_hook("Stop", host="codex")
                self.assertEqual(rc_sf, 2)
                self.assertEqual(json.loads(stderr_buf.getvalue())["error"], "state_save_failed")
                self.assertEqual(save_calls["n"], 2)

    def test_codex_stop_question_gates_dangling_colon_abort_and_worker_silence(self) -> None:
        # Failure means Codex Stop submits behind unsettled sync/async questions,
        # fails to block once on a dangling colon, ignores stop_hook_active or
        # turn_aborted, or interferes with a dispatched Codex worker.
        # 1. Async question holds once without clock.sleep, then allows on second stop / after clock.sleep.
        async_records = [
            {"type": "session_meta", "payload": {"id": "q-async"}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": "讨论"}]},
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "request_user_input_async",
                    "arguments": json.dumps({"questions": [{"question": "A?"}]}),
                    "call_id": "c_async",
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "c_async", "output": '{"queued": true}'},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "不应发送"} -->',
                        }
                    ],
                },
            },
        ]
        async_rollout = self.write_rollout("async-q.jsonl", async_records)
        sends_before = len(send_calls(self.root))
        first_async = json.loads(self.stop_hook("q-async", async_rollout).stdout)
        self.assertEqual(first_async["decision"], "block")
        self.assertIn("clock.sleep", first_async["reason"])
        self.assertEqual(len(send_calls(self.root)), sends_before)
        self.assertEqual(json.loads(self.stop_hook("q-async", async_rollout).stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)

        async_waited_rollout = self.write_rollout(
            "async-q-waited.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "q-async-waited"}},
                *async_records[1:-1],
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "clock.sleep",
                        "arguments": json.dumps({"duration_ms": 300000}),
                        "call_id": "c_sleep",
                    },
                },
                {
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": "c_sleep", "output": '{"elapsed_ms": 300000}'},
                },
                async_records[-1],
            ],
        )
        self.assertEqual(json.loads(self.stop_hook("q-async-waited", async_waited_rollout).stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)

        # 2. Unsettled sync request_user_input blocks; settled (even out-of-order call_id) passes.
        unsettled_rollout = self.write_rollout(
            "sync-q-open.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "q-sync-open"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "澄清"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "request_user_input",
                        "arguments": json.dumps({"questions": [{"question": "Q1?"}]}),
                        "call_id": "c_open",
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "不应发送"} -->',
                            }
                        ],
                    },
                },
            ],
        )
        self.assertEqual(json.loads(self.stop_hook("q-sync-open", unsettled_rollout).stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)

        settled_rollout = self.write_rollout(
            "sync-q-done.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "q-sync-done"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "澄清"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "arguments": "{}",
                        "call_id": "c_other",
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "request_user_input",
                        "arguments": json.dumps({"questions": [{"question": "Q1?"}]}),
                        "call_id": "c_q",
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "c_q",
                        "output": json.dumps({"answers": {"q1": {"answers": ["选项 A"]}}}),
                    },
                },
                {
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": "c_other", "output": "ok"},
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '已收到回答。\n<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "按确认方案推进"} -->',
                            }
                        ],
                    },
                },
            ],
        )
        self.assertEqual(json.loads(self.stop_hook("q-sync-done", settled_rollout).stdout), {})
        self.append_rollout(settled_rollout, {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}})
        sends_after = self.wait_for_sends(sends_before + 1)
        self.assertEqual(len(sends_after), sends_before + 1)
        self.assertIn("按确认方案推进", sends_after[-1])
        self.wait_for_delivery_settled("q-sync-done")

        # 3. Dangling colon blocks once with decision="block", then stops when stop_hook_active=True.
        colon_rollout = self.write_rollout(
            "colon.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "q-colon"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "设计"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "请确认以下两个问题："}],
                    },
                },
            ],
        )
        first_colon = json.loads(self.stop_hook("q-colon", colon_rollout, stop_hook_active=False).stdout)
        self.assertEqual(first_colon["decision"], "block")
        self.assertIn("冒号引导语", first_colon["reason"])
        self.assertIn("request_user_input", first_colon["reason"])
        self.assertIn("request_user_input_async", first_colon["reason"])
        self.assertNotIn("ask_question", first_colon["reason"])
        second_colon = json.loads(self.stop_hook("q-colon", colon_rollout, stop_hook_active=True).stdout)
        self.assertEqual(second_colon, {})

        # 3b. Real codex-cli 0.177.3 AgentMessage fallback uses capitalized {"type": "Text", "text": "..."}.
        sends_before_fallback = len(send_calls(self.root))
        capitalized_agent_msg_rollout = self.write_rollout(
            "agent-msg-cap-text.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "q-cap-text"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "Text", "text": "检查回退"}]},
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {
                            "type": "AgentMessage",
                            "content": [
                                {
                                    "type": "Text",
                                    "text": '已完成核对。\n<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "大写 Text 回退主推"} -->',
                                }
                            ],
                        },
                    },
                },
            ],
        )
        self.assertEqual(json.loads(self.stop_hook("q-cap-text", capitalized_agent_msg_rollout).stdout), {})
        self.append_rollout(
            capitalized_agent_msg_rollout,
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
        )
        sends_after_fallback = self.wait_for_sends(sends_before_fallback + 1)
        self.assertEqual(len(sends_after_fallback), sends_before_fallback + 1)
        self.assertIn("大写 Text 回退主推", sends_after_fallback[-1])
        self.wait_for_delivery_settled("q-cap-text")

        # 4. turn_aborted returns {} without sending.
        sends_before = len(send_calls(self.root))
        aborted_rollout = self.write_rollout(
            "aborted.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "q-abort"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "执行"}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "不应发送"} -->',
                            }
                        ],
                    },
                },
                {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t1"}},
            ],
        )
        self.assertEqual(json.loads(self.stop_hook("q-abort", aborted_rollout).stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)

        # 5. Dispatched Codex worker is ignored via ORCA_DISPATCH_ID or preamble.
        worker_rollout = self.write_rollout(
            "worker.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "q-worker"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {
                            "type": "UserMessage",
                            "content": [{"type": "text", "text": "Your task ID is: task_123456\nDo work."}],
                        },
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "不应发送"} -->',
                            }
                        ],
                    },
                },
            ],
        )
        self.assertEqual(
            self.additional_context(
                self.prompt_hook("q-worker", "r auth", worker_rollout, extra_env={"ORCA_DISPATCH_ID": "ctx_123456"})
            ),
            "",
        )
        self.assertEqual(json.loads(self.stop_hook("q-worker", worker_rollout).stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)

    def test_codex_stop_async_question_hold_guard_boundaries_and_settlement(self) -> None:
        # Failure means Codex Stop either lets an unwaited request_user_input_async
        # close the picker immediately, loops past once-per-turn / stop_hook_active /
        # save_state failure, mischecks sleep position relative to the last async
        # question, fails to settle after <send_user_message_question_reply>, or
        # blocks when mode == off or running as a dispatched worker.
        def async_call(call_id: str, question: str) -> list[dict]:
            return [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "request_user_input_async",
                        "arguments": json.dumps({"questions": [{"question": question}]}),
                        "call_id": call_id,
                    },
                },
                {
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": call_id, "output": '{"queued": true}'},
                },
            ]

        def sleep_call(call_id: str, tool_name: str = "clock.sleep") -> list[dict]:
            return [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": tool_name,
                        "arguments": json.dumps({"duration_ms": 300000}),
                        "call_id": call_id,
                    },
                },
                {
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": call_id, "output": '{"elapsed_ms": 300000}'},
                },
            ]

        def assistant_msg(text: str) -> dict:
            return {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                },
            }

        def user_msg(text: str, turn_id: str = "t1") -> dict:
            return {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": turn_id,
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": text}]},
                },
            }

        # 0. Unit check on `_async_question_waited_in_turn`: same-step subsequent wait
        # counts, earlier wait before a second async question does not.
        self.assertTrue(
            runtime._async_question_waited_in_turn(
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "request_user_input_async"},
                            {"name": "clock.sleep"},
                        ],
                    }
                ]
            )
        )
        self.assertFalse(
            runtime._async_question_waited_in_turn(
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "sleep"},
                            {"name": "request_user_input_async"},
                        ],
                    }
                ]
            )
        )
        self.assertFalse(
            runtime._async_question_waited_in_turn(
                [
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "request_user_input_async"}]},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "clock.sleep"}]},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "request_user_input_async"}]},
                ]
            )
        )

        # 1. Unwaited async question blocks once, records state + log, zero sends, zero OSC.
        sends_before = len(send_calls(self.root))
        unwaited_rollout = self.write_rollout(
            "hold-unwaited.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "hold-once"}},
                user_msg("请确认设计方向"),
                *async_call("c1", "选 A 还是 B?"),
                assistant_msg('<!-- pilot: {"scene": "NONE"} -->'),
            ],
        )
        # Verify shortcut expansion does not leak `clock.sleep`.
        shortcut_ctx = self.additional_context(self.prompt_hook("hold-shortcut", "r auth", unwaited_rollout))
        self.assertNotIn("clock.sleep", shortcut_ctx)

        first = json.loads(self.stop_hook("hold-once", unwaited_rollout, turn_id="t1").stdout)
        self.assertEqual(first["decision"], "block")
        self.assertIn("request_user_input_async", first["reason"])
        self.assertIn("clock.sleep", first["reason"])
        self.assertEqual(len(send_calls(self.root)), sends_before)
        state_after_first = read_state(self.state, "hold-once")
        self.assertTrue(state_after_first.get("waited_async_question_turn_id"))
        self.assertEqual(
            state_after_first["waited_async_question_turn_id"],
            state_after_first["current_user_turn_id"],
        )
        self.assertIn(
            '"event": "stop_hold_async_question", "cid": "hold-once"',
            (self.state / "pilot.log").read_text(encoding="utf-8"),
        )
        self.assertFalse(self.osc_target.exists())

        # Second Stop on the same user_turn allows `{}` (strictly at-most-once).
        self.assertEqual(json.loads(self.stop_hook("hold-once", unwaited_rollout, turn_id="t1").stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)

        # 2. stop_hook_active=True on a fresh session allows `{}` without blocking.
        self.assertEqual(
            json.loads(
                self.stop_hook("hold-active-flag", unwaited_rollout, turn_id="t1", stop_hook_active=True).stdout
            ),
            {},
        )
        self.assertNotIn("waited_async_question_turn_id", read_state(self.state, "hold-active-flag"))

        # 3. `sleep` or `clock.sleep` after async question allows `{}` directly.
        for tool_name in ("sleep", "clock.sleep"):
            cid = f"hold-waited-{tool_name}"
            waited_rollout = self.write_rollout(
                f"{cid}.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": cid}},
                    user_msg("请确认"),
                    *async_call("c1", "问题 1?"),
                    *sleep_call("c2", tool_name),
                    assistant_msg('<!-- pilot: {"scene": "NONE"} -->'),
                ],
            )
            self.assertEqual(json.loads(self.stop_hook(cid, waited_rollout, turn_id="t1").stdout), {})
            self.assertNotIn("waited_async_question_turn_id", read_state(self.state, cid))

        # 4. A SECOND request_user_input_async AFTER an earlier sleep still triggers the hold once.
        second_q_rollout = self.write_rollout(
            "hold-second-q.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "hold-second-q"}},
                user_msg("两步澄清"),
                *async_call("c1", "问题 1?"),
                *sleep_call("c2", "clock.sleep"),
                *async_call("c3", "追问 2?"),
                assistant_msg('<!-- pilot: {"scene": "NONE"} -->'),
            ],
        )
        second_q_res = json.loads(self.stop_hook("hold-second-q", second_q_rollout, turn_id="t1").stdout)
        self.assertEqual(second_q_res["decision"], "block")
        self.assertEqual(json.loads(self.stop_hook("hold-second-q", second_q_rollout, turn_id="t1").stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)

        # 5. Mid-turn <send_user_message_question_reply> settles the async question and resumes Turn Pilot.
        settled_rollout = self.write_rollout(
            "hold-settled.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "hold-settled"}},
                user_msg("先澄清再推进", turn_id="t1"),
                *async_call("c1", "选方案 A?"),
                *sleep_call("c2", "clock.sleep"),
                user_msg(
                    '<send_user_message_question_reply>{"answers":{"q1":"A"}}</send_user_message_question_reply>',
                    turn_id="t1",
                ),
                assistant_msg(
                    '已收到确认。\n<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "按方案 A 推进实施"} -->'
                ),
            ],
        )
        self.assertEqual(json.loads(self.stop_hook("hold-settled", settled_rollout, turn_id="t1").stdout), {})
        self.append_rollout(settled_rollout, {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}})
        sends_after_hold = self.wait_for_sends(sends_before + 1)
        self.assertEqual(len(sends_after_hold), sends_before + 1)
        self.assertIn("按方案 A 推进实施", sends_after_hold[-1])
        self.wait_for_delivery_settled("hold-settled")
        sends_before = len(sends_after_hold)

        # 6a. Dispatched Codex worker calling request_user_input_async allows `{}` without blocking.
        worker_async_rollout = self.write_rollout(
            "hold-worker-async.jsonl",
            [
                {"type": "session_meta", "payload": {"id": "hold-worker"}},
                user_msg("Your task ID is: task_999\nExecute task."),
                *async_call("c1", "Worker question?"),
                assistant_msg('<!-- pilot: {"scene": "NONE"} -->'),
            ],
        )
        self.assertEqual(json.loads(self.stop_hook("hold-worker", worker_async_rollout, turn_id="t1").stdout), {})
        self.assertEqual(len(send_calls(self.root)), sends_before)

        # 6b. save_state failure fails open and logs `stop_hold_async_state_failed` (never loops).
        fail_cid = "hold-state-fail"
        self.assertEqual(
            json.loads(
                self.stop_hook(fail_cid, unwaited_rollout, turn_id="t1", stop_hook_active=True).stdout
            ),
            {},
        )
        self.assertTrue(state_path(self.state, fail_cid).is_file())
        self.state.chmod(0o555)
        try:
            fail_res = json.loads(self.stop_hook(fail_cid, unwaited_rollout, turn_id="t1").stdout)
        finally:
            self.state.chmod(0o755)
        self.assertEqual(fail_res, {})
        self.assertNotIn("waited_async_question_turn_id", read_state(self.state, fail_cid))
        self.assertIn(
            f'"event": "stop_hold_async_state_failed", "cid": "{fail_cid}"',
            (self.state / "pilot.log").read_text(encoding="utf-8"),
        )

        # 6c. mode == "off" allows `{}` without blocking.
        self.additional_context(self.prompt_hook("hold-mode-off", ",mode off", unwaited_rollout, turn_id="t0"))
        self.assertEqual(json.loads(self.stop_hook("hold-mode-off", unwaited_rollout, turn_id="t1").stdout), {})
        self.assertNotIn("waited_async_question_turn_id", read_state(self.state, "hold-mode-off"))
        self.assertEqual(len(send_calls(self.root)), sends_before)

    def test_codex_missed_prompt_catchup_and_loop_compaction_reinjection(self) -> None:
        # Failure means Codex Stop catch-up after multi-step Turn 1 miscounts
        # user turns (falsely disarming ,loop) or ignores compacted/ContextCompaction.
        cid = "codex-loop-1"
        rollout = self.write_rollout(
            "loop.jsonl",
            [{"type": "session_meta", "payload": {"id": cid}}],
        )
        # Turn 1: arm `,loop 3 目标` via UserPromptSubmit (ordinal 0).
        start_ctx = self.additional_context(self.prompt_hook(cid, ",loop 3 目标", rollout, turn_id="t1"))
        self.assertIn("第 1/3 波", start_ctx)

        # Turn 1 completes with multiple tool calls + assistant message proposing loop:next.
        next_prompt = "开启第 2 波全量复审"
        records = [
            {"type": "session_meta", "payload": {"id": cid}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": ",loop 3 目标"}]},
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call", "name": "exec_command", "arguments": "{}", "call_id": "c1"},
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "c1", "output": "ok"},
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call", "name": "exec_command", "arguments": "{}", "call_id": "c2"},
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "c2", "output": "ok"},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": f'<!-- pilot: {{"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "{next_prompt}"}} -->',
                        }
                    ],
                },
            },
        ]
        self.write_rollout("loop.jsonl", records)
        self.assertEqual(json.loads(self.stop_hook(cid, rollout, turn_id="t1").stdout), {})
        self.append_rollout(rollout, {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}})
        self.wait_for_delivery_settled(cid)

        # Turn 2: simulate MISSED UserPromptSubmit; Turn 2 Stop sees ordinal 1 (`next_prompt`).
        records.extend(
            [
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t2",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": next_prompt}]},
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": '<!-- pilot: {"scene": "NONE"} -->'}],
                    },
                },
            ]
        )
        self.write_rollout("loop.jsonl", records)
        self.assertEqual(json.loads(self.stop_hook(cid, rollout, turn_id="t2").stdout), {})
        state_after_catchup = read_state(self.state, cid)
        self.assertEqual(state_after_catchup["loop"]["wave"], 2)

        # Turn 3 after Codex compaction (`compacted` / `ContextCompaction`) re-injects <pilot_loop_context>.
        records.append({"type": "compacted", "payload": {}})
        records.append(
            {
                "type": "event_msg",
                "payload": {"type": "item_completed", "turn_id": "t2", "item": {"type": "ContextCompaction"}},
            }
        )
        self.write_rollout("loop.jsonl", records)
        compacted_ctx = self.additional_context(self.prompt_hook(cid, "继续第 2 波", rollout, turn_id="t3"))
        self.assertIn("<pilot_loop_context>", compacted_ctx)
        self.assertIn("第 2/3 波", compacted_ctx)

    def test_pilot_sync_worker_switch_and_reexec_preserve_codex_host(self) -> None:
        # Failure means `pilot sync` / `,worker` drifts `~/.codex/AGENTS.md`, or
        # hot-sync re-exec drops `--host codex` on a Codex hook.
        home = self.root / "home"
        default_gemini = home / ".gemini"
        codex_dir = home / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        agents_path = codex_dir / "AGENTS.md"
        agents_path.write_text("# Codex User Header\n", encoding="utf-8")
        self.assertEqual(run_setup_default(self.root, "apply", "--preset", "recommended").returncode, 0)

        # Edit an installed scene and run `pilot sync`: both GEMINI.md and AGENTS.md update.
        scene_file = default_gemini / SCENES_REL / "01-plan-and-orchestrate.md"
        scene_file.write_text(
            scene_file.read_text(encoding="utf-8") + "\n- Custom Codex sync marker.\n",
            encoding="utf-8",
        )
        sync_res = run_default_engine(self.root, default_gemini, self.state, "sync")
        self.assertEqual(sync_res.returncode, 0, sync_res.stderr)
        self.assertIn("Custom Codex sync marker.", (default_gemini / GEMINI_REL).read_text(encoding="utf-8"))
        synced_agents = agents_path.read_text(encoding="utf-8")
        self.assertIn("Custom Codex sync marker.", synced_agents)
        self.assertIn("`request_user_input` / `request_user_input_async`", synced_agents)
        self.assertNotIn("ask_question", synced_agents)

        # Re-apply to restore canonical scene, then run `,worker codex` and verify zero drift.
        self.assertEqual(run_setup_default(self.root, "apply", "--upgrade").returncode, 0)
        worker_res = run_default_engine(self.root, default_gemini, self.state, "worker", "codex", "--json")
        self.assertEqual(worker_res.returncode, 0, worker_res.stderr)
        self.assertIn("Orca Orchestration：Codex > Claude Code", agents_path.read_text(encoding="utf-8"))
        status_report = json.loads(run_setup_default(self.root, "status").stdout)
        self.assertEqual(status_report["drift"], [], status_report["drift"])

        # Verify `_sync_and_maybe_reexec` passes `--host codex` when re-executing updated runtime.py.
        engine = self.gemini / ENGINE_REL
        child = self.root / "codex-reexec-child.py"
        argv_log = self.root / "reexec-argv.json"
        child.write_text(
            engine.read_text(encoding="utf-8").replace(
                "    raise SystemExit(main())",
                f"    Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
                "    raise SystemExit(main())",
            ),
            encoding="utf-8",
        )
        shim = self.root / "pilot-reexec-shim.py"
        shim.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, shutil\n"
            f"shutil.copyfile({str(child)!r}, pathlib.Path(os.environ['THE_PILOT_GEMINI_DIR']) / 'config/the-pilot/runtime.py')\n"
            "print('{\"local_source_status\":\"updated\"}')\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)
        rollout = self.write_rollout(
            "reexec.jsonl",
            [{"type": "session_meta", "payload": {"id": "codex-reexec"}}],
        )
        reexec_res = self.prompt_hook(
            "codex-reexec",
            "r auth",
            rollout,
            turn_id="t1",
            extra_env={"THE_PILOT_BIN": str(shim)},
        )
        self.assertIn("【Pilot 启动口令 `r` 展开】", self.additional_context(reexec_res))
        reexec_argv = json.loads(argv_log.read_text(encoding="utf-8"))
        self.assertEqual(reexec_argv, ["hook", "--event", "UserPromptSubmit", "--host", "codex"])

    def test_distill_codex_item_completed_text_blocks_dedup_and_noise_filtering(self) -> None:
        # Failure means distill misses modern codex-cli item_completed UserMessage /
        # AgentMessage records (including capitalized "Text" blocks), double-counts
        # mirrored response_item user messages, or lets Codex bootstrap/reply noise
        # pollute manual prompt patterns.
        home = self.root / "codex-distill-home"
        codex_uuid = "019a2f7b-4c5d-7e8f-9a0b-1c2d3e4f5a6b"
        rollout_path = (
            home
            / ".codex/sessions/2026/12/12"
            / f"rollout-2026-12-12T10-00-00-{codex_uuid}.jsonl"
        )
        rollout_path.parent.mkdir(parents=True, exist_ok=True)
        now = 1_797_069_600.0
        ts = "2026-12-12T10:00:00Z"
        records = [
            {
                "type": "response_item",
                "timestamp": ts,
                "payload": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /repo/demo"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": ts,
                "payload": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "<environment_context>\n<cwd>/repo/demo</cwd>\n</environment_context>"}],
                },
            },
            # Turn 1 mirrored across response_item, user_message, and item_completed(UserMessage): count once.
            {
                "type": "response_item",
                "timestamp": ts,
                "payload": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "排查登录超时问题"}],
                },
            },
            {
                "type": "event_msg",
                "timestamp": ts,
                "payload": {"type": "user_message", "message": "排查登录超时问题"},
            },
            {
                "type": "event_msg",
                "timestamp": ts,
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "UserMessage",
                        "content": [{"type": "Text", "text": "排查登录超时问题"}],
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": ts,
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "AgentMessage",
                        "content": [
                            {
                                "type": "Text",
                                "text": (
                                    "已定位根因。\n"
                                    '<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "1": "按根因产出方案"} -->'
                                ),
                            }
                        ],
                    },
                },
            },
            {
                "type": "response_item",
                "timestamp": ts,
                "payload": {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "<send_user_message_question_reply>{\"answers\":{}}</send_user_message_question_reply>",
                        }
                    ],
                },
            },
            {
                "type": "event_msg",
                "timestamp": ts,
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "AgentMessage",
                        "content": [
                            {
                                "type": "Text",
                                "text": (
                                    "已完成修复。\n"
                                    '<!-- pilot: {"scene": "architecture-re-review", "gate": "auto", "1": "复审登录超时修复"} -->'
                                ),
                            }
                        ],
                    },
                },
            },
            # Turn 2: item_completed(UserMessage) with capitalized Text + mirrored response_item.
            {
                "type": "event_msg",
                "timestamp": ts,
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "UserMessage",
                        "content": [{"type": "Text", "text": "复审登录超时修复"}],
                    },
                },
            },
            {
                "type": "response_item",
                "timestamp": ts,
                "payload": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "复审登录超时修复"}],
                },
            },
            # AgentMessage using plain `text` fallback + Turn 3 follow-up.
            {
                "type": "event_msg",
                "timestamp": ts,
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "AgentMessage",
                        "text": (
                            "复审通过。\n"
                            '<!-- pilot: {"scene": "deliver-and-verify", "gate": "auto", "1": "合入 main 并验证"} -->'
                        ),
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": ts,
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "UserMessage",
                        "content": [{"type": "Text", "text": "合入 main 并验证"}],
                    },
                },
            },
        ]
        rollout_path.write_text(
            "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
            encoding="utf-8",
        )
        os.utime(rollout_path, (now, now))

        report = distill_chat_history(home, self.gemini, days=7, max_sessions_per_agent=10, now_ts=now)
        codex_stats = report["sources"]["codex"]
        self.assertEqual(codex_stats["filtered_machine_messages"], 3)
        self.assertEqual(codex_stats["human_messages"], 3)
        self.assertEqual(report["totals"]["manual_messages"], 1)
        self.assertEqual(report["totals"]["pilot_expanded_messages"], 2)
        self.assertEqual(report["pilot_activity"].get("scene:architecture-re-review"), 1)
        self.assertEqual(report["pilot_activity"].get("scene:deliver-and-verify"), 1)
        self.assertEqual(
            [item["preview"] for item in report["sampled_prompts"]],
            ["排查登录超时问题"],
        )

    def test_standalone_runtime_status_reports_codex_hooks_and_shares_single_owner(self) -> None:
        # Failure means runtime.py and compiler.py diverge on Codex hook ownership,
        # standalone `runtime.py status` misses or misreports `~/.codex/hooks.json`
        # on the default install, or leaks `codex_hooks` into isolated sandboxes.
        self.assertIs(profile_compiler.CODEX_HOOK_EVENTS, runtime.CODEX_HOOK_EVENTS)
        self.assertIs(
            profile_compiler.is_codex_pilot_hook_command,
            runtime.is_codex_pilot_hook_command,
        )
        self.assertIs(
            profile_compiler.is_codex_pilot_hook_entry,
            runtime.is_codex_pilot_hook_entry,
        )
        self.assertIs(
            profile_compiler.has_codex_pilot_hooks,
            runtime.has_codex_pilot_hooks,
        )
        self.assertIs(
            profile_compiler.merge_codex_hooks_json,
            runtime.merge_codex_hooks_json,
        )

        home = self.root / "home"
        default_gemini = home / ".gemini"
        self.assertEqual(run_setup_default(self.root, "apply", "--preset", "recommended").returncode, 0)

        # Default install without `~/.codex`: `codex_hooks` is omitted.
        no_codex_res = run_default_engine(self.root, default_gemini, self.state, "status", "--json")
        self.assertEqual(no_codex_res.returncode, 0, no_codex_res.stderr)
        self.assertNotIn("codex_hooks", json.loads(no_codex_res.stdout))

        # Create `~/.codex` without hooks.json: default install reports installed=False.
        codex_dir = home / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        expected_path = str((codex_dir / "hooks.json").resolve())
        missing_hooks_json = run_default_engine(self.root, default_gemini, self.state, "status", "--json")
        self.assertEqual(missing_hooks_json.returncode, 0, missing_hooks_json.stderr)
        missing_report = json.loads(missing_hooks_json.stdout)
        self.assertTrue(missing_report["ok"])
        self.assertEqual(
            missing_report["codex_hooks"],
            {"path": expected_path, "installed": False},
        )
        missing_hooks_human = run_default_engine(self.root, default_gemini, self.state, "status")
        self.assertEqual(missing_hooks_human.returncode, 0, missing_hooks_human.stderr)
        self.assertIn("codex_hooks: no", missing_hooks_human.stdout)

        # Apply upgrades `~/.codex/hooks.json`: standalone status reports installed=True.
        self.assertEqual(run_setup_default(self.root, "apply", "--upgrade").returncode, 0)
        installed_json = run_default_engine(self.root, default_gemini, self.state, "status", "--json")
        self.assertEqual(installed_json.returncode, 0, installed_json.stderr)
        installed_report = json.loads(installed_json.stdout)
        self.assertTrue(installed_report["ok"])
        self.assertEqual(
            installed_report["codex_hooks"],
            {"path": expected_path, "installed": True},
        )
        installed_human = run_default_engine(self.root, default_gemini, self.state, "status")
        self.assertEqual(installed_human.returncode, 0, installed_human.stderr)
        self.assertIn("codex_hooks: yes", installed_human.stdout)

        # Isolated `--gemini-dir` sandbox must omit `codex_hooks` even when `$HOME/.codex` exists.
        sandbox_res = run_engine(
            self.root,
            self.gemini,
            self.state,
            "status",
            "--json",
            extra_env={"HOME": str(home)},
        )
        self.assertEqual(sandbox_res.returncode, 0, sandbox_res.stderr)
        self.assertNotIn("codex_hooks", json.loads(sandbox_res.stdout))

        # Duplicate Pilot groups before a custom hook must fail closed identically
        # in both installer `pilot status` and standalone `runtime.py status`.
        shifting_hooks = read_json(codex_dir / "hooks.json")
        shifting_hooks["hooks"]["Stop"].append(copy.deepcopy(shifting_hooks["hooks"]["Stop"][-1]))
        shifting_hooks["hooks"]["Stop"].append(
            {"hooks": [{"type": "command", "command": "/usr/local/bin/custom-hook"}]}
        )
        write_json(codex_dir / "hooks.json", shifting_hooks)
        installer_shift = json.loads(run_setup_default(self.root, "status").stdout)
        standalone_shift_res = run_default_engine(
            self.root, default_gemini, self.state, "status", "--json"
        )
        self.assertEqual(standalone_shift_res.returncode, 2)
        standalone_shift = json.loads(standalone_shift_res.stdout)
        self.assertFalse(installer_shift["codex_hooks"]["installed"])
        self.assertFalse(standalone_shift["ok"])
        self.assertEqual(
            standalone_shift["codex_hooks"],
            {"path": expected_path, "installed": False},
        )
        self.assertTrue(
            any(runtime.CODEX_HOOK_TRUST_SHIFT_ERROR in msg for msg in installer_shift["drift"])
        )
        self.assertTrue(
            any(runtime.CODEX_HOOK_TRUST_SHIFT_ERROR in msg for msg in standalone_shift["errors"])
        )

        # Corrupt `~/.codex/hooks.json` records an error and returns exit code 2.
        (codex_dir / "hooks.json").write_text("{corrupt", encoding="utf-8")
        corrupt_res = run_default_engine(self.root, default_gemini, self.state, "status", "--json")
        self.assertEqual(corrupt_res.returncode, 2)
        corrupt_report = json.loads(corrupt_res.stdout)
        self.assertFalse(corrupt_report["ok"])
        self.assertEqual(
            corrupt_report["codex_hooks"],
            {"path": expected_path, "installed": False},
        )
        self.assertTrue(any("hooks.json" in err for err in corrupt_report["errors"]))

    def test_codex_prompt_entry_adapts_question_tool_in_workspace_and_custom_shortcuts(self) -> None:
        # Failure means workspace `.pilot/project.json` or custom shortcuts leak
        # AGY's `ask_question` tool name into Codex UserPromptSubmit expansions or
        # alter AGY PreInvocation templates.
        profile_path = self.root / "custom-profile.json"
        profile = resolve_user_profile(load_default_profile(), preset="recommended")
        profile["shortcuts"]["custom_entry"]["askentry"] = {
            "command_id": "CMD_CUSTOM_ENTRY_ASKENTRY",
            "description": "Custom entry referencing question tool",
            "requires_arg": True,
            "usage": "askentry <topic>",
            "template": "先围绕 {arg} 澄清方案，遇分歧直接调用 `ask_question` 确认。",
        }
        profile["shortcuts"]["custom_comma"][",askcomma"] = {
            "command_id": "CMD_CUSTOM_COMMA_ASKCOMMA",
            "aliases": [",askcomma"],
            "scene": "plan-and-orchestrate",
            "title": "Custom comma referencing question tool",
            "template": "检查 {arg} 边界，需要拍板时调用 `ask_question`。",
        }
        write_json(profile_path, profile)
        apply_profile(self.root, self.gemini, "--profile", str(profile_path))

        ws_overlay = self.root / "ws-ask-overlay"
        write_json(
            ws_overlay / ".pilot/project.json",
            {
                "schema": "the-pilot-project/v1",
                "projectId": "demo-overlay",
                "entry_order": ["triage"],
                "entry_specs": {
                    "triage": {
                        "command_id": "CMD_WS_TRIAGE",
                        "description": "Workspace entry with ask_question",
                        "requires_arg": True,
                        "usage": "triage <id>",
                        "template": "排查 {arg}，必要时调用 `ask_question` 确认方向。",
                    }
                },
            },
        )
        rollout = self.write_rollout(
            "ask-adapt.jsonl",
            [{"type": "session_meta", "payload": {"id": "codex-ask-adapt"}}],
        )

        expected_codex_tool = "`request_user_input` / `request_user_input_async`"
        for idx, (prompt, marker) in enumerate(
            (
                ("triage 101", "【Pilot 启动口令 `triage` 展开】"),
                (",triage 101", "【Pilot 快捷命令 `,triage` 展开】"),
                ("askentry cache", "【Pilot 启动口令 `askentry` 展开】"),
                (",askcomma cache", "【Pilot 快捷命令 `,askcomma` 展开】"),
            ),
            start=1,
        ):
            ctx = self.additional_context(
                self.prompt_hook(
                    "codex-ask-adapt",
                    prompt,
                    rollout,
                    turn_id=f"t{idx}",
                    cwd=ws_overlay,
                )
            )
            self.assertIn(marker, ctx)
            self.assertIn(expected_codex_tool, ctx)
            self.assertNotIn("ask_question", ctx)

        # User-supplied arguments containing literal `` `ask_question` `` must NEVER
        # be rewritten in bare entry, comma, or append-arg expansion paths.
        for idx, (prompt, marker, expect_adapted_template) in enumerate(
            (
                ("r `ask_question`", "【Pilot 启动口令 `r` 展开】", False),
                (",r `ask_question`", "【Pilot 快捷命令 `,r` 展开】", False),
                ("d `ask_question`", "【Pilot 启动口令 `d` 展开】", False),
                ("triage `ask_question` gate", "【Pilot 启动口令 `triage` 展开】", True),
                (",triage `ask_question` gate", "【Pilot 快捷命令 `,triage` 展开】", True),
            ),
            start=10,
        ):
            ctx = self.additional_context(
                self.prompt_hook(
                    "codex-ask-adapt",
                    prompt,
                    rollout,
                    turn_id=f"t{idx}",
                    cwd=ws_overlay,
                )
            )
            self.assertIn(marker, ctx)
            self.assertIn("`ask_question`", ctx)
            if expect_adapted_template:
                self.assertIn(expected_codex_tool, ctx)
                self.assertIn("排查 `ask_question` gate", ctx)
            else:
                self.assertNotIn("request_user_input", ctx)

        # AGY PreInvocation keeps `ask_question` unchanged (no-op for host == "agy").
        agy_transcript = write_transcript(
            self.root,
            "agy-ask-adapt.jsonl",
            [{"type": "USER_INPUT", "content": "triage 101"}],
        )
        for prompt in ("triage 101", ",triage 101", "askentry cache", ",askcomma cache"):
            agy_res = run_engine(
                self.root,
                self.gemini,
                self.state,
                "hook",
                "--event",
                "PreInvocation",
                stdin=payload(
                    "agy-ask-adapt",
                    lastUserInput=prompt,
                    transcriptPath=str(agy_transcript),
                    workspacePaths=[str(ws_overlay)],
                ),
            )
            self.assertEqual(agy_res.returncode, 0, agy_res.stderr)
            agy_data = json.loads(agy_res.stdout)
            injected = "\n".join(
                str(step.get("ephemeralMessage") or "") for step in agy_data.get("injectSteps", [])
            )
            self.assertIn("`ask_question`", injected)
            self.assertNotIn("request_user_input", injected)


class OrcaChatModeTest(unittest.TestCase):
    """End-to-end runtime contracts for Orca Agent Chat sessions across AGY and Codex."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.gemini, self.state, self.workspace = self.root / "gemini", self.root / "state", self.root / "ws"
        self.osc_target = self.root / "chat-osc.log"
        write_json(self.workspace / ".pilot/project.json", PROJECT)
        self.orca_path = fake_orca(self.root)
        apply_profile(self.root, self.gemini, "--preset", "recommended")

    def chat_env(
        self, session_id: str = "chat-sess-1", *, agent: str = "antigravity", extra: dict[str, str | None] | None = None,
    ) -> dict[str, str | None]:
        env: dict[str, str | None] = {
            "ORCA_STRUCTURED_SESSION": "1",
            "ORCA_AGENT_SESSION_ID": session_id,
            "ORCA_CLI_COMMAND": str(self.orca_path),
            "FAKE_CHAT_AGENT": agent,
            "FAKE_AGENT_IDENTITY": agent,
            "FAKE_WORKTREE_PATH": str(self.workspace),
            "THE_PILOT_OSC_TARGET": str(self.osc_target),
            "THE_PILOT_POST_STOP_SETTLE_MS": "400",
        }
        if extra:
            env.update(extra)
        return env

    def log_events(self, cid: str | None = None, name: str | None = None) -> list[dict]:
        log_file = self.state / "pilot.log"
        if not log_file.is_file():
            return []
        events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [item for item in events if (cid is None or item.get("cid") == cid) and (name is None or item.get("event") == name)]

    def agy_stop_payload(self, cid: str, transcript: Path) -> dict:
        return {"conversationId": cid, "transcriptPath": str(transcript), "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "workspacePaths": [str(self.workspace)]}

    def run_hook_json(self, host: str, event: str, body: dict, env: dict[str, str | None]) -> subprocess.CompletedProcess:
        args = ["hook", "--event", event] if host == "agy" else ["hook", "--host", host, "--event", event]
        res = run_engine(self.root, self.gemini, self.state, *args, stdin=json.dumps(body, ensure_ascii=False), extra_env=env)
        self.assertEqual(res.returncode, 0, f"{host}:{event}: {res.stderr}")
        return res

    def _run_capturing_detached(self, subcommand: str, env_extra: dict[str, str | None], fn) -> tuple[object, list[str]]:
        command: list[str] = []
        real_popen = subprocess.Popen

        def defer_child(argv, **options):
            if argv[2:3] == [subcommand]:
                command.extend(argv[2:])
                return None
            return real_popen(argv, **options)

        with mock.patch.dict(os.environ, engine_env(self.root, self.gemini, self.state, env_extra), clear=True), mock.patch.multiple(
            runtime,
            GEMINI_DIR=self.gemini,
            PILOT_DIR=self.gemini / "config/the-pilot",
            PROFILE_PATH=self.gemini / PROFILE_REL,
            SCENES_DIR=self.gemini / SCENES_REL,
            STATE_DIR=self.state,
            LOG_PATH=self.state / "pilot.log",
        ), mock.patch.object(subprocess, "Popen", side_effect=defer_child):
            return fn(), command

    def _capture_stop(self, subcommand: str, hook_payload: dict, *, host: str, env_extra: dict[str, str | None]) -> tuple[dict, str, list[str]]:
        (result, frame), cmd = self._run_capturing_detached(subcommand, env_extra, lambda: runtime._evaluate_stop(hook_payload, host=host))
        return result, frame, cmd

    def _run_captured(self, cmd: list[str], env: dict[str, str | None]) -> subprocess.CompletedProcess:
        argv = cmd.copy()
        argv[argv.index("--parent-pid") + 1] = str(2 ** 30)
        res = run_engine(self.root, self.gemini, self.state, *argv, extra_env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def test_agy_chat_auto_submit_confirm_delivery_and_timeout_without_osc_or_terminal_list(self) -> None:
        """Failure means AGY Chat gate=auto fails to submit via orca agent send, fails transcript confirmation, or leaks terminal list / OSC 7501."""
        for delivery_mode in ("admitted_queued", "admitted_submitted"):
            cid, prompt = f"agy-chat-{delivery_mode}", f"推进 {delivery_mode} 阶段"
            transcript = write_transcript(self.root, f"t-{cid}.jsonl", [{"type": "USER_INPUT", "content": "开始"}, {"type": "PLANNER_RESPONSE", "content": suggestion(prompt)}])
            env = self.chat_env(f"sess-{delivery_mode}", extra={"FAKE_CHAT_DELIVERY": delivery_mode, "FAKE_CHAT_REQUEST_ID": f"req-{delivery_mode}"})
            result, frame, confirm_cmd = self._capture_stop("confirm-delivery", self.agy_stop_payload(cid, transcript), host="agy", env_extra=env)
            self.assertEqual((result, frame, confirm_cmd[:1]), ({"decision": "allow"}, "", ["confirm-delivery"]))
            self.assertEqual(confirm_cmd[confirm_cmd.index("--target-kind") + 1], "chat")
            self.assertEqual(confirm_cmd[confirm_cmd.index("--terminal") + 1], f"orca_session_id:sess-{delivery_mode}")
            self.assertEqual(confirm_cmd[confirm_cmd.index("--incarnation") + 1], "")

            write_transcript(self.root, f"t-{cid}.jsonl", [{"type": "USER_INPUT", "content": prompt}], append=True)
            self._run_captured(confirm_cmd, env)
            events = self.log_events(cid, "auto_submitted")
            self.assertEqual((len(events), events[0]["verified"], events[0]["request_id"]), (1, True, f"req-{delivery_mode}"))

        cid_to = "agy-chat-timeout"
        t_to = write_transcript(self.root, f"t-{cid_to}.jsonl", [{"type": "USER_INPUT", "content": "开始"}, {"type": "PLANNER_RESPONSE", "content": suggestion("等待确认超时")}])
        env_to = self.chat_env("sess-timeout", extra={"THE_PILOT_CONFIRM_TIMEOUT_MS": "50", "FAKE_CHAT_REQUEST_ID": "req-timeout"})
        _, frame_to, confirm_to = self._capture_stop("confirm-delivery", self.agy_stop_payload(cid_to, t_to), host="agy", env_extra=env_to)
        self.assertEqual(frame_to, "")
        self._run_captured(confirm_to, env_to)
        self.assertEqual(read_state(self.state, cid_to)["delivery_status"], "unknown")
        self.assertEqual(self.log_events(cid_to, "auto_submit_unconfirmed")[0]["reason"], "turn_start_timeout")
        self.assertEqual((terminal_list_calls(self.root), send_calls(self.root), len(agent_send_calls(self.root))), ([], [], 3))
        self.assertFalse(self.osc_target.exists())

    def test_agy_chat_prefill_unsupported_degrades_cleanly_for_confirm_pause_turn_cap_and_loop(self) -> None:
        """Failure means AGY Chat non-auto-submit turns invoke agent show/send, lose candidates for ,1/,2, or break ,loop wave advancement."""
        env = self.chat_env("sess-prefill")

        # 1. gate=pause fast-path: zero agent show/send, candidates preserved, ,2 works.
        cid_pause = "agy-chat-pause"
        t_pause = write_transcript(self.root, f"t-{cid_pause}.jsonl", [{"type": "USER_INPUT", "content": "方案评审"}, {"type": "PLANNER_RESPONSE", "content": suggestion("执行主推方案", alt="执行备选方案", gate="pause")}])
        self.run_hook_json("agy", "Stop", self.agy_stop_payload(cid_pause, t_pause), env)
        self.assertEqual((agent_show_calls(self.root), agent_send_calls(self.root)), ([], []))
        state = read_state(self.state, cid_pause)
        self.assertEqual((state["delivery_status"], state["gate_action"], state["auto_submitted_text"], len(state["candidates"])), ("none", "pause", "", 2))
        self.assertEqual(len(self.log_events(cid_pause, "chat_prefill_unsupported")), 1)
        write_transcript(self.root, f"t-{cid_pause}.jsonl", [{"type": "USER_INPUT", "content": ",2"}], append=True)
        pre_res = self.run_hook_json("agy", "PreInvocation", {"conversationId": cid_pause, "lastUserInput": ",2", "transcriptPath": str(t_pause), "workspacePaths": [str(self.workspace)]}, env)
        self.assertIn("执行备选方案", json.loads(pre_res.stdout)["injectSteps"][0]["ephemeralMessage"])

        # 2. consecutive turn cap reached -> fast-path chat_prefill_unsupported without agent show/send.
        cid_cap = "agy-chat-cap"
        cap_steps = [{"type": "USER_INPUT", "content": "继续"}, {"type": "PLANNER_RESPONSE", "content": suggestion("第9轮推进", gate="auto")}]
        write_json(state_path(self.state, cid_cap), {"consecutive_auto_turns": 8, "current_user_turn_id": runtime.turn_user_identity(cap_steps)})
        t_cap = write_transcript(self.root, f"t-{cid_cap}.jsonl", cap_steps)
        self.run_hook_json("agy", "Stop", self.agy_stop_payload(cid_cap, t_cap), env)
        self.assertEqual((agent_show_calls(self.root), agent_send_calls(self.root), len(self.log_events(cid_cap, "chat_prefill_unsupported"))), ([], [], 1))

        # 3. _evaluate_stop lock-race downgrade: gate -> confirm during agent show degrades cleanly with zero agent send.
        cid_race = "agy-chat-lock-race"
        t_race = write_transcript(self.root, f"t-{cid_race}.jsonl", [{"type": "USER_INPUT", "content": "开始"}, {"type": "PLANNER_RESPONSE", "content": suggestion("会被降级的指令", gate="auto")}])
        switch_confirm = json.dumps([sys.executable, str(self.gemini / ENGINE_REL), "mode", "confirm"])
        self.run_hook_json("agy", "Stop", self.agy_stop_payload(cid_race, t_race), self.chat_env("sess-prefill", extra={"FAKE_SHOW_MUTATION": switch_confirm}))
        self.assertEqual((len(agent_show_calls(self.root)), agent_send_calls(self.root)), (1, []))
        self.assertEqual((read_state(self.state, cid_race)["delivery_status"], read_state(self.state, cid_race).get("consecutive_auto_turns", 0), len(self.log_events(cid_race, "chat_prefill_unsupported"))), ("none", 0, 1))

        # 4. confirm mode + ,loop loop_next preservation -> manual ,1 advances wave 1 -> wave 2.
        cid_loop = "agy-chat-loop-confirm"
        t_loop = write_transcript(self.root, f"t-{cid_loop}.jsonl", [{"type": "USER_INPUT", "content": ",loop 3 检查收敛"}])
        self.run_hook_json("agy", "PreInvocation", {"conversationId": cid_loop, "lastUserInput": ",loop 3 检查收敛", "transcriptPath": str(t_loop), "workspacePaths": [str(self.workspace)]}, env)
        loop_reply = '第一波完成。\n<!-- pilot: {"scene": "plan-and-orchestrate", "gate": "auto", "loop": "next", "1": "开启第二波全量复审"} -->'
        write_transcript(self.root, f"t-{cid_loop}.jsonl", [{"type": "PLANNER_RESPONSE", "content": loop_reply}], append=True)
        self.run_hook_json("agy", "Stop", self.agy_stop_payload(cid_loop, t_loop), env)
        self.assertIs(read_state(self.state, cid_loop)["candidates"][0]["loop_next"], True)
        write_transcript(self.root, f"t-{cid_loop}.jsonl", [{"type": "USER_INPUT", "content": ",1"}], append=True)
        self.run_hook_json("agy", "PreInvocation", {"conversationId": cid_loop, "lastUserInput": ",1", "transcriptPath": str(t_loop), "workspacePaths": [str(self.workspace)]}, env)
        self.assertEqual((read_state(self.state, cid_loop)["loop"]["wave"], agent_send_calls(self.root), terminal_list_calls(self.root)), (2, [], []))
        self.assertFalse(self.osc_target.exists())

    def test_codex_chat_auto_submit_deliver_and_fast_turn2_stay_on_chat_surface(self) -> None:
        """Failure means Codex Chat deliver fails to send via agent send, replays mutation, leaves detached children, or misclassifies fast Turn 2 as terminal."""
        cid, prompt1, prompt2 = "codex-chat-1", "执行 Codex Chat 第一步", "执行 Codex Chat 第二步"
        env = self.chat_env("codex-sess-1", agent="codex", extra={"THE_PILOT_CONFIRM_TIMEOUT_MS": "30"})
        rollout = write_transcript(self.root, "codex-chat-1.jsonl", [{"type": "session_meta", "payload": {"id": cid}}, {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}])
        self.run_hook_json("codex", "UserPromptSubmit", {"session_id": cid, "turn_id": "t1", "transcript_path": str(rollout), "cwd": str(self.workspace), "prompt": "开始"}, env)
        write_transcript(
            self.root, "codex-chat-1.jsonl",
            [{"type": "event_msg", "payload": {"type": "user_message", "turn_id": "t1", "message": "开始"}}, {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": suggestion(prompt1)}]}}],
            append=True,
        )
        _, frame, deliver_cmd = self._capture_stop("deliver", {"session_id": cid, "turn_id": "t1", "transcript_path": str(rollout), "cwd": str(self.workspace)}, host="codex", env_extra=env)
        self.assertEqual((frame, deliver_cmd[deliver_cmd.index("--target-kind") + 1], deliver_cmd[deliver_cmd.index("--terminal") + 1], deliver_cmd[deliver_cmd.index("--incarnation") + 1]), ("", "chat", "orca_session_id:codex-sess-1", ""))
        self.assertIn("--enter", deliver_cmd)

        # Complete Turn 1, then run Turn 1 deliver in-process so Turn 2's detached deliver is captured synchronously without inheriting FAKE_SEND_MUTATION.
        write_transcript(self.root, "codex-chat-1.jsonl", [{"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}}], append=True)
        t2_records = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}},
            {"type": "event_msg", "payload": {"type": "user_message", "turn_id": "t2", "message": prompt1}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": suggestion(prompt2)}]}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2"}},
        ]
        sentinel = self.root / "turn2-mutated"
        mutation_script = self.root / "turn2_mutation.py"
        mutation_script.write_text(
            f"import json, subprocess, sys\nfrom pathlib import Path\n"
            f"sentinel = Path({str(sentinel)!r})\nassert not sentinel.exists(), 'FAKE_SEND_MUTATION replayed'\nsentinel.write_text('1', encoding='utf-8')\n"
            f"rollout, engine = Path({str(rollout)!r}), {str(self.gemini / ENGINE_REL)!r}\n"
            f"body = {json.dumps({'session_id': cid, 'turn_id': 't2', 'transcript_path': str(rollout), 'cwd': str(self.workspace), 'prompt': prompt1}, ensure_ascii=False)!r}\n"
            f"subprocess.run([sys.executable, engine, 'hook', '--host', 'codex', '--event', 'UserPromptSubmit'], input=body, text=True, check=True, stdout=subprocess.DEVNULL)\n"
            f"with rollout.open('a', encoding='utf-8') as f:\n"
            f"    f.writelines(json.dumps(r, ensure_ascii=False) + '\\n' for r in {json.dumps(t2_records, ensure_ascii=False)})\n",
            encoding="utf-8",
        )
        deliver_cmd[deliver_cmd.index("--parent-pid") + 1] = str(2 ** 30)
        rc, followup_cmd = self._run_capturing_detached(
            "deliver",
            self.chat_env("codex-sess-1", agent="codex", extra={"FAKE_SEND_MUTATION": json.dumps([sys.executable, str(mutation_script)])}),
            lambda: runtime.command_deliver(runtime.build_parser().parse_args(deliver_cmd)),
        )
        self.assertEqual((rc, followup_cmd[:1], followup_cmd[followup_cmd.index("--target-kind") + 1], followup_cmd[followup_cmd.index("--terminal") + 1]), (0, ["deliver"], "chat", "orca_session_id:codex-sess-1"))

        # Run Turn 2 deliver synchronously without FAKE_SEND_MUTATION and wait for full in-process settlement.
        self._run_captured(followup_cmd, env)
        self.assertEqual([text_argument(call) for call in agent_send_calls(self.root)], [prompt1, prompt2])
        self.assertEqual(read_state(self.state, cid)["consecutive_auto_turns"], 2)
        self.assertEqual((terminal_list_calls(self.root), send_calls(self.root)), ([], []))
        self.assertFalse(self.osc_target.exists())

    def test_codex_chat_prefill_unsupported_and_post_stop_policy_downgrade(self) -> None:
        """Failure means Codex Chat pause/confirm or post-Stop policy downgrade still calls agent send or fails to roll back consecutive_auto_turns."""
        env = self.chat_env("codex-sess-down", agent="codex")

        def codex_rollout(cid: str, gate: str) -> Path:
            return write_transcript(self.root, f"{cid}.jsonl", [
                {"type": "session_meta", "payload": {"id": cid}},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"type": "event_msg", "payload": {"type": "user_message", "turn_id": "t1", "message": "开始"}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": suggestion("主推指令", alt="手动备选", gate=gate)}]}},
            ])

        r_pause = codex_rollout("codex-chat-pause", "pause")
        self.run_hook_json("codex", "Stop", {"session_id": "codex-chat-pause", "turn_id": "t1", "transcript_path": str(r_pause), "cwd": str(self.workspace)}, env)
        self.assertEqual((agent_show_calls(self.root), agent_send_calls(self.root), len(self.log_events("codex-chat-pause", "chat_prefill_unsupported")), len(read_state(self.state, "codex-chat-pause")["candidates"])), ([], [], 1, 2))

        cid_down = "codex-chat-downgrade"
        r_down = codex_rollout(cid_down, "auto")
        _, _, deliver_cmd = self._capture_stop("deliver", {"session_id": cid_down, "turn_id": "t1", "transcript_path": str(r_down), "cwd": str(self.workspace)}, host="codex", env_extra=env)
        self.assertEqual((read_state(self.state, cid_down)["consecutive_auto_turns"], read_state(self.state, cid_down)["delivery_status"]), (1, "pending"))

        self.assertEqual(run_engine(self.root, self.gemini, self.state, "mode", "confirm").returncode, 0)
        write_transcript(self.root, f"{cid_down}.jsonl", [{"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}}], append=True)
        self._run_captured(deliver_cmd, env)
        settled = read_state(self.state, cid_down)
        self.assertEqual((settled["delivery_status"], settled["consecutive_auto_turns"], settled["auto_submitted_text"], len(settled["candidates"])), ("none", 0, "", 2))
        self.assertEqual(len(self.log_events(cid_down, "chat_prefill_unsupported")), 1)

        r_conf = codex_rollout("codex-chat-confirm", "auto")
        shows_before = len(agent_show_calls(self.root))
        self.run_hook_json("codex", "Stop", {"session_id": "codex-chat-confirm", "turn_id": "t1", "transcript_path": str(r_conf), "cwd": str(self.workspace)}, env)
        self.assertEqual((len(agent_show_calls(self.root)), agent_send_calls(self.root), terminal_list_calls(self.root), len(self.log_events("codex-chat-confirm", "chat_prefill_unsupported"))), (shows_before, [], [], 1))

    def test_chat_fail_closed_isolation_never_falls_back_to_terminal_list(self) -> None:
        """Failure means a missing, closed, mismatched, rejected, or invalid Chat session falls back to terminal list or fails to freeze/roll back."""
        live_terminals = json.dumps([{"handle": "term_live_ws", "agentIdentity": "antigravity", "connected": True, "writable": True, "worktreePath": str(self.workspace), "incarnationId": "agy-live"}])

        def run_stop_case(cid: str, extra_env: dict[str, str | None]) -> dict:
            t = write_transcript(self.root, f"t-{cid}.jsonl", [{"type": "USER_INPUT", "content": "开始"}, {"type": "PLANNER_RESPONSE", "content": suggestion(f"推进 {cid}", gate="auto")}])
            self.run_hook_json("agy", "Stop", self.agy_stop_payload(cid, t), extra_env)
            return read_state(self.state, cid)

        st_missing = run_stop_case("chat-missing-id", self.chat_env("", extra={"ORCA_AGENT_SESSION_ID": None, "FAKE_TERMINALS_JSON": live_terminals}))
        self.assertEqual((st_missing["delivery_status"], len(st_missing["candidates"]), len(self.log_events("chat-missing-id", "auto_submit_no_chat")), len(self.log_events(None, "chat_binding_missing"))), ("none", 1, 1, 1))

        st_closed = run_stop_case("chat-closed", self.chat_env("sess-closed", extra={"FAKE_TERMINALS_JSON": live_terminals, "FAKE_CHAT_SHOW_JSON": json.dumps({"ok": True, "result": {"orcaSessionId": "sess-closed", "kind": "chat", "places": []}})}))
        self.assertEqual((st_closed["delivery_status"], len(self.log_events("chat-closed", "auto_submit_no_chat"))), ("none", 1))

        st_mismatch = run_stop_case("chat-mismatch", self.chat_env("sess-mismatch", agent="codex", extra={"FAKE_TERMINALS_JSON": live_terminals}))
        self.assertEqual((st_mismatch["delivery_status"], len(self.log_events("chat-mismatch", "auto_submit_no_chat")), len(self.log_events(None, "chat_binding_mismatch"))), ("none", 1, 1))

        st_rej = run_stop_case("chat-rejected", self.chat_env("sess-rej", extra={"FAKE_TERMINALS_JSON": live_terminals, "FAKE_CHAT_SEND_RESULT": "agent_unknown"}))
        self.assertEqual((st_rej["delivery_status"], st_rej["consecutive_auto_turns"], self.log_events(None, "send_rejected")[-1]["error_code"]), ("rejected", 0, "agent_unknown"))

        st_inv = run_stop_case("chat-invalid", self.chat_env("sess-inv", extra={"FAKE_TERMINALS_JSON": live_terminals, "FAKE_CHAT_SEND_RESULT": "invalid"}))
        self.assertEqual((st_inv["delivery_status"], len(self.log_events("chat-invalid", "auto_submit_unknown"))), ("unknown", 1))
        self.assertEqual((terminal_list_calls(self.root), send_calls(self.root)), ([], []))
        self.assertFalse(self.osc_target.exists())
        with self.assertRaises(ValueError):
            runtime._start_delivery_send("chat", "orca_session_id:s1", "draft", enter=False)

    def test_orca_cli_command_precedence_leading_dash_prompt_and_chat_osc_suppression(self) -> None:
        """Failure means ORCA_CLI_COMMAND is bypassed, leading-dash prompts break argv parsing, or AGY Chat (including announce-boot) emits PTY OSC 7501 bytes."""
        spaced_dir = self.root / "Orca App" / "bin"
        spaced_dir.mkdir(parents=True, exist_ok=True)
        custom_orca = spaced_dir / "orca"
        custom_orca.write_text(self.orca_path.read_text(encoding="utf-8"), encoding="utf-8")
        custom_orca.chmod(0o755)
        with mock.patch.dict(os.environ, {"ORCA_CLI_COMMAND": str(custom_orca)}, clear=True):
            self.assertEqual(runtime.orca_binary(), str(custom_orca))

        dash_prompt = "-n --text=injected 继续执行"
        t_dash = write_transcript(self.root, "t-dash.jsonl", [{"type": "USER_INPUT", "content": "开始"}, {"type": "PLANNER_RESPONSE", "content": suggestion(dash_prompt, gate="auto")}])
        env = self.chat_env("orca_session_id:sess-dash", extra={"ORCA_CLI_COMMAND": str(custom_orca)})
        _, frame, confirm_cmd = self._capture_stop("confirm-delivery", self.agy_stop_payload("chat-dash-prompt", t_dash), host="agy", env_extra=env)
        self.assertEqual((frame, confirm_cmd[:1]), ("", ["confirm-delivery"]))
        self.assertEqual(agent_send_calls(self.root)[-1], ["agent", "send", "--id", "orca_session_id:sess-dash", "--text", dash_prompt, "--json"])

        missing_orca = str(self.root / "missing-orca-bin")
        with mock.patch.dict(os.environ, {"ORCA_CLI_COMMAND": missing_orca, "PATH": str(self.root / "bin")}, clear=True):
            self.assertEqual(runtime.orca_binary(), missing_orca)
        shows_before = len(agent_show_calls(self.root))
        t_mb = write_transcript(self.root, "t-mb.jsonl", [{"type": "USER_INPUT", "content": "开始"}, {"type": "PLANNER_RESPONSE", "content": suggestion("不应回退 PATH", gate="auto")}])
        self.run_hook_json("agy", "Stop", self.agy_stop_payload("chat-missing-bin", t_mb), self.chat_env("sess-mb", extra={"ORCA_CLI_COMMAND": missing_orca}))
        self.assertEqual((len(agent_show_calls(self.root)), len(self.log_events("chat-missing-bin", "auto_submit_no_chat"))), (shows_before, 1))

        # Complete OSC 7501 suppression across ALL AGY hooks AND announce-boot in Chat mode even with THE_PILOT_OSC_TARGET set.
        for event, body in (
            ("SessionStart", {"conversationId": "chat-osc", "lastUserInput": "hi"}),
            ("PreInvocation", {"conversationId": "chat-osc", "lastUserInput": "hi", "transcriptPath": str(t_dash), "workspacePaths": [str(self.workspace)]}),
            ("PreToolUse", {"toolCall": {"name": "ask_question"}}),
            ("PostToolUse", {"toolCall": {"name": "ask_question"}}),
            ("Stop", {"conversationId": "chat-osc", "error": "boom", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}),
        ):
            self.run_hook_json("agy", event, body, env)
        for boot_args in (["initial prompt"], ["--resume", "conv-1"]):
            boot_res = run_engine(self.root, self.gemini, self.state, "announce-boot", "--", *boot_args, extra_env=env)
            self.assertEqual((boot_res.returncode, boot_res.stdout), (0, ""))
        self.assertFalse(self.osc_target.exists())

        with mock.patch.dict(os.environ, {"ORCA_STRUCTURED_SESSION": "1", "ORCA_PANE_KEY": "pane-1"}, clear=True):
            self.assertFalse(runtime._uses_orca_pane())
            self.assertTrue(runtime._is_structured_chat_env())
            self.assertFalse(runtime._is_structured_chat_env("term_explicit"))
        with mock.patch.dict(os.environ, {"ORCA_STRUCTURED_SESSION": "1", "ORCA_TERMINAL_HANDLE": "term_env"}, clear=True):
            self.assertFalse(runtime._is_structured_chat_env())


if __name__ == "__main__":
    unittest.main()
