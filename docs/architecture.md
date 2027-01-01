# 架构

这份文档说明 AiCoder 由哪些部分组成、一次运行怎么走、结果怎么判定、中断之后怎么恢复。每一节都指向实现它的代码和检查它的测试。
各阶段的验收记录在 [stages/](stages/harness-roadmap.md)；设计上的取舍和对应的证据在 [resume-evidence.md](resume-evidence.md)。

## 1. 组成

```mermaid
flowchart LR
    subgraph entries[入口]
        CLI["aicoder<br/>交互式 CLI"]
        EXEC["aicoder exec --json<br/>非交互，一行一个事件"]
        TUI["aicoder-tui<br/>TypeScript / Ink"]
        BENCH["aicoder benchmark<br/>评测"]
        SERVER["aicoder-server<br/>Spring Boot 任务服务"]
    end
    RPC["JsonRpcIO<br/>JSON-RPC 2.0 / stdio"]
    RT["AgentRuntime<br/>用户对话的唯一执行入口"]
    GRAPH["LangGraph 图<br/>model → permission → execute → verify → observe → judge"]
    subgraph parts[运行时的组成部分]
        TOOLS["tools/<br/>13 个工具 + 权限 + 执行器"]
        VERIFY["verification/<br/>规划、项目边界、执行"]
        RECOVERY["recovery/ + workspace/<br/>操作日志、检查点、基线"]
        HARNESS["harness/<br/>完成判定、预算、结果、进度"]
        CONTEXT["context/<br/>上下文打包与压缩"]
        EVENTS["events/<br/>事件存储与回放"]
    end
    LOG[(".aicoder/events/<br/><session>.jsonl")]
    TUI --> RPC
    CLI --> RT
    RPC --> RT
    EXEC --> RT
    BENCH -->|"每个任务一个子进程"| EXEC
    SERVER -->|"每个任务一个子进程"| EXEC
    RT --> GRAPH
    GRAPH --> parts
    parts --> LOG
```

| 目录 | 负责 | 入口 |
|---|---|---|
| `aicoder/agent_runtime.py`、`agent_app_runner.py` | `AgentRuntime.run_turn(spec)` 开始一次尝试，`resume_task()` 接续中断的任务；`AgentAppRunner` 负责一次尝试的全过程（标识、基线、日志、图、终态） | `aicoder/harness/result.py` |
| `aicoder/graph/` | 图的节点、状态与路由（`workflow.py` 是全部边） | — |
| `aicoder/harness/` | `completion.py` 完成判定器，`budget.py` 预算与停滞，`result.py` `RunResult`，`progress.py` 事件归类 | — |
| `aicoder/verification/` | `planner.py` 由改动文件推出检查，`project.py` 找到改动所属的子项目，`runner.py` 不经 Shell 执行，`report.py` 从 JUnit / 文本输出里提取失败 | — |
| `aicoder/tools/` | 工具规格、处理器、权限判定、执行器；`result.py` 里工具单步的 `effects` | — |
| `aicoder/recovery/`、`aicoder/workspace/` | `journal.py` 操作日志与恢复计划，`tasks.py` 列出工作区的任务，`baseline.py` 运行前工作区的三类未提交变更 | — |
| `aicoder/context/` | `packer.py` 统一组装模型输入，`condense.py` 压缩，`working_set.py` 最近读写 | — |
| `aicoder/events/` | 事件记录、JSONL 文件存储、回放 | `aicoder trace` |
| `aicoder/rpc_io.py`、`aicoder/exec_io.py` | 两种进程边界的输出：给 TUI 的 JSON-RPC，给程序的 JSON Lines | — |
| `aicoder/scripted.py` | 脚本模型：答案来自文件，进程不加载模型供应商的模块 | `--script` |
| `aicoder/benchmark/` | 题库（40 题）、判定器自测、每题一个进程的运行器、指标、A/B 实验 | `aicoder benchmark` |
| `aicoder-tui/` | `official-ink` 运行时、Zustand store、JSON-RPC 客户端、回放脚本 | [rpc-protocol.md](rpc-protocol.md) |
| `aicoder-server/` | Java 任务服务：排队、进程、状态与事件落库 | [task-service.md](task-service.md) |

