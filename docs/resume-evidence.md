# 简历证据表

每一条可以写进简历的技术陈述，在这里都对应到**代码位置、自动化测试、演示位置和局限**。规则只有三条：没有证据的不写；没做完的不写成做完；没测得的数字不写。验收记录在 [stages/W8.md](stages/W8.md)，本阶段的原始证据在 [stages/evidence/W8/](stages/evidence/W8/)。

怎么复测一条主张：在仓库根目录、装好开发依赖的虚拟环境里，跑该行“测试”一列的用例；涉及真实工具链的用例要加 `AICODER_REAL_TOOLS=1`。演示一列的编号对应 [demos/](../demos/README.md)。

**全部演示和回归用的都是脚本模型**（答案来自文件，不联网）。它证明的是运行时的行为，不是模型的能力。真实模型在 W1～W8 改动之后只做过一次冒烟（`deepseek/deepseek-flash`，模型正常返回；4 次模型调用、3 次工具调用、没有改动文件）；之后做过四轮、共 32 次的小规模评测，数字和局限见 [evaluation.md](evaluation.md)。

## 1. 主张与证据

| 编号 | 可以写的说法 | 代码位置 | 自动化测试 | 演示 | 局限——不要写成 |
|---|---|---|---|---|---|
| C1 | 为编码代理设计了**绑定文件版本**的验证证据：工具单步上报结构化变更（相对路径、写前后 sha256），归并成运行级台账；只有真实变更触发验证；一条检查只对它看过的那一版文件有效 | `aicoder/tools/result.py`、`aicoder/tools/handlers/write_file_handler.py`、`aicoder/tools/handlers/edit_file_handler.py`、`aicoder/coders/touched_files.py`、`aicoder/verification/runner.py` | `aicoder/tests/test_change_effects.py::TestLedgerMerge::test_only_real_changes_are_counted`；`aicoder/tests/test_harness_e2e.py::TestW1_1_BrokenPythonInSpacedDirectory::test_syntax_check_really_fails_and_names_the_file`；`aicoder/tests/test_harness_e2e.py::TestW1_2_EachFileVersionGetsItsOwnResult::test_broken_version_fails_fixed_version_passes`；`aicoder/tests/test_verification_entry.py::TestDedupByFileVersion::test_new_version_never_inherits_the_old_result` | 演示 1：`verification_result` 里的四个文件摘要就是磁盘上的最终文件；演示 2：失败版 `db522457…` 与通过版 `06dbc3d1…` 是两个版本 | Shell 命令的变更靠 Git 前后对比看出来；不在 Git 仓库里的工作区看不见 Shell 写的文件 |
| C2 | 把验证收口为一个**不经 Shell 的执行入口**：每个检查带 argv、cwd、超时、必需与否；未授权、缺解释器、超时各记原因，没运行的检查不算通过 | `aicoder/verification/planner.py`、`aicoder/verification/runner.py`、`aicoder/verification/policy.py`、`aicoder/permission_service.py` | `aicoder/tests/test_verification_entry.py::TestRunnerUsesArgvWithoutShell::test_argv_and_cwd_are_passed_through_unchanged`；`aicoder/tests/test_verification_entry.py::TestRunnerRecordsWhyNothingRan::test_timeout_is_a_reason`；`aicoder/tests/test_verification_entry.py::TestRoundPassSemantics::test_a_check_that_did_not_run_is_never_a_pass` | 演示 1 的 `baseline_result`（写入前的基线）与收尾的 `project_tests` | 默认只自动放行 Python 语法检查；`tsc`、`pytest`、`mvn` 需要更高的授权档；逐次确认的流程没有做 |
| C3 | 用**完成判定器**决定一次运行能否交付：`RunResult` 带 status、finish_reason、改动文件的最终摘要、检查证据和用量；模型说“完成”不算数；每次尝试恰好一条终态 | `aicoder/harness/result.py`、`aicoder/harness/completion.py`、`aicoder/agent_app_runner.py` | `aicoder/tests/test_completion.py::test_decision_table`；`aicoder/tests/test_run_result.py::TestOneTerminalEventPerRun::test_normal_finalize`；`aicoder/tests/test_run_result.py::TestRunIsolation::test_two_runs_of_one_session_get_distinct_ids_and_fresh_state` | 演示 4：自称完成 → `failed / checks_failed` | act 模式的任务默认要求产生修改。有人盯着的运行里（TUI、交互式 CLI），模型被提醒后以 `NO_CHANGE_NEEDED` 说明请求不需要改动时按 `succeeded / answered` 结束；无人值守的运行（`exec`、评测）仍然“没有改动就不算成功”。判定的输入是检查结果，不理解自然语言的需求 |
| C4 | 实现**按子项目的验证与有界修复循环**：改动落在哪个子项目就在那里跑它自己的检查；失败带着测试名、位置、消息回流给模型；最多两轮修复，“同一错误、工作区没变”提前停；区分运行前已有的失败与环境缺失 | `aicoder/verification/project.py`、`aicoder/verification/planner.py`、`aicoder/verification/report.py`、`aicoder/harness/completion.py` | `aicoder/tests/test_repair_loop.py::TestW3_3_FirstPatchMissesThePageBoundary::test_both_runners_get_the_real_failure_and_repair_it`（需 `AICODER_REAL_TOOLS=1`）；`aicoder/tests/test_repair_loop.py::TestRepairJudge::test_the_same_failure_on_an_unchanged_workspace_stops_early`；`aicoder/tests/test_repair_loop.py::TestRepairLoopOnPytest::test_environment_missing_is_unverified_and_costs_no_repair_round`；`aicoder/tests/test_project_verification.py::TestPlannerPerProject::test_W3_1_python_at_root_and_one_typecheck_in_the_tui` | 演示 2（一次失败、一次修复、通过）；演示 4（不肯修就停） | 只用脚本模型验证过调度；Gradle、多模块 Maven、自定义脚本不支持 |
| C5 | 实现**运行预算与停滞检测**：模型调用、工具调用、修复轮、时间在消耗之前检查；重复的动作加结果且工作区没变才算停滞；Token 用量分为实测 / 估算 / 未知，缺数据不计为零 | `aicoder/harness/budget.py` | `aicoder/tests/test_run_budget.py::TestW4_1_EveryCapHolds::test_model_cap_2_while_the_model_keeps_requesting_calls`；`aicoder/tests/test_run_budget.py::TestW4_2_Stall::test_identical_rounds_get_a_notice_then_stop_the_run`；`aicoder/tests/test_run_budget.py::TestUsage::test_every_request_failing_is_unknown_never_a_real_zero` | 演示 2：`budget_updated` 事件逐项记录 | 默认数值（12 / 60 / 2 / 900 秒 / 3 轮）是经验值，没有调优实验 |
| C6 | 实现**上下文保护**：给用户目标、项目规范、未完成条件、最近失败和关键文件预留空间；旧的工具输出按相关性截短，调用与结果成对保留；每次裁剪记录裁了什么 | `aicoder/context/packer.py`、`aicoder/context/condense.py`、`aicoder/context/tool_trace_policy.py`、`aicoder/context/working_set.py` | `aicoder/tests/test_context_packer.py::TestProtectedCompaction::test_over_the_window_drops_oldest_rounds_whole`；`aicoder/tests/test_context_packer.py::TestBudgetOnHistoryView::test_tool_trace_tokens_trims_old_traces` | — | 没有对照实验，**不声明节省比例**；真实模型的 token 节省留给 H18 |
| C7 | 打通 **RPC 与 TUI 的运行进度**：`run/started`、`run/progress`、`verification/result`、`run/finished` 四个通知显示当前步骤、改动数、检查结果、预算和停止原因；按 run_id 与事件序号去重，`idle` 不代表结局 | `aicoder/rpc_io.py`、`aicoder-tui/src/rpc/protocol.ts`、`aicoder-tui/src/hooks/useBackend.ts`、`aicoder-tui/src/stores/runStore.ts`、`aicoder-tui/src/stores/runView.ts` | `aicoder/tests/test_rpc_e2e.py::TestRunNotificationsInProcess::test_three_outcomes_are_tellable_apart`；`aicoder/tests/test_rpc_e2e.py::TestRunProgressUnit::test_a_replayed_event_is_not_forwarded_twice`；`aicoder-tui/tests/runStore.test.ts`；`aicoder-tui/tests/runFixtures.test.ts` | W4 的面板回放：`aicoder-tui/scripts/replay-run.ts` | TUI 是单任务视图；`run/finished` 之后还有 `status/update`，不保证是流的最后一条 |
| C8 | 实现**工作区保护与中断恢复**：运行前记录三类未提交变更的摘要；每个有副作用的操作先写开始事件、再执行、再写结果和检查点；恢复时对每个操作判定四种事实之一，无法核实的**不执行、不覆盖**、报告冲突；普通消息不是批准 | `aicoder/workspace/baseline.py`、`aicoder/recovery/journal.py`、`aicoder/recovery/tasks.py`、`aicoder/recovery/checkpoint_guard.py`、`aicoder/agent_runtime.py` | `aicoder/tests/test_checkpoint_recovery.py::TestW5_2_EndedAfterTheWrite::test_the_write_had_landed_it_is_recorded_and_not_repeated`；`aicoder/tests/test_checkpoint_recovery.py::TestW5_4_TheUserEditedTheSameFile::test_conflict_reported_user_content_and_staging_kept`；`aicoder/tests/test_checkpoint_recovery.py::TestW5_5_ApprovalAndUnknownShell::test_a_plain_message_does_not_approve`；`aicoder/tests/test_workspace_baseline.py::TestShellDiffInARun::test_any_other_write_command_reports_the_diff_and_what_was_not_seen`；`aicoder/tests/test_task_commands.py::TestResumeTaskCommand::test_the_command_resumes_and_a_plain_message_does_not` | 演示 3 | 本机、单工作区、单写入者；任意外部操作不保证恰好执行一次（见取舍三）；不提供整轮丢弃 |
| C9 | 定义并实现**非交互执行协议** `aicoder exec --json`：标准输出一行一个事件、字段固定，退出码跟随状态，只有成功是 0；没有终态表示中断而不是失败；无人应答的审批以 `blocked / approval_unavailable` 结束；`--stop-file` 供无法发信号的调用方停止运行 | `aicoder/exec_runner.py`、`aicoder/exec_io.py` | `aicoder/tests/test_exec.py::TestExecContract::test_success_exits_zero_with_one_terminal_state`；`aicoder/tests/test_exec.py::TestExecContract::test_interrupted_process_has_no_terminal_state`；`aicoder/tests/test_exec.py::TestIO::test_unattended_run_is_blocked_and_says_why`；`aicoder/tests/test_exec.py::TestStopFile::test_the_file_ends_the_run_cancelled_at_the_next_safe_point` | 演示 3 的进程 1（退出码 137、无终态） | 交互式的 `--message` 退出码恒为 0，没有改 |
| C10 | 实现**脚本模型与无密钥回归**：答案来自文件，进程不加载模型供应商的模块（绕过模型对象的调用会响亮地失败）；32 题的参考解全部通过外部判定、“自称完成”全部不通过且没有一次自报成功；判定器自测覆盖 46 个坏样本 | `aicoder/scripted.py`、`aicoder/benchmark/selftest.py`、`aicoder/benchmark/runner.py`、`aicoder/benchmark/tasks_w6.py` | `aicoder/tests/test_exec.py::TestScriptedModel::test_a_scripted_exec_never_loads_the_provider`；`aicoder/tests/test_benchmark.py::TestCli::test_scripted_reference_passes_and_claim_fails_as_expected`；`aicoder/tests/test_benchmark.py::TestRunnerIsolation::test_two_tasks_on_same_named_files_at_the_same_time` | 全部演示 | 这些数字**不是模型结果**，只说明评测机器转得动 |
| C11 | 实现**评测指标与 A/B 实验框架**：任务通过率、误报完成率、修复成功率、成本与延迟都从逐条记录算出；分母为零记不适用；实验顺序由种子预先排定，先试跑估费再设上限，汇总可以从记录复算 | `aicoder/benchmark/metrics.py`、`aicoder/benchmark/experiment.py` | `aicoder/tests/test_benchmark.py::TestMetrics::test_zero_denominators_unknown_tokens_unknown_cost`；`aicoder/tests/test_experiment.py::TestRecompute::test_the_figures_of_a_complete_experiment`；`aicoder/tests/test_experiment.py::TestRun::test_without_a_key_nothing_runs_and_nothing_is_claimed` | — | **真实模型的 A/B 没有运行，没有任何提升数字**。简历里不能写“通过率提升 X%” |
| C12 | 实现**单机 Java 任务服务**：幂等键防重复提交、队列有界、SSE 按序号续传、取消先请求停止再清理进程树；成功只来自 Python 的有效终态，终态只写一次且不会被迟到的成功覆盖；服务重启后把未结束的任务标为中断并结束遗留进程 | `aicoder-server/src/main/java/com/aicoder/server/engine/EventStreamVerifier.java`、`aicoder-server/src/main/java/com/aicoder/server/engine/TaskRunner.java`、`aicoder-server/src/main/java/com/aicoder/server/engine/CancelService.java`、`aicoder-server/src/main/java/com/aicoder/server/worker/Processes.java`、`aicoder-server/src/main/resources/schema.sql` | `aicoder-server/src/test/java/com/aicoder/server/engine/IdempotencyTest.java`；`aicoder-server/src/test/java/com/aicoder/server/engine/SseResumeTest.java`；`aicoder-server/src/test/java/com/aicoder/server/engine/CancelTest.java`；`aicoder-server/src/test/java/com/aicoder/server/engine/ServiceRestartTest.java`；`aicoder-server/src/test/java/com/aicoder/server/engine/RealWorkerTest.java` | W7 的四个接口样例与 SSE 原文：`docs/stages/evidence/W7/` | 最小版：单实例、只监听 127.0.0.1、只接受登记的本地样例；中断的任务不自动接续；没有任务列表接口、鉴权、消息队列 |
| C13 | 交付**可复现的仓库**：从干净目录按 README 安装，新建虚拟环境跑完全部发布检查；三段演示各从干净样例连续复跑两轮 | `demos/run_demo.py`、`docs/stages/evidence/W8/w8_evidence.py` | `aicoder/tests/test_demos.py::TestDemo3InterruptedThenResumed::test_two_rounds_in_a_row_each_start_from_a_clean_sample`；`aicoder/tests/test_demos.py::TestTheOrderServiceDemos::test_each_passes_its_own_expectations`（需 `AICODER_REAL_TOOLS=1`） | `docs/stages/evidence/W8/` | 只在 Windows 11 上验证过；Linux / macOS 没有在本机跑过 |

