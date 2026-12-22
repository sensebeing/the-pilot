"""Universal profile vocabulary and project-neutral scene templates."""

from pathlib import Path

from .assets.runtime import (
    AGENT_LABELS,
    ORCA_AGENT_IDS,
    PILOT_HOSTS,
    UNIVERSAL_ENTRY_KEYS,
    UNIVERSAL_ENTRY_SPECS,
    WORKER_AGENT_ALIASES,
    WORKER_AGENT_ORDER,
    WORKER_EFFORT_LEVELS,
)

PROFILE_SCHEMA = "the-pilot-profile/v1"

LEGACY_PROFILE_SCHEMA = "orca-autopilot-profile/v1"

PILOT_SUBDIR = Path("config") / "the-pilot"

LEGACY_AUTOPILOT_SUBDIR = Path("config") / "autopilot"

CLAUDE_GUIDANCE_SUBPATH = Path(".claude") / "CLAUDE.md"

CODEX_AGENTS_SUBPATH = Path(".codex") / "AGENTS.md"

CODEX_HOOKS_SUBPATH = Path(".codex") / "hooks.json"

ENGINE_NAME = "runtime.py"

LEGACY_ENGINE_NAME = "autopilot.py"

LOCK_NAME = ".pilot.lock"

LEGACY_LOCK_NAME = ".autopilot.lock"

HOOK_GROUP = "the-pilot"

LEGACY_HOOK_GROUP = "orca-agy-autopilot"

MODES = ("gate", "confirm", "off")

REVIEW_AGENT_ORDER = ("codex", "claude", "agy")

COORDINATOR_AGENTS = ("agy", "codex", "both")

COORDINATOR_AGENT_ALIASES = {
    **{
        alias: agent
        for alias, agent in WORKER_AGENT_ALIASES.items()
        if agent in ("agy", "codex")
    },
    "both": "both",
    "agy,codex": "both",
    "codex,agy": "both",
    "antigravity,codex": "both",
    "codex,antigravity": "both",
}

_COORDINATOR_CLI_NAMES: dict[str, tuple[str, ...]] = {
    "agy": ("agy",),
    "codex": ("codex",),
    "both": ("agy", "codex"),
}


def coordinator_cli_names(coordinator: str) -> tuple[str, ...]:
    """Return the CLI executables required by a canonical Tier-1 coordinator."""
    names = _COORDINATOR_CLI_NAMES.get(coordinator)
    if names is None:
        raise ValueError(
            f"orchestration.coordinator_agent 必须是 {list(COORDINATOR_AGENTS)} 之一，实际为 {coordinator!r}"
        )
    return names

SCENE_ORDER = (
    "plan-and-orchestrate",
    "architecture-re-review",
    "deliver-and-verify",
    "closeout-and-sync",
)