**只有一条主链。** 交互式 CLI、TUI、`aicoder exec`、评测和 Java 任务服务都经过 `AgentRuntime` → LangGraph 这同一条路；它们之间的区别只在进程边界上——谁来提供模型、把结果写到哪里、有没有人回答审批。

## 2. 一次运行

```mermaid
flowchart TD
    S([run_turn]) --> PC["prepare_context<br/>系统消息、文件上下文"]
    PC -->|"新任务"| M["model<br/>调用模型（先预留预算）"]
    PC -->|"接续中断的任务<br/>resume_round"| P
    M -->|"有工具调用"| PT["parse_tool_calls"]
    M -->|"没有工具调用 / 到达上限"| J
    M -->|"回复被截断 / 只有参数残缺的调用"| O
    PT --> P["permission<br/>按模式与审批设置逐个判定"]
    P -->|"有获准的"| X["execute_tool<br/>先写 op_started，再执行，再写结果与检查点"]
    P -->|"全被拒绝"| J
    X --> V["verify<br/>轻量检查；模型说完成时跑项目测试"]
    V -->|"继续"| O["observe_tool_result"]
    V -->|"恢复策略要求停止"| J
    O -->|"继续"| M
    O -->|"预算或错误上限"| J
    J["judge<br/>evaluate_completion"] -->|"running"| M
    J -->|"终态"| Z["summarize<br/>输出、存档；满足三个前提才自动提交"]
    Z --> E([RunResult])
```

- **标识各有寿命**（`harness/result.py`）：`session_id` 是对话，`task_id` 是目标，`run_id` 是一次尝试，`tool_call_id` 是尝试里的一次调用。同一次对话里连续两个任务互不继承对方的变更、拒绝记录和预算。
- **检查分两档**（`verification/planner.py` 的 `stage`）：写入后跑轻量检查（语法等）；项目自带的测试套件只在模型说“完成”时跑一次，不在每次写入后都跑。要求测试的检查，会在本次运行第一次写入之前先跑一遍基线，用来区分“运行前就失败的用例”。
- **终态只写一次**，由 `AgentAppRunner.run_turn` 的 `finally` 保证；图里的 `phase` 只表示执行到哪一步，不承载结论。
- **自动提交的三个前提**（`harness/completion.py`、`coders/base_coder.py` 的 `auto_commit`）：运行成功、变更归属明确（没有范围未知的操作）、被改的文件在运行开始时没有未提交改动。只提交 agent 改过的文件，从不 `commit -a`。

## 3. 结果怎么判定

所有离开循环的边都先经过 `evaluate_completion`（`harness/completion.py`）——一个纯函数：输入这次运行的快照 `RunView`，输出 `running`（可以继续，附带给模型的一句话）或一个终态。

| 情形 | 结果 |
|---|---|
| 用户取消 | `cancelled` |
| 致命错误、工具错误达到上限 | `failed` |
| 模型还没说完成，某个预算先用完 | `budget_exhausted`（原因写明哪个维度） |
| 要求的改动有证据支持，必需检查在最终版本上全部通过 | `succeeded / checks_passed` |
| 只改动了文档（`.md`、`.rst`、`.txt`），没有可检查的内容 | `succeeded / documents_only`，原因写明未经检查 |
| 关键操作被拒绝且没有可行替代 | `blocked` |
| 必需检查失败，还有修复轮 | `running`（提醒模型去修） |
| 要求改动但还没有改动，还有提醒次数 | `running` |
| 缺少证据、证据失效、变更范围未知 | `unverified` |
| 改动的代码、配置或未知类型文件没有任何适用的必需检查（例如 `.go`、Maven 资源目录以外的 `.yaml`） | `unverified / no_applicable_check` |
| 检查通过，但运行改动了原有的测试（改断言、删测试、加 skip、改 `conftest.py` 等；只新增测试不算），且启动时没有 `--allow-test-changes` | `unverified / tests_changed` |
| 必需检查仍失败且超过修复上限，或“同一错误、工作区没变” | `failed / checks_failed` |
| 要求的改动始终没有发生 | `failed / requirement_unmet` |
| 被提醒后，模型以 `NO_CHANGE_NEEDED` 结尾说明请求不需要改动，且有人盯着（TUI、交互式 CLI） | `succeeded / answered` |