## 2. 数字与出处

简历里出现的每个数字都能在仓库里找到原始记录。

| 数字 | 含义 | 出处 |
|---|---|---|
| 32 | 评测题数（20 道旧题 + 12 道新题，五类） | `aicoder benchmark --list`；`docs/stages/evidence/W6/cases/tasks.json` |
| 32 / 32、0 / 32 | 脚本模型下参考解通过判定器的题数、“自称完成”通过判定器的题数 | `docs/stages/evidence/W6/scripted_reference.json`、`docs/stages/evidence/W6/scripted_claim.json`；W8 复测见下表 |
| 46 | 判定器自测里必须被拒绝的坏样本数 | `docs/stages/evidence/W6/selftest.json` |
| 2 轮 | 修复循环的上限（`max_repairs`） | `aicoder/harness/completion.py` 的 `CompletionPolicy` |
| 5 条 | 订单样例的外部验收需求 | `examples/order-service-acceptance/README.md` |
| 4 个 / 12 个 | 工作区基线记录的 Git 变更种类数 / 评测新题数 | `aicoder/workspace/baseline.py`；`aicoder/benchmark/tasks_w6.py` |

W8 复测（2026-12-22，干净目录、新建虚拟环境，脚本模型）：

| 项目 | 结果 | 出处 |
|---|---|---|
| 后端测试（含真实工具链，`AICODER_REAL_TOOLS=1`） | 2276 passed，0 skipped，0 failed；全新环境第一次 42 分 28 秒 | `docs/stages/evidence/W8/steps/backend-pytest.txt` |
| TUI typecheck / test / build | 三项退出码均为 0；76 个测试通过 | `docs/stages/evidence/W8/steps/tui-*.txt` |
| Java 任务服务测试 | 37 个，0 失败，0 错误 | `docs/stages/evidence/W8/java-tests.json` |
| 评测：判定器自测 | 32 题、46 个坏样本：该拒的全拒，参考解全收 | `docs/stages/evidence/W8/steps/benchmark-selftest.txt` |
| 评测：参考解 / 自称完成（脚本模型） | 32/32 通过，误报完成 0/31，修复成功 3/3；自称完成 0/32 通过，没有一次自报成功 | `docs/stages/evidence/W8/steps/benchmark-reference.txt`、`benchmark-claim.txt` |
| 三段演示各两轮 + 负面案例 | 7 次运行、每条的核对全部成立 | `docs/stages/evidence/W8/demos/` |
| 干净目录里的脱敏扫描 | 发布内容 786 个文件与证据文件，无私有路径、无密钥 | `docs/stages/evidence/W8/steps/scan.result.json` |