PIPELINE_STAGE_CONTRACTS = {
    "plan-and-orchestrate": {
        "deliverable": "先读产品/业务目标、非目标与架构真源，从第一性原理审视需求形态、旧范式与模型能力边界（高频复发/范式取舍先经用户确认止血或根治边界），再零基推导最简领域模型并按改动体量分级递进：轻量单模块修复同轮完成方案与自审定稿，重量改动按详细方案 → 方案级最简架构 Review → 编排实施单步递进；纯研究未获实施授权时仅收敛结论。",
        "quality_bar": "明确唯一 owner、权威实体、唯一生命周期状态机、目标循环/泳道、原子写入、直接读投影、调用拓扑及验证路径；核对平台原生能力与实测物理前提。"
                       "涉及表合并、退场或状态机演进时，锁定退场项前须只读核对实际 Schema 与迁移约束。",
        "simplicity_rule": "扩展纳入权威实体生命周期或读投影。简化从源头消除冗余表、拆分状态机与跨表副作用。"
                           "禁止将子表搬成父表前缀列与次级状态列，或只剪外围。冻结审定蓝图与预算，降标须获用户确认。",
    },
    "architecture-re-review": {
        "deliverable": "双锚点重读（产品/业务目标与非目标 + Anchor 0 冻结蓝图与预算），盘点改动后模块全貌（含外部契约与旧路径清理），从第一性原理零基对账并按体量完成独立架构审查。",
        "quality_bar": "先审范式与可删减面，再核对存活表、状态机、调用链、唯一 owner、边界、契约与风险闭合；重量级改动须按 review_agents 优先级通过独立架构审查且零阻塞项方可进入交付。",
        "simplicity_rule": "拒绝未经授权的蓝图改写或预算放宽。表数减少但父表列数或次级状态列增加、AST 语句、状态机或泳道未收敛，"
                           "按搬列合表打回。代码/过渡适配层超预算、适配层超过核心底座、消费端复制旧协议模拟/重复投影、旁路扩展、保留双轨/旧路径、无合同预支列/枚举/状态机，或以特判/黑白名单/局部重试/封装排版代替结构收敛，均打回源头重构。",
    },
    "deliver-and-verify": {
        "deliverable": "按授权完成合入、环境验证和所需的定向实跑证据，汇报验证证据并向收尾同步交接。",
        "quality_bar": "每个交付动作都有与当前改动匹配的验证结果、剩余风险和可追溯证据。"
                       "回填、收紧约束或删表删列的迁移在合入或发布前，能访问目标环境时须只读核查孤儿行、延迟外键、历史枚举/版本值。"
                       "尚有文档/台账、已授权结案/回执或受控工作区义务时必须路由到 closeout-and-sync，严禁提前输出 scene=NONE。",
        "simplicity_rule": "只执行尚未完成且有证据价值的交付步骤，不重复部署或扩大测试范围；最终整体报告留待收尾同步四项清零后统一交付。",
    },
    "closeout-and-sync": {
        "deliverable": "按四项退出清单完成文档与台账同步、已授权结案与回执、受控 worker 与工作区资源回收，并交付精简最终整体报告。",
        "quality_bar": "文档台账、结案回执、协作资源回收（worker-release 与 reclaimable 清零、session-owned 回收、保留 shared/unknown）与最终整体报告四项全部清零后才输出 scene=NONE。",
        "simplicity_rule": "收尾只保留真实义务、资源清理与精简最终报告，不新增流程证明或重复记录。",
    },
}

DELIVER_STRATEGIES = ("merge_dev_e2e", "merge_dev_only", "local_verify_only")

GEMINI_BEGIN = "<!-- BEGIN THE_PILOT_PROFILE -->"

GEMINI_END = "<!-- END THE_PILOT_PROFILE -->"

SCENES_BEGIN = "<!-- BEGIN THE_PILOT_SCENES -->"

SCENES_END = "<!-- END THE_PILOT_SCENES -->"

ORCHESTRATION_BEGIN = "<!-- BEGIN THE_PILOT_ORCHESTRATION -->"

ORCHESTRATION_END = "<!-- END THE_PILOT_ORCHESTRATION -->"

SHELL_ENV_BEGIN = "# BEGIN THE_PILOT_SHELL_ENV"

SHELL_ENV_END = "# END THE_PILOT_SHELL_ENV"

LEGACY_GEMINI_BEGIN = "<!-- BEGIN ORCA_AUTOPILOT_PROFILE -->"

LEGACY_GEMINI_END = "<!-- END ORCA_AUTOPILOT_PROFILE -->"

LEGACY_SCENES_BEGIN = "<!-- BEGIN AUTOPILOT SCENES -->"

LEGACY_SCENES_END = "<!-- END AUTOPILOT SCENES -->"

UNMANAGED_SCENES_MARKERS_ERROR = (
    "GEMINI.md 托管块外存在未托管的场景标记 <!-- BEGIN/END THE_PILOT_SCENES -->"
    "（或旧版 <!-- BEGIN/END AUTOPILOT SCENES -->）；请先清理旧手工场景段再安装"
)

HARNESS_ORCHESTRATION_SENTENCE = (
    "主会话从业务目标零基推导最简领域模型并严格评审；子会话按模型实施，仅文件组织可调整，"
    "理由在 worker_done 汇报，不得降低最简领域模型要求。架构分歧必须用 "
    "`orca orchestration ask` 回传；主会话 `reply` 不得默许双表/双状态机、用 Python 封装或排版代替"
    "结构收敛、在核心实体外加旁路表或状态机。"
    "严禁主/子会话擅自改写已审定蓝图或调松门禁指标。遇到新的物理约束，须由主会话调 `ask_question` 获用户确认后方可调整。"
    "锁定废弃流程表的白盒测试改测领域入口与核心实体真值"
)

