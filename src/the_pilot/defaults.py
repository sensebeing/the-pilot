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
        "deliverable": "先读产品/业务目标、非目标与架构真源，跨模块/复杂定位并发派发 2–4 个只读探针（--setup skip，按证据面切片，只交取证结论不改代码/单测，禁主会话单线程串行翻 30+ 文件）；从第一性原理审视需求形态、旧范式与模型能力边界（复发问题在当前授权内直接根治，需跨边界重构或产品/排期取舍时升 B 类确认），再零基推导最简领域模型并按改动体量分级递进：轻量单模块修复定位后同轮完成方案、自审定稿并直接编排子工作区实施，重量改动按详细方案 → 方案级最简架构 Review（先质疑前提与可删存量或照搬旧范式，再反向证伪删减新增复杂度，跨模块按 ≤25 个生产文件/Wave 竖切） → 编排实施单步递进（跨服务/跨端大特性先落 ≤10 文件共享契约/Schema PR 至 main，再基于新 origin/main 并行拉起 2–4 个隔离 new-child 子工作区按模块实施；实施/整改派工 Spec 必附 3–5 条关键并发/幂等/失败/边界必过反例（Pre-Mortem）写进回归单测才算完工，整改契约含 Pattern-Wide Sweep 与失败反例回归单测）；纯研究未获实施授权时仅收敛结论。",
        "quality_bar": "明确唯一 owner、权威实体、唯一生命周期状态机、目标循环/泳道、原子写入、直接读投影、调用拓扑及验证路径；核对平台原生能力与实测物理前提。"
                       "涉及表合并、退场或状态机演进时，锁定退场项前须只读核对实际 Schema 与迁移约束。",
        "simplicity_rule": "扩展纳入权威实体生命周期或读投影。简化从源头消除冗余表、拆分状态机与跨表副作用。"
                           "禁止将子表搬成父表前缀列与次级状态列，或只剪外围。锁定架构不变量、绑定硬门禁（merge-base/CI 与审定复杂度预算）、外部契约与退场目标，架构降级、退场取消或放宽硬门禁须获用户确认。",
    },
    "architecture-re-review": {
        "deliverable": "双锚点重读（产品/业务目标与非目标 + Anchor 0 架构不变量、绑定硬门禁与退场目标），盘点改动后模块全貌（含外部契约与旧路径清理），从第一性原理零基对账并按体量完成独立架构审查。",
        "quality_bar": "先审范式与可删减面，再核对存活表、状态机、调用链、唯一 owner、边界、契约与风险闭合；严禁在 worker_done 唤醒回合未经双锚点三步零基复审与独立审查直接放行合入，但确定性 gate=auto 派发（核查后直拉独立审查/guard review、打回整改、审查零阻塞后通知落地）应同回合直发并 scene=NONE 挂起；非重量级仅在启用 the-guard 且引擎满足 review_agents 优先级时直接以 guard review 作独立审查主体并复用 GO 回执，否则仍按 review_agents 独立审查；重量级并行独立架构审查与 guard review 且禁同引擎重复全审、整改轮默认增量禁用 --force，零阻塞项方可进入交付。",
        "simplicity_rule": "拒绝未经授权的架构降级、退场取消或放宽绑定硬门禁（含 merge-base 与审定复杂度预算）。表数减少但父表列数或次级状态列增加、AST 语句、状态机或泳道未收敛，"
                           "按搬列合表打回。超绑定预算、过度设计与冗余过渡适配层、适配层超过核心底座、消费端复制旧协议模拟/重复投影、旁路扩展、保留双轨/旧路径、无合同预支列/枚举/状态机，或以特判/黑白名单/局部重试/封装排版代替结构收敛，均打回源头重构。",
    },
    "deliver-and-verify": {
        "deliverable": "按授权完成合入、环境验证和所需的定向实跑证据，汇报验证证据并向收尾同步交接。",
        "quality_bar": "每个交付动作都有与当前改动匹配的验证结果、剩余风险和可追溯证据；审查零阻塞且授权明确时，worker_done 唤醒回合可直接通知 worker 落地并 scene=NONE 挂起等待返回，仅本地收尾或未确认 B 类路由本场景。"
                       "快速单测绿灯提交后，重型构建/集成测试可与只读 guard review 并行；Wave 1 合入 main 进入部署/E2E 窗口时，可立即基于已落地 main SHA 拉起 Wave 2 实施（流水线重叠）。"
                       "回填、收紧约束或删表删列的迁移在合入或发布前，能访问目标环境时须只读核查孤儿行、延迟外键、历史枚举/版本值。"
                       "交付完成且无在途 worker 等待时，尚有文档/台账、已授权结案/回执或受控工作区回收义务必须路由到 closeout-and-sync，严禁提前输出 scene=NONE。",
        "simplicity_rule": "只执行尚未完成且有证据价值的交付步骤，不重复部署或扩大测试范围；最终整体报告留待收尾同步四项清零后统一交付。",
    },
    "closeout-and-sync": {
        "deliverable": "按四项退出清单完成文档与台账同步、已授权结案与回执、受控 worker 与工作区资源回收，并交付附第一性原理收口判读的精简最终整体报告。",
        "quality_bar": "等待已派发 worker 唤醒期间仍用 scene=NONE；交付返回且无在途 worker 后，须完成文档台账、结案回执、协作资源回收（worker-release 与 reclaimable 清零、session-owned 回收、保留 shared/unknown）与最终整体报告四项清零，并完成反证式收口判读（禁以「本轮未引入补丁」替代，须跳出本轮改动反问上下游子系统是否存在近 30 天反复修补、语义过载或可整块退役旧机制），确认无上述债务已收敛后才输出最终 scene=NONE；若有明确范式债务，须显式列明债务并以 plan-and-orchestrate（gate=pause）给出根治选项。",
        "simplicity_rule": "收尾只保留真实义务、资源清理、精简最终报告与反证式收口判读，不新增流程证明或重复记录，也不以「本轮未引入补丁」掩盖上下游残留范式债务。",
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
    "主会话守住架构不变量、绑定硬门禁、外部契约与退场目标，自主裁决实施/复审工程调整（修补审查缺陷、代码级约束、非门禁文件与体量微调）；"
    "涉产品取舍、架构降级（新增表/状态机/双轨、取消退役项）、放宽硬门禁或外部/安全边界变更时，调 `ask_question` 请用户拍板。"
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
                                          'description': '待出方案、待审详案或审定/复审待改时触发；纯研究未授权仅收敛结论。',
                                          'auto_in_gate_mode': True,
                                          'required_guardrail': '确保达到设计目标、最简架构设计要求、工程质量要求',
                                          'fallback_prompt': '先读目标/非目标与架构真源，从第一性原理审视需求形态与旧范式（复发问题授权内直接根治、跨边界取舍升 B 类），轻量同轮自审定稿并直派实施、重量先详案再质疑前提与可删存量或照搬旧范式并反向证伪定稿，审定后编排实施并严格 review，确保达到设计目标、最简架构设计要求、工程质量要求',
                                          'body': '## 场景构造说明\n'
                                                  '\n'
                                                  '1. **方案准入（第一性原理前置门）**：先读目标/非目标与架构真源，跨模块定位并发派 2–4 只读探针（`--setup skip` 按证据面切片、只取证不改代码，禁串行翻 30+ 文件）；核查①目标对齐②形态/旧范式③半年后模型能稳定处理则删、优先原生④物理前提。再从业务目标零基推导改动后最简领域模型，定唯一 owner、核心实体与状态机、写入原子收敛、读取直接投影。\n'
                                                  '   - 扩展纳入权威实体生命周期或读投影，不得新增平行状态机或旁路流程表；简化/修复定权威实体关系、唯一生命周期状态机与目标控制循环/泳道，消除冗余表、拆分状态机与跨表副作用。\n'
                                                  '   - 表合并/退场：定稿前只读预检 Schema 与迁移约束（主键与唯一键粒度、外键 `ON DELETE`、独立擦除或计费生命周期），禁子表搬父表前缀列与次级状态列或只剪外围附表留双轨。\n'
                                                  '2. **按体量分级递进**：\n'
                                                  '   - **轻量级**（单模块，无新表/跨服务/Schema/状态机）：`,1` 同轮自审定稿并**直接编排子工作区实施**；`,2` 定稿待确认。\n'
                                                  '   - **重量级**（跨模块/新机制/Schema/状态机/外部合同，严禁跳步合并）：\n'
                                                  '     - **进度 ①（定位完成）**：严禁直接编排子工作区改代码；`,1` 产出详细的工程架构修复/收敛方案，`,2` 先确认边界契约。\n'
                                                  '     - **进度 ②（详案待审）**：严禁未经方案 review 直接启动实施；`,1` 做方案级最简架构 Review，先质疑前提与可删存量或照搬旧范式，再反向证伪尝试删减新增实体/状态机/适配层/配置，锁定架构不变量、绑定硬门禁、外部契约与退场目标（跨模块按 ≤25 生产文件/Wave 竖切）；`,2` 对方案做最简架构 review 后先停下等我确认再进入实施。\n'
                                                  '   - **进度 ③（已审定）**：`,1` 按已审定方案通过 Orca 编排子工作区推进实施并严格 review（涵盖退场项和本轮交付范围；跨服务/跨端先落 ≤10 文件契约 PR 至 `main` 后并行拉 2–4 `new-child` 按模块实施；实施/整改 Spec 附 3–5 条 Pre-Mortem 必过反例写进单测；整改含 Pattern-Wide Sweep 与失败反例回归单测）；`,2` 先核心模块。\n'
                                                  '   - **非实施边界**：纯研究未授权或仅剩无实测依据的次级优化，收敛结论输出 `scene=NONE`。\n'
                                                  '   - 句末含：**「确保达到设计目标、最简架构设计要求、工程质量要求」**。\n'
                                                  '3. **门禁判定**：进度 ① → ② → ③ 均按第一步分类；A 类及已确认边界内的 B 类 `gate=auto` 单步递进，B 类方案/裁决未确认 `gate=pause`，同步提问直接调 `ask_question`（不写标签），异步待答输出 `scene=NONE`。\n'
                                                  '\n'
                                                  '## 回复示例\n'
                                                  '\n'
                                                  '- 轻量 **,1**：`核对目标/非目标与复发史，同轮自审定稿并直派实施`\n'
                                                  '- 重量 ① **,1**：`读目标/非目标与架构真源，审视需求形态与旧范式出详案`\n'
                                                  '- 重量 ② **,1**：`先质疑前提与可删存量或照搬旧范式，再反向证伪并尝试删减新增复杂度并定稿`\n'
                                                  '- 进度 ③ **,1**：`按审定方案编排实施并严格 review`'},
                 'architecture-re-review': {'file': '02-architecture-re-review.md',
                                            'order': 20,
                                            'title': '实施后全任务最简架构复审循环',
                                            'description': '实施或整改代码后须全局复审清零，方可交付或收尾。',
                                            'auto_in_gate_mode': True,
                                            'required_guardrail': '确保达到最简架构与工程质量要求',
                                            'fallback_prompt': '对照产品目标/非目标与 Anchor 0 双锚点，盘点模块全貌并做第一性原理零基对账与结构收敛核查（重量含独立审查），确保达到最简架构与工程质量要求',
                                            'body': '## 场景判断与构造说明\n'
                                                    '\n'
                                                    '1. **复审范围与治本判断**：\n'
                                                    '   - ① 显式重读起点文档（Anchor 0：最初审查报告、原始业务需求或初版架构设计）与产品目标/非目标及架构简化真源，严禁仅看子计划、指标表或凭记忆。\n'
                                                    '   - ② 盘点改动后受影响模块全貌（Whole-Module Reality：存活表/Schema、状态机、子包职责、触发器、读写主链、外部契约与旧路径清理），严禁只看本轮 diff。\n'
                                                    '   - ③ 从业务目标做零基对账：对照 Anchor 0 架构不变量、绑定硬门禁、退场目标与 `main`（拒绝未经授权的架构降级、退场取消或放宽硬门禁），审每张表、每个状态机和调用链是否最简；凡扩展另起旁路表/平行状态机、只合函数不合表、留双轨/旧路径、压代码排版凑数、特判/黑白名单/重试，或父表列数或次级状态列增加而 AST 语句、状态枚举、控制循环与泳道未收敛，或超绑定预算、过度设计与冗余过渡适配层、适配层超过核心底座、复制旧协议模拟/重复投影、无合同预支列/枚举/状态机，均判未达标并打回源头重构。\n'
                                                    '   三步复审通过且架构与质量问题清零后才可进入交付（含 `,2`）。\n'
                                                    '2. **独立审查（`{{REVIEW_PRIORITY}}`）与唤醒直发**：禁在 `worker_done` 唤醒未经双锚点三步复审与独立审查直接放行合入；确定性 `gate=auto` 派发（审查/整改/落地）同回合直发并 `scene=NONE` 挂起，仅自审/未确认 B 类路由。非重量级仅在启用 `the-guard` 且引擎满足 `{{REVIEW_PRIORITY}}` 时以 `guard review` 代独立审查并复用 `GO` 回执（禁无回执同引擎双审），否则按 `{{REVIEW_PRIORITY}}` 独立审查；重量级并行独立复审+`guard review`（禁同引擎重审），整改轮默认增量禁用 `--force`，先审范式/可删减面再审细节，零阻塞交付。\n'
                                                    '3. **主推/备选**：`,1` 三步对账+独立审查；`,2` 仅调节奏，未清零禁跳过审查直接合入。\n'
                                                    '\n'
                                                    '## 回复示例\n'
                                                    '\n'
                                                    '- **,1（主推）**：`双锚点（目标/非目标+Anchor 0）盘点全貌与零基对账（含 {{REVIEW_PRIORITY}} 独立审查），确保达到最简架构与工程质量要求`\n'
                                                    '- **,2（备选）**：`先按 {{REVIEW_PRIORITY}} 独立审查，零阻塞后交付`'},
                 'deliver-and-verify': {'file': '03-deliver-and-verify.md',
                                        'order': 30,
                                        'title': '按实际进度合入、发 dev 与端到端验证',
                                        'description': '架构清零待交付验证（合入/发 dev/E2E/实跑）时触发，优先于文档同步。',
                                        'auto_in_gate_mode': True,
                                        'required_guardrail': '过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步',
                                        'fallback_prompt': '{{DELIVER_FALLBACK_PROMPT}}',
                                        'body': '## 场景判断与构造说明\n'
                                                '\n'
                                                '1. **交付策略（真源 `scenes.deliver_strategy`）**：\n'
                                                '{{DELIVER_STRATEGY_BINDING}}\n'
                                                '按仓库 `AGENTS.md`/`CLAUDE.md`、runbook 与已授权技能（含发布交接）执行。'
                                                '发布 prod 前必须 `gate=pause`，人工确认一次；`prod` E2E 与全量/批量套件须明确要求。\n'
                                                '2. **迁移预检**：回填、收紧约束或删表删列，合入或发布前只读核查目标环境孤儿行、延迟外键、历史枚举/版本值（不可访问记未验范围）。\n'
                                                '3. **主推、流水线与强制交接**：\n'
                                                '   - 审查清零且已授权时，`worker_done` 唤醒直派 worker 落地并 `scene=NONE` 挂起待返回，仅本地/未确认 B 类路由。快测提交后，重型构建/集成测试可与只读 `guard review` 并行；Wave 1 合入 `main` 进部署/E2E 时立即基于新 `main` 拉起 Wave 2。\n'
                                                '{{DELIVER_GUIDANCE}}\n'
                                                '   - **强制交接**：交付完成且无在途 worker 等待时，仍有未同步文档、结案或未释放 worker/`session-owned`，严禁输出 `scene=NONE`，必须路由到 `closeout-and-sync`（`gate=auto`）。\n'
                                                '4. **备选 `,2`**：\n'
                                                '{{DELIVER_ALTERNATIVES}}\n'
                                                '\n'
                                                '## 回复示例\n'
                                                '\n'
                                                '{{DELIVER_EXAMPLES}}'},
                 'closeout-and-sync': {'file': '04-closeout-and-sync.md',
                                       'order': 40,
                                       'title': '文档同步与工作区收尾',
                                       'description': '{{DELIVER_COMPLETION}}且仍有文档、结案/回执或工作区回收义务时触发；四项清零后输出 scene=NONE。',
                                       'auto_in_gate_mode': True,
                                       'required_guardrail': '',
                                       'fallback_prompt': '同步任务文档，完成已授权结案与回执，释放受控 worker 并回收工作区，最后给出精简整体报告',
                                       'body': '## 四项退出清单\n'
                                               '\n'
                                               '1. **文档与台账同步**：按 `AGENTS.md`/`CLAUDE.md`/runbook 同步台账，记未完 owner 并合入目标分支。\n'
                                               '2. **已授权结案与回执**：按已授权的领域技能结案（外部发送仍遵循当前授权）；当尚有已授权的结案/通知/回收（且无在途 worker 待唤醒），路由 `closeout-and-sync`（`gate=auto`）推 `,1`。\n'
                                               '3. **协作资源回收**：`worker-release` 至 `worker-list --terminal-state reclaimable` 清零，按工作区生命周期脚本清理 `session-owned`/已落地分支，保留 `shared`/归属不明文件。\n'
                                               '4. **最终报告与退出**：前三项清零交精简最终整体报告附**第一性原理收口判读**（禁以「本轮未引入补丁」替代，须跳出本轮改动反问上下游子系统有无近 30 天反复修补、语义过载或可整块退役旧机制）：无上述债务输出 `<!-- pilot: {"scene": "NONE"} -->`；若有明确范式债务，列债务以 `plan-and-orchestrate`（`gate=pause`）给根治项。`,loop` 余波附 `"loop":"next"`，清零/末波 `"scene":"NONE","loop":"done"`。\n'
                                               '\n'
                                               '## 回复示例\n'
                                               '\n'
                                               '- **,1（主推）**：`同步台账、结案回执、回收 worker/工作区并交报告（附收口判读）`'}},
 'deliver_content': {'merge_dev_e2e': {'binding': '   - **`merge_dev_e2e`**：主推「合入 main → 发 dev → 定向 E2E」；部署后默认执行受影响链路的定向 dev E2E（无需或当前环境不具备执行条件时跳过）。',
                                      'guidance': '   - 跳过已完成步；无 E2E 条件说明风险转 `closeout-and-sync`，句末带「有问题按最简架构修复，完成后汇报验证证据并转入收尾同步」。',
                                      'alternatives': '   - 含 E2E 时 `,2` 先合入发 dev 暂缓 E2E；只剩 E2E 时跳过并查文档。',
                                      'examples': '- **,1（主推）**：`合入 main 并发 dev 并跑定向 E2E；有问题按最简架构修复，完成后汇报验证证据并转入收尾同步`\n'
                                                  '- **,2（备选）**：`先合入 main 并发 dev 核验部署，暂缓 E2E`',
                                      'fallback': '合入 main 并发 dev，然后执行相关链路的定向 E2E 测试；过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步',
                                      'completion': '已完成 main 合入、dev 发布及定向 E2E（或无需/无条件执行 E2E 并说明原因）'},
                     'merge_dev_only': {'binding': '   - **`merge_dev_only`**：主推「合入 main → 发 dev 部署核验」，不生成 E2E 主推，跳过已完成步骤。',
                                        'guidance': '   - 未合入：`合入 main 并发 dev 部署核验（不跑 E2E）`；已合入：`发 dev 部署核验`；已发转收尾。句末带「有问题按最简架构修复，完成后汇报验证证据并转入收尾同步」。',
                                        'alternatives': '   - 合入+发 dev 时 `,2` 先合入 main；仅发 dev 时 `,2` 查文档。',
                                        'examples': '- **,1（主推）**：`合入 main 并发 dev 部署核验（不跑 E2E）；有问题按最简架构修复，完成后汇报验证证据并转入收尾同步`\n'
                                                    '- **,2（备选）**：`先合入 main，部署核验后再继续`',
                                        'fallback': '合入 main 并发 dev 完成部署核验（不执行 E2E）；过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步',
                                        'completion': '已经完成 main 合入、dev 发布及部署核验（不执行 E2E）'},
                     'local_verify_only': {'binding': '   - **`local_verify_only`**：不发 `dev`、不跑 E2E；主推「合入 main → 本地实跑验收 → 收尾」，跳过已完成步骤。',
                                           'guidance': '   - 未合入：`合入 main 并本地实跑验收（不发 dev/E2E）`；已合入则补本地实跑转收尾。句末带「有问题按最简架构修复，完成后汇报验证证据并转入收尾同步」。',
                                           'alternatives': '   - `,2` 核查本任务文档是否已按最新代码更新。',
                                           'examples': '- **,1（主推）**：`合入 main 并本地实跑验收（不发 dev/E2E）；有问题按最简架构修复，完成后汇报验证证据并转入收尾同步`\n'
                                                       '- **,2（备选）**：`整体核查本任务文档是否已更新`',
                                           'fallback': '合入 main 并完成本地实跑验收（不发布 dev、不执行 E2E）；过程中若发现问题遵循最简架构设计进行修复，完成后汇报验证证据并转入收尾同步',
                                           'completion': '已经完成 main 合入与本地实跑验收（不发布 dev、不执行 E2E）'}}}