第一次干净目录运行里 Java 测试的清理阶段出过错（Windows 上日志文件的句柄晚释放，`ServiceRestartTest.cleanUp` 删除失败），清理加了重试之后复测通过；第一次的输出保留在 `docs/stages/evidence/W8/steps/java-mvn-test.run-1.txt`。

验收之后（2026-12-22 晚～23 日）在 TUI 里用真实模型，修了四个问题（见 `docs/stages/W8.md` 的“本轮决定与遗留”），其中一处改了判定器语义（有人盯着的运行里，模型说明请求不需要改动时按 `succeeded / answered` 结束；无人值守的运行不变）。修后重跑：后端全量 2290 passed、0 skipped（`steps/backend-after-tui-fixes.txt`），TUI 91 个测试、typecheck、build 通过（`steps/tui-after-fixes-*.txt`），Java 38 个（`steps/java-after-tui-fixes.txt`）——Java 这次多出的一个用例盖住了 `Processes.killSurvivors` 里“进程在检查和结束之间自己退出”的竞态，它曾把被杀 Worker 的任务记成 `service_error`；同一轮还抓到测试里的 Worker 会读到 `~/.aicoder/settings.json` 里的真实密钥去调模型，现在测试一律指向一个不存在的配置文件。

2026-12-23～24 做了 TUI 外观改版的第二步（欢迎框、转轮和计时、改动的红绿显示、三行结果、`shift+tab`、输入框贴底），界面预览在 `docs/images/tui-*.png`（静态渲染，不是终端截图）。之后重跑：后端全量 2291 passed、0 skipped（`steps/backend-after-tui-restyle2.txt`），TUI 107 个测试、typecheck、build 通过（`steps/tui-after-restyle2-*.txt`），Java 38 个（`steps/java-after-tui-restyle2.txt`）。