DEFAULT_SPECS = {'entry_order': list(UNIVERSAL_ENTRY_KEYS),
 'entry_specs': UNIVERSAL_ENTRY_SPECS,
 'presets': {'recommended': {'pilot': {'mode': 'gate', 'max_consecutive_auto_turns': 8},
                             'scenes': {'enabled_scenes': ['plan-and-orchestrate',
                                                           'architecture-re-review',
                                                           'deliver-and-verify',
                                                           'closeout-and-sync'],
                                        'deliver_strategy': 'merge_dev_e2e'},
                             'shortcuts': {'enabled_entry': list(UNIVERSAL_ENTRY_KEYS)}},
             'conservative': {'pilot': {'mode': 'confirm', 'max_consecutive_auto_turns': 4},
                              'scenes': {'enabled_scenes': ['plan-and-orchestrate',
                                                            'architecture-re-review',
                                                            'deliver-and-verify',
                                                            'closeout-and-sync'],
                                         'deliver_strategy': 'merge_dev_e2e'},
                              'shortcuts': {'enabled_entry': list(UNIVERSAL_ENTRY_KEYS)}},
             'orchestration-only': {'pilot': {'mode': 'off', 'max_consecutive_auto_turns': 4},
                                    'scenes': {'enabled_scenes': [],
                                               'deliver_strategy': 'merge_dev_e2e'},
                                    'shortcuts': {'enabled_entry': [],
                                                  'custom_entry': {},
                                                  'custom_comma': {},
                                                  'template_overrides': {}}}},
 'scene_specs': {'plan-and-orchestrate': {'file': '01-plan-and-orchestrate.md',
                                          'order': 10,
                                          'title': '方案收敛与 Orca 编排实施',
                                          'description': '待出方案、重量方案待审，或方案审定/复审列待改项时触发；纯研究未获授权仅收敛结论。',
                                          'auto_in_gate_mode': True,
                                          'required_guardrail': '确保达到设计目标、最简架构设计要求、工程质量要求',
                                          'fallback_prompt': '先读目标/非目标与架构真源，从第一性原理审视需求形态与旧范式（反复修补先确认止血或根治），轻量同轮自审定稿、重量先详案再反向证伪定稿，审定后编排实施并严格 review，确保达到设计目标、最简架构设计要求、工程质量要求',
                                          'body': '## 场景构造说明\n'
                                                  '\n'
                                                  '1. **方案准入（第一性原理前置门，拒绝表象补丁）**：先读目标/非目标与架构真源（缺则说明），审：①目标对齐；②需求与旧范式（反复修补评估止血/替换）；③模型演进（半年后模型能稳定处理则删）与原生能力；④物理前提（禁纸面方案）。再从业务目标零基推导改动后最简领域模型，明确唯一 owner、核心实体与状态机、写入原子收敛、读取直接投影。\n'
                                                  '   - 扩展纳入权威实体生命周期或读投影，不得新增平行状态机或旁路流程表；简化/修复确定权威实体关系、唯一生命周期状态机与目标控制循环/泳道，从源头消除冗余表、拆分状态机与跨表副作用。\n'
                                                  '   - 表合并/退场/状态机演进：定稿前只读预检 Schema 与迁移约束（主键与唯一键粒度、外键 `ON DELETE`、独立擦除或计费生命周期），保留独立实体并锁定退场项；禁搬成父表前缀列与次级状态列，或只剪外围附表留双轨。\n'
                                                  '2. **按体量分级递进**：\n'
                                                  '   - **轻量级**（单模块修复，无跨服务/合同/Schema/状态机演进）：`,1` 同轮出精简方案并反向自审定稿进 ③；`,2` 审定后待确认。\n'
                                                  '   - **重量级**（跨模块/新机制/Schema 或状态机演进/外部合同，严禁跳步合并）：\n'
                                                  '     - **进度 ①（定位/初审完成）**：严禁直接编排子工作区改代码；`,1` 产出详细的工程架构修复/收敛方案（留报告），`,2` 先确认边界契约。\n'
                                                  '     - **进度 ②（详细方案待审）**：严禁未经方案 review 直接启动实施；`,1` 主会话做方案级最简架构 Review（不拉单独审查子会话），反向证伪尝试删减新增实体/状态机/适配层/配置（暴露止血或范式取舍即调 `ask_question`），核对约束并冻结蓝图与预算；`,2` 对方案做最简架构 review 后先停下等我确认再进入实施。\n'
                                                  '   - **进度 ③（已审定）**：`,1` 按已审定方案通过 Orca 编排子工作区推进实施并严格 review（冻结蓝图与预算，涵盖退场项和本轮交付范围）；`,2` 先做首阶段/核心模块。\n'
                                                  '   - **非实施边界**：纯研究未获实施授权，或主矛盾已实证收敛仅剩无实测依据的次级优化时，收敛结论并输出 `scene=NONE`。\n'
                                                  '   - 句末含：**「确保达到设计目标、最简架构设计要求、工程质量要求」**。\n'
                                                  '3. **门禁判定**：进度 ① → ② → ③ 均按第一步分类；A 类及已确认边界内的 B 类 `gate=auto` 单步递进，B 类方案/裁决未确认 `gate=pause`，同步提问直接调 `ask_question`（不写标签），异步待答输出 `scene=NONE`。\n'
                                                  '\n'
                                                  '## 回复示例\n'
                                                  '\n'
                                                  '- 轻量 **,1**：`先核对目标/非目标与复发史，从第一性原理同轮出精简方案并反向自审定稿，确保达到设计目标、最简架构设计要求、工程质量要求`\n'
                                                  '- 重量 ① **,1**：`先读产品目标/非目标与架构真源，审视需求形态与旧范式后出详细工程架构方案（含止血/根治取舍）`（句末带上述底线）\n'
                                                  '- 重量 ② **,1**：`从第一性原理反向证伪并尝试删减新增复杂度，核对约束证据后定稿`（句末带上述底线）\n'
                                                  '- 进度 ③ **,1**：`按审定方案编排子工作区实施并严格 review，确保达到设计目标、最简架构设计要求、工程质量要求`\n'
                                                  '\n'
                                                  '{{CUSTOM_GUARDRAILS}}'},
                 'architecture-re-review': {'file': '02-architecture-re-review.md',
                                            'order': 20,
                                            'title': '实施后全任务最简架构复审循环',
                                            'description': '实施或整改代码后须全局复审清零，方可交付或收尾。',
                                            'auto_in_gate_mode': True,
                                            'required_guardrail': '确保达到最简架构与工程质量要求',
                                            'fallback_prompt': '对照产品目标/非目标与 Anchor 0 双锚点，盘点模块全貌并做第一性原理零基对账与体量漂移核查（重量含独立审查），确保达到最简架构与工程质量要求',
                                            'body': '## 场景判断与构造说明\n'
                                                    '\n'
                                                    '1. **复审范围与治本判断**：按三步复审整个任务代码。\n'
                                                    '   - ① 显式重读起点文档（Anchor 0：最初审查报告、原始业务需求或初版架构设计）与产品目标/非目标及架构简化真源，严禁仅看子计划、指标表或凭记忆。\n'
                                                    '   - ② 盘点改动后受影响模块全貌（Whole-Module Reality：存活表/Schema、状态机、子包职责、触发器、读写主链、外部契约与旧路径清理），严禁只看本轮 diff。\n'
                                                    '   - ③ 从业务目标做零基对账：每张表、每个状态机和调用链是否最简？扩展另起旁路表/平行状态机，只合函数不合表、留双轨/旧路径、压代码排版凑数或以特判/黑白名单/局部重试掩盖根因，均判未达标并打回源头重构。'
                                                    '对照 Anchor 0、已审定蓝图与 `main`，拒未经授权的蓝图改写或预算放宽；父表列数或次级状态列增加、AST 语句、状态枚举、控制循环与泳道未收敛，或代码/过渡适配层超预算、适配层超过核心底座、复制旧协议模拟/重复投影、无合同预支列/枚举/状态机，同判打回源头重构。\n'
                                                    '   三步复审通过且架构与质量问题清零后才可进入交付（含 `,2`）。\n'
                                                    '2. **独立审查门槛（`{{REVIEW_PRIORITY}}`）**：轻量主会话对账+门禁；重量（跨模块/状态机/Schema/0→1）须传双锚点与阻断标准，按 `{{REVIEW_PRIORITY}}` 先审范式/可删减面再审细节，零阻塞进 `deliver-and-verify`。\n'
                                                    '3. **主推与备选**：`,1` 执行三步对账（重量含独立审查）；`,2` 仅调复审节奏，未清零禁跳过审查直接合入。\n'
                                                    '\n'
                                                    '## 回复示例\n'
                                                    '\n'
                                                    '- **,1（主推）**：`双锚点（目标/非目标+Anchor 0）盘点全貌、零基对账与体量核查（重量含 {{REVIEW_PRIORITY}} 独立审查），确保达到最简架构与工程质量要求`\n'
                                                    '- **,2（备选）**：`先按 {{REVIEW_PRIORITY}} 独立架构审查，零阻塞后再交付验证`\n'
                                                    '\n'
                                                    '{{CUSTOM_GUARDRAILS}}'},
                 'deliver-and-verify': {'file': '03-deliver-and-verify.md',
                                        'order': 30,
                                        'title': '按实际进度合入、发 dev 与端到端验证',
                                        'description': '架构与质量清零、尚未完成交付验证（合入 main/发 dev/E2E/实跑）时触发，优先于文档同步。',
                                        'auto_in_gate_mode': True,
                                        'required_guardrail': '过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步',
                                        'fallback_prompt': '{{DELIVER_FALLBACK_PROMPT}}',
                                        'body': '## 场景判断与构造说明\n'
                                                '\n'
                                                '1. **交付策略（真源 `profile.json` `scenes.deliver_strategy`）**：\n'
                                                '{{DELIVER_STRATEGY_BINDING}}\n'
                                                '按仓库 `AGENTS.md`/`CLAUDE.md`、runbook 与已授权技能执行（发布交接按流程）。'
                                                '发布 prod 前必须 `gate=pause`，人工确认一次；`prod` E2E 与全量/批量套件须明确要求。\n'
                                                '2. **迁移预检**：含回填、收紧约束或删表删列迁移，合入或发布前须只读核查目标环境孤儿行、延迟外键、历史枚举/版本值；不可访问记录未验证范围。\n'
                                                '3. **主推与 Stage 4 强制交接（不重复已完成动作）**：\n'
                                                '{{DELIVER_GUIDANCE}}\n'
                                                '   - **强制交接**：仍有未同步文档/台账、已授权结案/回执或未释放 worker/`session-owned` 工作区时，严禁输出 `scene=NONE`，必须路由到 `closeout-and-sync`（`gate=auto`）。\n'
                                                '4. **备选 `,2`**：\n'
                                                '{{DELIVER_ALTERNATIVES}}\n'
                                                '\n'
                                                '## 回复示例\n'
                                                '\n'
                                                '{{DELIVER_EXAMPLES}}\n'
                                                '\n'
                                                '{{CUSTOM_GUARDRAILS}}'},
                 'closeout-and-sync': {'file': '04-closeout-and-sync.md',
                                       'order': 40,
                                       'title': '文档同步与工作区收尾',
                                       'description': '{{DELIVER_COMPLETION}}且仍有文档、结案/回执或工作区回收义务时触发；四项清零后输出 scene=NONE。',
                                       'auto_in_gate_mode': True,
                                       'required_guardrail': '',
                                       'fallback_prompt': '同步任务文档，完成已授权结案与回执，释放受控 worker 并回收工作区，最后给出精简整体报告',
                                       'body': '## 四项退出清单\n'
                                               '\n'
                                               '1. **文档与台账同步**：按 `AGENTS.md`/`CLAUDE.md` 与 runbook 同步文档及台账、记未完 owner 并合入目标分支。\n'
                                               '2. **已授权结案与回执**：按已授权的领域技能完成结案与回执（外部发送仍遵循当前授权）；当尚有已授权的结案/通知/回收义务未完时路由 `closeout-and-sync`（`gate=auto`）推进 `,1`，禁反问或 `scene=NONE`/`gate=pause`。\n'
                                               '3. **协作资源回收**：`worker-release`，确认 `worker-list --terminal-state reclaimable` 清零，按工作区生命周期脚本清 `session-owned` 与已落地分支，留 `shared`/归属不明文件。\n'
                                               '4. **最终报告与退出**：前三项清零后交精简最终整体报告并输出 `<!-- pilot: {"scene": "NONE"} -->`。激活 `,loop` 时：有实质改动有余波则 `plan-and-orchestrate`+`"loop":"next"`；清零/微瑕/末波 `"scene":"NONE","loop":"done"` 结案。\n'
                                               '\n'
                                               '## 回复示例\n'
                                               '\n'
                                               '- **,1（主推）**：`同步文档台账，完成结案回执，释放 worker 并回收工作区，交精简整体报告`\n'
                                               '\n'
                                               '{{CUSTOM_GUARDRAILS}}'}},
 'deliver_content': {'merge_dev_e2e': {'binding': '   - **`merge_dev_e2e`**：主推「合入 main → 发 dev → 定向 E2E」，跳过已完成步骤；部署后默认执行受影响链路的定向 dev E2E（无需或当前环境不具备执行条件时跳过）。',
                                      'guidance': '   - 跳过已完成项；无需/无法 E2E 说明原因与风险直转 `closeout-and-sync`。\n'
                                                  '   - 句末带「过程中若发现问题遵循最简架构设计修复，完成后汇报验证证据并转入收尾同步」。',
                                      'alternatives': '   - 主推含 E2E 时 `,2` 先合入/发 dev 核验部署暂缓 E2E；只剩 E2E 则跳过并核查相关文档。',
                                      'examples': '- **,1（主推）**：`合入 main 并发 dev，执行相关链路定向 E2E；过程中若发现问题按最简架构修复，完成后汇报验证证据并转入收尾同步`\n'
                                                  '- **,2（备选）**：`先合入 main 并发 dev 完成部署核验，暂不执行 E2E`',
                                      'fallback': '合入 main 并发 dev，然后执行相关链路的定向 E2E 测试；过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步',
                                      'completion': '已经完成 main 合入、dev 发布及定向 E2E 验证（或已核实无需/无条件执行 E2E 并说明原因）'},
                     'merge_dev_only': {'binding': '   - **`merge_dev_only`**：主推「合入 main → 发 dev 部署核验」，**不生成 E2E 主推**，跳过已完成步骤。',
                                        'guidance': '   - 未合入：`合入 main 并发 dev 完成部署核验（不执行 E2E）`；已合入未发 dev：`发 dev 完成部署核验（不执行 E2E）`；已发 dev 转收尾。不生成 E2E 指令。\n'
                                                    '   - 句末带「过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步」。',
                                        'alternatives': '   - 合入+发 dev 时 `,2` 先完成 main 合入；仅发 dev 时 `,2` 核查本任务相关文档。',
                                        'examples': '- **,1（主推）**：`合入 main 并发 dev 完成部署核验（不执行 E2E）；过程中若发现问题遵循最简架构设计修复，完成后汇报验证证据并转入收尾同步`\n'
                                                    '- **,2（备选）**：`先合入 main，等部署核验通过后再继续`',
                                        'fallback': '合入 main 并发 dev 完成部署核验（不执行 E2E）；过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步',
                                        'completion': '已经完成 main 合入、dev 发布及部署核验（不执行 E2E）'},
                     'local_verify_only': {'binding': '   - **`local_verify_only`**：不发 `dev`、不跑 E2E；主推「合入 main → 本地实跑验收 → 转入收尾同步」，跳过已完成步骤。',
                                           'guidance': '   - 未合入：`合入 main 并完成本地实跑验收（不发布 dev、不执行 E2E）`；已合入则补做本地实跑验收并转收尾。不发 dev、不生成 E2E 指令。\n'
                                                       '   - 句末带「过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步」。',
                                           'alternatives': '   - `,2` 核查本任务相关文档是否已按最新代码和设计更新。',
                                           'examples': '- **,1（主推）**：`合入 main 并完成本地实跑验收（不发布 dev、不执行 E2E）；过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步`\n'
                                                       '- **,2（备选）**：`再整体核查本任务相关文档，确认已按最新代码和设计更新`',
                                           'fallback': '合入 main 并完成本地实跑验收（不发布 dev、不执行 E2E）；过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步',
                                           'completion': '已经完成 main 合入与本地实跑验收（不发布 dev、不执行 E2E）'}}}