最后一行只在有人盯着的运行里成立：`aicoder exec`、评测和 Java 任务服务发起的运行没有人盯着，模型怎么说都仍是 `failed / requirement_unmet`——“自称完成却没有改动”在无人值守的运行里永远不会被算作成功。

判定只看证据，不看模型的说法（见 [resume-evidence.md 的取舍二](resume-evidence.md#取舍二为什么旧的验证结果会失效)）：

- 一条检查只对它实际看过的文件版本有效：结果里带 `files = {路径: sha256}`，文件之后再被改写，这条证据就不再作数，退出前会对“最后一次检查之后又变了的文件”重验。
- 相关测试和 Shell 命令用同一个 Python：项目自己的 `.venv` / `venv`，没有就用已激活的虚拟环境，再没有就用 AiCoder 自己的。项目的环境里没有 pytest 时，检查退回用 AiCoder 的。不经确认就自动执行的命令不使用工作区里的虚拟环境。
- 没有运行的检查不是通过：被拒绝、缺解释器、超时都各有原因码。
- Shell 命令可能改了任何东西：Git 看得见的变化记为真实效果，和其他改动一样要通过检查；都通过就可以是 `succeeded`，原因里注明被忽略的文件和工作区外的影响未核实（`unseen_commands`）。Git 说不清时——不在 Git 仓库、命令删了文件、提交或切换了分支、生成了嵌套仓库、改动超过扫描上限——保留“范围未知”标记，以 `unverified / unknown_change_scope` 结束。
- 环境问题不占修复轮：Maven、JDK、TypeScript 缺失时检查记为 `error`，结果是 `unverified / evidence_missing`，不会让模型去“修”一个代码改不了的问题。

## 4. 验证

```mermaid
flowchart LR
    F["改动的文件"] --> PR["project.find_project<br/>向上找最近的 pyproject / package.json /<br/>tsconfig / pom.xml，止于工作区根"]
    PR --> PL["planner.plan_verification_tasks<br/>每个项目一组检查：argv、cwd、timeout、required、files"]
    PL --> POL["policy<br/>这条命令在当前授权下能不能跑"]
    POL -->|"可以"| RU["runner.run_verification_tasks<br/>不经 Shell；超时；写日志到 .aicoder/checks/"]
    POL -->|"未授权 / 缺工具"| SK["skipped / error，带原因"]
    RU --> RES["VerificationResult<br/>status、files、failures、preexisting、signature"]
    SK --> RES
    RES --> J["完成判定器"]
```

- Maven 项目的 `pom.xml`，以及 `src/main/resources`、`src/test/resources` 下的文件（如 `application.yml`），和 `.java` 一样要通过 `mvn test`。例外是自有检查的文件（如 `.js`、`.py`），仍按自己的后缀检查。测试没有读到的配置项，`mvn test` 通过也证明不了它是对的。其他位置的配置文件仍没有适用的检查。
- 支持的项目：Python（根目录的 `pyproject.toml`）、当前的 TUI（Node 项目）、单模块 Maven。Gradle、多模块 Maven、仓库自定义脚本不在范围内。
- 一个工作区里有几个项目时，改动所在的那个项目的检查在它自己的目录里跑，别处的不跑：在仓库根同时改一个 `.py` 和一个 `.tsx`，得到根目录的一次语法检查和 `aicoder-tui/` 里的一次 typecheck，两个结果互不代言。
- 失败是结构化的：哪个测试、在哪一行、什么消息，外加一个用来识别“同一个失败”的签名。修复循环最多两轮，同一失败且工作区没变就提前停。
- 授权：默认只自动放行 Python 语法检查；`tsc`、`pytest`、`mvn` 需要更高的授权档（`--approve edit` / `yolo`，或交互模式里相应的设置）。未获授权时如实记为 `not_authorized`。

## 5. 预算与上下文

- **预算在消耗之前检查**（`harness/budget.py`）：模型调用、工具调用在发出前预留，修复轮由判定器发放，时间在安全点读取。默认 12 次模型调用、60 次工具调用、2 轮修复、900 秒、连续 3 轮无进展即停（第 2 轮提醒）。Token 用量标明 `measured` / `estimated` / `unknown`，缺数据不计为零。
- **停滞检测**：一轮的动作和结果与上一轮完全相同、且没有产生新的文件版本，才算重复。
- **上下文打包**（`context/packer.py`）：给用户目标、项目规范、未完成条件、最近失败和关键文件预留空间；旧的工具输出按相关性截短，调用与结果成对保留；每一次裁剪都记下裁了什么、为什么（`compaction_applied` 事件）。

## 6. 工作区与中断恢复

```mermaid
sequenceDiagram
    participant R as 运行时
    participant L as 事件日志 (.aicoder/events)
    participant D as 磁盘
    participant G as Git
    R->>G: 记录基线：已暂存 / 未暂存 / 未跟踪文件的摘要
    R->>L: run_started（带基线）
    loop 每个有副作用的操作
        R->>L: op_started {op_id, targets[{path, before, content}]}
        R->>D: 写入
        R->>L: tool_result {effects[{path, before, after}]}
        R->>L: run_checkpoint {last_event_seq, versions, budget_used}
    end
    Note over R,D: 进程在这里被终止：没有终态
    R->>L: （下一个进程）先给中断的那次补 run_finished failed / interrupted
    R->>D: 逐个核对：目标还是写前的内容？还是正要写入的内容？还是别的？
    R->>L: 新的尝试：已落盘的补记、没发生的执行一次、无法核实的跳过并报告冲突
```

恢复读的只有日志和磁盘（`recovery/journal.py`、`workspace/baseline.py`）。对每个中断时未完成的操作，事实只有四种，恢复据此决定、且不替用户多做任何事：

| 磁盘上 | 结论 | 恢复做什么 |
|---|---|---|
| 还是写之前的内容 | 没有发生 | 授权仍有效就执行一次 |
| 正是要写入的内容 | 已落盘 | 补记完成，不重写 |
| 结果已记下 | 已完成 | 不重做 |
| 既不是旧内容也不是目标内容 | 无法核实 | **不执行、不覆盖**，报告冲突 |

- 只有开始事件（等审批时进程结束）的操作会重新经过权限判定；一条普通消息永远不是批准，接续必须用 `/resume-task` 或 `aicoder exec --resume-task`。
- Shell 命令的结果永远无法核实，从不自动重跑，每条单独确认。
- 中断前已预留的预算算已用。
- 接续时只跳过并报告冲突，不提供“覆盖”选项；唯一未决的操作被跳过后，若没有其他可执行的操作，这次尝试直接以 `failed / requirement_unmet` 结束，由人决定下一步。

## 7. 非交互执行与评测

`aicoder exec --json`（`exec_runner.py`、`exec_io.py`，协议见 [exec-protocol.md](exec-protocol.md)）：

- 标准输出每行一个 JSON 事件，字段固定（`schema_version`、`task_id`、`run_id`、`seq`、`kind`、`payload`）；第一行 `run_started`，最后一行是唯一的 `run_finished`，载荷就是 `RunResult`。日志全在标准错误。
- 退出码跟随状态，只有 `succeeded` 是 0。**没有终态表示中断，不表示失败**——调用方不得据此推断状态。
- 没有人可以回答审批：需要确认的操作被拒绝并记为 `unattended`，运行以 `blocked / approval_unavailable` 结束。权限档位只由命令行 `--approve ask|edit|yolo` 决定。
- `--stop-file`：文件出现，运行在下一个安全点以 `cancelled` 结束——给无法发信号的调用方（Java）用。

评测（`benchmark/`，说明见 [evaluation.md](evaluation.md)）：一道题是一个 `aicoder exec --json` 子进程、一个工作目录、一个会话；结论来自三处互相独立的事实——进程最后一行、这次运行的事件、外部判定器去看工作区。脚本模型（`--script`）用参考解或“自称完成”的脚本回放，不需要密钥，结果单独标注，不计入任何模型的成功率。

## 8. 任务服务

[task-service.md](task-service.md) 写了全部规则。要点：Java 管排队、进程和状态，Python 负责执行和验收；请求里只有登记的工作区名称、需求文本和幂等键；**成功只来自 Python 的有效终态**（进程退出后整条流和退出码一起核对）；终态只在进程退出之后写，且到达一次之后不会被覆盖；没有可信终态就是 `interrupted`，不自动重新提交。

## 9. TUI

`aicoder-tui/` 是唯一的正式运行时（`official-ink`，基于 Ink）。它启动 `python -m aicoder --serve` 作为后端子进程，通过 JSON-RPC 2.0 通信（[rpc-protocol.md](rpc-protocol.md)）。运行的进度靠 `run/started`、`run/progress`、`verification/result`、`run/finished` 四个通知显示当前步骤、改动数、检查结果、预算和停止原因；TUI 按 `run_id` 和事件序号去重，`idle` 只表示空闲、不用来判断结局。审批交互原样保留。

屏幕上只有输入框一个边框；会话开始时另有一个欢迎框，第一句话之后消失。输入框贴在窗口底部：布局的最小高度等于终端的行数，对话和底部之间是弹性空白，所以对话再长也只是让终端滚动，不会被截掉。运行进度和结局是没有边框的三行，排在输入框上方（文字来自 `stores/runView.ts` 的纯函数，CLI、回放脚本和测试用的是同一份）；只是回答、没有改动的运行不显示这三行；需要确认的问题以编号选项出现在输入框上方；输入框下面一行灰字是 `/help for commands` 和当前的模式、模型、工作区；`shift+tab` 轮换模式。后端的通知怎么改动界面状态写在 `hooks/notifications.ts`（不依赖 React），后端打进对话的横幅和设置清单不显示，模型回给判定器提醒的那条回复也不显示（流式输出期间先暂存）。`scripts/replay-run.ts` 可以用一份事件日志回放面板，`scripts/snapshot-tui.tsx` 可以把界面渲染成文本。

## 10. 目录

```
AiCoder/
├── aicoder/                 Python 后端
│   ├── main.py              CLI（config / trace / tasks / exec / benchmark 子命令）
│   ├── agent_runtime.py     AgentRuntime
│   ├── agent_app_runner.py  一次尝试的全过程
│   ├── graph/               LangGraph 节点、状态、workflow（边）、checkpointer、interrupts
│   ├── harness/             completion / budget / result / progress
│   ├── verification/        planner / project / runner / report / policy / types
│   ├── recovery/            journal / tasks / engine / policy / checkpoint_guard
│   ├── workspace/           baseline
│   ├── tools/               spec、registry、executor、path_guard、handlers/、tools/
│   ├── runners/             CoT（文本工具调用）与 Function Calling 两条模型协议
│   ├── context/             packer / condense / working_set / history_view / tool_trace_policy
│   ├── events/              types / store / file_store / replay / serializer
│   ├── benchmark/           tasks / tasks_w6 / tasks_hard / tasks_real / runner / selftest / metrics / experiment
│   ├── rpc_io.py            JSON-RPC 服务（--serve）
│   ├── exec_runner.py       aicoder exec
│   ├── exec_io.py           事件流、退出码、读结果
│   ├── scripted.py          脚本模型
│   └── tests/               pytest
├── aicoder-tui/             TypeScript TUI
├── aicoder-server/          Java 任务服务（Spring Boot + H2）
├── demos/                   三段演示与一个负面案例
├── examples/                订单样例与它的外部判定器
└── docs/                    本文档、协议、评测、阶段计划与证据
```