2026-12-24 推送到 GitHub 后，CI 在 Ubuntu 上第一次跑后端全量，暴露 9 个只在 Linux 上出现的失败（其中三处是实际缺陷：没有 ripgrep 时搜索会搜到运行自己的事件日志、停滞检测因此失效；Linux 上 Shell 会话的 `cd` 不保留；Git 没有身份时自动提交失败而不写原因），已修复并补了用例。之后后端全量在 Ubuntu 24.04 上 2285 passed、0 failed，在 Windows 11 上 2298 passed、0 skipped（`steps/backend-ubuntu-after-ci-fix.txt`、`backend-windows-after-ci-fix.txt`）。推送后 CI 在 GitHub 的 Ubuntu 上四个任务全部通过（`steps/ci-second-run-after-fixes.txt`）。

**关于旧的 20/20**：仓库根目录的 `benchmark_report.json` 是 2026 年 9 月用真实模型跑旧题集得到的 20/20，Token 记为 0。它只代表那 20 道单文件小题在那一次的表现，不能与新题集比较，也不作为任何结论的依据。

## 3. 三个取舍

### 取舍一：为什么保留 LangGraph

**背景**　总计划要求“保留 Python、LangGraph、现有 RPC 与 TUI，避免同时重写入口”。

**它在这里实际负责什么**　图把“一次尝试”的每一条出口收拢到一处：`aicoder/graph/workflow.py` 里，模型停止、权限全拒、恢复策略要求停止、观察后到达上限——每一条离开工具循环的边都先经过 `judge`（完成判定器），再进只负责输出和存档的 `summarize`。接续中断的任务时，图从 `permission` 重入而不是从模型重入（`route_mode`），这是恢复“不重做、不跳过审批”的结构性保证。边全部写在一个 120 行的文件里，由 `aicoder/tests/test_graph_workflow.py` 逐条断言。

**没有用它的部分**　LangGraph 原生的 `interrupt()` 等审批被去掉了：等待审批的运行在重启后，下一条消息 `Command(resume=True)` 会直接放行，而接续的图里没有 coder。现在审批一律走提示（终端）或 `approval/request`（RPC），每次尝试一个 LangGraph 线程。检查点保留为可选（`AICODER_LANGGRAPH_CHECKPOINT=1`）。

**代价**　LangGraph 自己的步数上限与运行预算要协调——`recursion_limit_for(budget.model_calls_limit)` 让“停下来”永远由预算给出原因，而不是图自己悄悄截断。

**证据**　`aicoder/tests/test_graph_workflow.py::test_tools_present_routes_to_tools`；`aicoder/tests/test_checkpoint_recovery.py::TestW5_5_ApprovalAndUnknownShell::test_with_the_checkpoint_enabled_a_plain_message_approves_nothing`；`aicoder/tests/test_run_budget.py::TestW4_1_EveryCapHolds::test_a_bigger_budget_is_not_cut_by_the_graph_step_limit`。

### 取舍二：为什么旧的验证结果会失效

**一条检查说的是它看过的那些字节**　结果带 `files = {路径: sha256}`。文件之后再被改写——不管是模型、Shell 还是用户——那条“通过”描述的就是已经不存在的版本。所以判定器把它当作失效：退出前对“最后一次检查之后又变了的文件”重验，拿不到新证据就不是成功（`unverified`），必需检查在新版本上失败就是 `failed`。

**为什么不去信任上一次**　W2 之前没有退出前的重验：检查通过之后文件再被改坏（Shell、外部程序），运行照样报 `succeeded`。W3 之前 `.tsx` 的改动根本不触发检查，可以是零证据的 `succeeded`。按版本绑定之后，同一（检查，文件版本）不重跑、换了版本就重查，进程数既不多也不少。

**代价与边界**　多一次退出前的重验；Shell 改了什么靠 Git 前后对比：看得见的改动同样要通过检查，看不见的（被忽略的文件、工作区外）只在结果里注明未核实；Git 说不清范围时以 `unverified / unknown_change_scope` 结束，而不是去猜。

**证据**　`aicoder/tests/test_completion.py::test_check_passed_on_older_version_is_stale`；`aicoder/tests/test_completion.py::test_file_edited_after_its_check_is_stale`；`aicoder/tests/test_completion.py::TestW2_3_StaleEvidenceAndMissingEnvironment`（整组）；`aicoder/tests/test_verification_entry.py::TestVerifyNodeRefusalAndReuse::test_new_version_runs_again`。演示 2 里失败版与通过版是两个不同的 `OrderService.java` 摘要。

### 取舍三：为什么中断后不能保证任意外部操作恰好执行一次

**能保证的部分**　对工作区里的文件写入：日志里有操作开始前的内容摘要和要写入的内容摘要，崩溃之后读磁盘就能判定四种事实——没有发生（执行一次）、已落盘（补记，不重写）、已完成（不重做）、别的（停下来问）。这是靠“把事实写在可核对的地方”换来的，三个中断点各测过，重复追加为零。

**不能保证的部分**　任意外部操作——Shell 命令、网络请求、工作区之外的任何副作用——没有可以事后核对的事实：进程在“开始”和“结果”之间死掉，没有人知道它做没做。重跑可能做两次，跳过可能一次都没做。两种都是错，所以规则是：**无法核实的永不自动重跑，每一条单独确认；一条普通消息永远不是批准。**

**代价**　接续一次可能要回答几个问题；无人值守的 `exec` 里没有人回答，这些操作就被拒绝、运行以 `blocked` 或 `failed` 结束——这是有意的：宁可少做，不可做错。

**证据**　`aicoder/tests/test_checkpoint_recovery.py::TestW5_1_EndedBeforeTheWrite::test_nothing_happened_then_it_ran_once`；`aicoder/tests/test_checkpoint_recovery.py::TestW5_3_ResultStoredCheckpointStale::test_progress_is_completed_from_the_events`；`aicoder/tests/test_checkpoint_recovery.py::TestW5_5_ApprovalAndUnknownShell::test_an_unknown_shell_outcome_is_not_re_run_unless_confirmed`；演示 3。

**没有覆盖的**　故障注入只在五个命名的点上做过；断电、系统级的写入中断、多个写入者同时改一个文件都不在范围内。

## 负面案例

**模型自称完成、必需检查失败、之后不再修改**——可离线复现：`python demos/run_demo.py 4`，或 `aicoder benchmark --script --claim --expect fail`（32 题“自称完成”必须全部不通过）。

**触发条件**　act 模式的任务要求产生修改；模型说“完成”时必需检查 `project_tests` 失败（订单样例的 `subList` 没有截到末尾，四个用例抛 `IndexOutOfBoundsException`）；运行给出一轮修复提醒；模型的下一次回答没有带来任何文件变化。

**系统响应**　事件流里的顺序是 `verification_result failed`（带测试名、位置 `OrderService.java:47`、消息、当时检查的文件摘要）→ `recovery_decision retry`（Attempt 1/3）→ 下一次模型请求 → 没有改动 → 判定“必需检查再次失败，且上次提醒后工作区没有变化（同一错误、没有进展）”→ `failed / checks_failed`，退出码 1。`commit` 为空，HEAD 不变，工作区里留着首版补丁；`unmet` 列出未通过的检查。外部判定器 2/5：旧接口兼容和状态筛选通过，分页边界、跨页不重不漏、空结果三条失败。

**仍有的限制**

- 真实模型只有小规模数据（自报成功 26 次里误报 1 次，修复只触发 1 次），得不出稳定的比例——H18 的 A/B 实验没有运行。
- “没有进展”靠失败签名加工件区版本摘要判定；不稳定（flaky）的测试可能让它误判为“有进展”而多跑一轮，或误判为“无进展”而提前停。
- 修复上限 2 轮是经验值，没有调优依据。
- 判定器只看检查结果：如果任务声明的必需检查本身不完整，“通过”也只说明声明的那些检查过了。

**下一步验证**　配好密钥和费用上限后执行 `aicoder benchmark --ab ab_config.json`（36 个槽位，两组只差自动修复开关），得到真实模型的修复成功率和误报完成率；给题库加一道带不稳定测试的题，检验“无进展”的判定；用 `--require` 声明不同的必需检查，看判定的边界。

## 90 秒介绍

> AiCoder 是一个 AI 结对编程的命令行工具，Python 后端加 TypeScript 终端界面，另有一个 Java 的任务服务。我重点关注的是“它说做完了，能不能信”。
>
> 一次运行里，每次改文件都会触发验证，而验证结果绑定到被检查的那一版文件——文件之后再被改，旧的通过就作废。模型说“完成”不算数，一个独立的判定器看证据：必需检查在最终版本上全部通过才叫成功；检查失败就带着测试名和位置让模型修，最多两轮；环境缺东西记为“未验证”，不算失败也不算成功。
>
> 进程中途被杀掉也能接着做：每个有副作用的操作先写日志再执行。恢复时读日志和磁盘，能核实的补记、没发生的执行一次；不能核实的不执行、不覆盖，报告冲突。用户在它中断期间改过的文件会原样保留。
>
> 以上三点都有脚本模型下的可复现演示：仓库里 `python demos/run_demo.py` 不需要密钥。局限也说明白：真实模型只跑过 32 次小题，所以我只讲运行时的行为，不讲模型能力。

## 5 分钟深入讲解

1. **一次运行怎么走**（1 分钟）：`docs/architecture.md` 第 2 节的图。强调每条出口都经过判定器，终态只写一次。
2. **演示 2：过早结束**（1.5 分钟）：跑 `python demos/run_demo.py 2`。指出 `project_tests=['failed', 'passed']` 和两个不同的 `OrderService.java` 摘要；说明下一次模型请求为什么带着测试名和位置（`test_repair_loop.py` 读请求内容断言）。
3. **演示 4：负面案例**（1 分钟）：跑 `python demos/run_demo.py 4`。讲触发条件、系统响应、仍有的限制和下一步验证——按上面“负面案例”一节。
4. **演示 3：中断后恢复**（1 分钟）：跑 `python demos/run_demo.py 3`。读接续报告里的 `conflicts (1)` 那一行；讲取舍三。
5. **收尾**（0.5 分钟）：三件事没有做——真实模型的 A/B、Linux 上的验证、交互式 `--message` 的退出码。

## 不要写进简历的

- 任何“提升 / 提高 X%”——H18 没有运行。
- 把 32 次小题的结果（通过 31 次）说成真实模型的通过率或修复成功率——样本小，题目也小。
- 真实模型的 token 节省比例——没有对照实验。
- Java 任务的自动接续、任务列表接口、多实例、鉴权——没有做。
- 容器隔离、多租户——不在范围内。
- 把脚本模型的 32/32 写成模型的成绩。
