# AiCoder

AI 结对编程命令行工具：Python 后端、TypeScript 终端界面，另有一个 Java 任务服务。支持自然语言对话来浏览、理解和修改代码库。

这个仓库重点回答一个问题：**它说做完了，能不能信。** 每次改文件都会触发验证，验证结果绑定到被检查的那一版文件；模型说“完成”不算数，一个独立的判定器看证据；进程中途被杀掉也能接着做，且不覆盖用户在这期间改过的文件。设计见 [docs/architecture.md](docs/architecture.md)，每一条能力对应的代码、测试和演示见 [docs/resume-evidence.md](docs/resume-evidence.md)。

## 快速开始（Windows，约 5 分钟）

不需要 API Key 就能装好、跑通演示和全部测试。以下命令在 Windows 11 上从干净目录验证过（[docs/stages/W8.md](docs/stages/W8.md)）；其他平台把 `.venv\Scripts\python.exe` 换成 `.venv/bin/python`。

```powershell
git clone https://github.com/20212661/AiCoder.git
cd AiCoder

# 1. 虚拟环境与安装
python -m venv .venv                       # Python 3.10+，验证时是 3.12.10
.venv\Scripts\python.exe -m pip install -e ".[dev]"
$env:PYTHONUTF8 = "1"                      # Windows 控制台默认不是 UTF-8；验证时设了它

# 2. 30 秒的演示：进程写入后被杀掉，用户改了同一个文件，接续时发现冲突并保留用户内容
.venv\Scripts\python.exe demos\run_demo.py 3

# 3. 全部测试（后端：开发机热缓存 16～19 分钟，全新环境第一次约 42 分钟；TUI 和 Java 另计）
.venv\Scripts\python.exe -m pytest -q -rs aicoder/tests
cd aicoder-tui; npm ci; npm run typecheck; npm test; npm run build; cd ..
mvn -B -f aicoder-server/pom.xml test      # 需要 JDK 17+
```

### 三段演示

| 命令 | 看什么 | 需要 |
|---|---|---|
| `python demos\run_demo.py 1` | 订单查询从需求到验收：外部判定器五条需求全过 | JDK，首次联网 |
| `python demos\run_demo.py 2` | 模型过早说“完成”：必需检查失败 → 修复 → 通过 | JDK，首次联网 |
| `python demos\run_demo.py 3` | 写入后中断，恢复时发现用户更改：报告冲突、不覆盖 | 只要 Python 和 Git |
| `python demos\run_demo.py 4` | 负面案例：自称完成却不修——`failed`，不提交 | JDK，首次联网 |

每段都从一个干净的样例出发，逐条核对预期并留下证据；`--rounds 2` 连续跑两轮。说明、分镜和每段的实际结果见 [demos/README.md](demos/README.md)。**演示里的模型是脚本**（答案来自文件，不联网），它证明的是运行时的行为，不是模型的能力。

## 架构概览

```
AiCoder/
├── aicoder/              # Python 后端
│   ├── main.py           # CLI 入口（config / trace / tasks / exec / benchmark）
│   ├── agent_runtime.py  # AgentRuntime — 用户对话的唯一执行入口
│   ├── graph/            # LangGraph 图：节点、状态、边
│   ├── harness/          # 完成判定、预算、运行结果、进度
│   ├── verification/     # 验证：按子项目规划、不经 Shell 执行、结构化失败
│   ├── recovery/         # 操作日志、检查点、恢复计划、任务列表
│   ├── tools/            # 13 个工具 + 权限 + 执行器
│   ├── context/          # 上下文打包与压缩
│   ├── events/           # 事件存储与回放
│   ├── benchmark/        # 40 题的评测、判定器自测、A/B 实验
│   ├── exec_runner.py    # aicoder exec（非交互）
│   ├── scripted.py       # 脚本模型（不需要密钥）
│   └── tests/            # 后端测试
├── aicoder-tui/          # TypeScript TUI（official-ink 运行时，JSON-RPC 2.0 / stdio）
├── aicoder-server/       # Java 任务服务（Spring Boot + H2）：提交、订阅、取消 exec 任务
├── demos/                # 三段演示与一个负面案例
├── examples/             # 订单样例（Spring Boot）与它的外部判定器
└── docs/                 # 架构、协议、评测、阶段计划与证据
```

后端只有一条主链：`AgentRuntime.run_turn()` → LangGraph 图 → 完成判定器。交互式 CLI、TUI、`aicoder exec`、评测和 Java 任务服务走的都是它。详见 [docs/architecture.md](docs/architecture.md)。

## 配置真实模型

演示和测试不需要密钥。要用真实模型：

```powershell
aicoder config init                        # 生成 ~/.aicoder/settings.json 模板
# 在 settings.json 的 env 里填 DEEPSEEK_API_KEY，或用环境变量：
$env:DEEPSEEK_API_KEY = "sk-..."           # PowerShell；macOS / Linux 用 export

aicoder                                    # 交互模式
aicoder --message "explain this codebase"  # 单条消息
aicoder --list-sessions / --resume <id>    # 历史会话
aicoder exec --json --approve edit "…"     # 给程序读的结果：一行一个 JSON 事件，退出码跟随状态
```

模型名按供应方前缀找对应的 `*_API_KEY`（`deepseek/`、`openai/`、`anthropic/`、`gemini/` 等）。没有密钥时 `aicoder exec` 直接说明并返回 2，不会逐题报失败。

**默认型号是 `deepseek/deepseek-flash`。** 别名 `machao-flash` 指向它，`machao-pro` 指向 `deepseek/deepseek-v4-pro`（单价更高）。旧型号 `deepseek-chat`、`deepseek-reasoner` 已在 2026-07-24 停用：如果你的 `~/.aicoder/settings.json` 是以前生成的，请把里面的 `default_model` 改过来，已有的配置文件不会自动更新。没登记的型号名按默认的 Token 上限处理（输入 131072、输出 8192）。

**真实模型只做过小规模评测**（`deepseek/deepseek-flash`，简单题 8 / 8 通过，难题三轮 23 / 24 通过、误报 1 / 18；都是几个文件的小项目，不能当成功率），A/B 实验（计划里的 H18）没有运行，见 [docs/evaluation.md](docs/evaluation.md)。更早的一次冒烟里，用 `deepseek/deepseek-flash` 做过一次真实调用（模型正常返回；共 4 次模型调用、3 次工具调用，没有改动任何文件）。第一次在 TUI 里用真实模型时暴露并修掉了四个问题（子进程继承后端的标准输入会挂住、界面在运行结束后卡在 streaming、审批提示不写明命令、闲聊被当成改代码任务），见 CHANGELOG 的 Fixed 和 Changed。之后又在 TUI 里用同一句问候复核过几次：模型只回答、不改代码，运行以“已回答”结束。

## 启动 TUI

```powershell
cd aicoder-tui
npm ci
npm run dev        # 或 npm run build 后 npm run start
```

TUI 启动 `python -m aicoder --serve` 作为后端子进程，需要 `python` 在 PATH 上能找到装好 aicoder 的环境（先激活虚拟环境，或在仓库根目录运行 `start-tui.bat`）。协议见 [docs/rpc-protocol.md](docs/rpc-protocol.md)。

界面按 Claude Code 的习惯排版。刚打开是一个欢迎框和输入框；对话里你的话以 `>` 开头并加粗，工具调用是一个 `⏺` 行——`edit_file` 把改动按行显示成红删绿增，`write_file` 显示新文件的头几行，结果摘在 `⎿` 下；模型在工作时有一行转轮和计时；一次运行的结果收成三行（结局和原因、改了什么和检查结果、用量），只是回答、没有改动的运行不显示这三行。屏幕上只有输入框带边框，贴在窗口底部；`shift+tab` 在 ACT、PLAN、SNIFF 之间轮换；需要确认的问题以编号选项出现在输入框上方。

下面的图是 `aicoder-tui/scripts/snapshot-tui.tsx` 把界面渲染成的文本（不是终端截图）。这个脚本在 `aicoder-tui/` 下运行，不需要终端，也不需要密钥。

![一次改动做完](docs/images/tui-finished.png)

![运行中](docs/images/tui-running.png)

![等待确认](docs/images/tui-approval.png)

![刚打开](docs/images/tui-empty.png)

**交互式 CLI 和 TUI 都需要先配置 API Key**：没有密钥时后端在启动检查处直接退出（`Error: 未设置 API Key！`，退出码 1），TUI 等不到后端。不需要密钥能用的是上一节的三段演示、`aicoder exec --script`、`aicoder tasks` / `trace`、评测的无密钥命令和全部测试。

## Java 任务服务（可选）

```powershell
mvn -B -f aicoder-server/pom.xml test                      # 38 个测试，不需要密钥
mvn -B -f aicoder-server/pom.xml -DskipTests package
java -jar aicoder-server\target\aicoder-server-0.1.0.jar --aicoder.server.registry=aicoder-server\workspaces.example.json
```

一个单机的 Spring Boot 服务，替本机客户端提交、订阅、取消 `aicoder exec` 任务。只监听 `127.0.0.1`，只接受登记列表里的本地样例目录。规则、接口和已知限制见 [docs/task-service.md](docs/task-service.md)。

## 运行模式

| 模式 | 命令 | 工具范围 | Shell 策略 |
|------|------|----------|-----------|
| **Sniff**（嗅探） | `/sniff` | 只读探索 | 仅检查命令 |
| **Plan**（规划） | `/plan` | 只读探索 | 仅检查命令 |
| **Act**（执行） | `/act` | 全部工具 | 安全命令自动放行 |

- **Sniff**：只读调查，输出嗅探报告，不编辑文件。**Plan**：只读规划，输出结构化方案，不编辑文件。**Act**：可以编辑、写入、运行命令；安全命令自动放行，其余需要审批。act 模式的任务默认要求产生修改：模型只回答却没有改动时，会收到一次提醒——请求确实需要改代码就改，不需要（提问、闲聊）就简短回答并以 `NO_CHANGE_NEEDED` 结尾，这次运行按“已回答”结束。`aicoder exec` 这类无人值守的运行没有人盯着，仍然“没有改动就不算成功”。
- 内置工具：`read_file` / `search_files` / `list_files` / `list_code_defs` / `find_symbol` / `find_references` / `find_definition` / `find_importers` / `update_plan` + `run_shell` / `edit_file` / `write_file` + `spawn_agent`（并行只读子任务，act 模式）。
- **MCP 工具服务器**：在 `~/.aicoder/mcp.json` 或 `<项目>/.aicoder/mcp.json` 配置 stdio MCP server，工具以 `mcp__<server>__<工具名>` 注册，仅 ACT 模式可见且每次调用需审批。
- 编辑文件后，验证规划器按改动文件所属的子项目推导检查（ruff / mypy / tsc / pytest / Maven），失败的结构化摘要回流给模型修复。
- `--edit-format`（`whole` / `diff` / `ask` / `architect`）只影响系统提示词风格，不决定运行时路径。

## 权限与审批

- 安全命令（工作区内的 `ls`、`git status`、`cat` 等）自动放行；文件编辑需要审批；危险命令（`rm -rf /`、`mkfs` 等）绝对禁止。
- `--yolo` 或 `--auto-approve` 可跳过审批（危险命令仍禁止）。`aicoder exec` 的权限只由命令行 `--approve ask|edit|yolo` 决定，用户保存的设置只提供防护项。
- 验证命令默认只自动放行 Python 语法检查；`tsc`、`pytest`、`mvn` 需要更高的授权档（`--approve edit` 覆盖它们）。未获授权的检查如实记为 `not_authorized`，不算通过。
- 沙箱（`settings.json` 的 `sandbox` 段，默认关闭）：Shell 子进程的内存 / 进程数 / CPU 时间上限和写路径白名单告警；`filesystem: true` 在 Linux / macOS 启用文件系统沙箱，**Windows 不支持**。

详见 [permission-matrix.md](aicoder/docs/permission-matrix.md)。

## 测试

| 命令 | 内容 | 耗时（本机） |
|---|---|---|
| `.venv\Scripts\python.exe -m pytest -q -rs aicoder/tests` | 后端全量（2298 个）。需要真实工具链的用例默认跳过，`$env:AICODER_REAL_TOOLS = "1"` 后才跑 | 热缓存 16～19 分钟；全新环境第一次约 42 分钟 |
| `aicoder-tui`：`npm run typecheck`、`npm test`、`npm run build` | TUI 类型检查、单元测试（107 个）、构建 | 约 1 分钟 |
| `mvn -B -f aicoder-server/pom.xml test` | Java 任务服务（38 个：假 Worker、真实的 Python 子进程、被强杀再重启的真实服务进程） | 约 3 分钟 |
| `.venv\Scripts\python.exe -m aicoder benchmark --selftest` | 判定器自测：40 题，初始状态和 66 个坏样本必须被拒，参考解必须被接受 | 1.5～3 分钟 |
| `… benchmark --script --jobs 4 --expect pass` / `… --script --claim --jobs 4 --expect fail` | 脚本模型的两遍回归：参考解 40/40 通过，自称完成 0/40 通过 | 各约 2 分钟 |
| `python demos\run_demo.py all --rounds 2` | 三段演示各两轮 | 约 6 分钟 |

CI（[.github/workflows/ci.yml](.github/workflows/ci.yml)）在后端任务里跑 lint、pytest 和评测的三条无密钥命令，在另外的任务里跑 TUI 与 Java 测试；工作流里没有任何密钥。

## 已验证的环境

2026-12-22 在 Windows 11（10.0.26300，x64）上从干净目录验证，新建虚拟环境安装：

| 组件 | 版本 |
|---|---|
| Python / pip | 3.12.10 / 25.0.1 |
| litellm · langgraph · langgraph-checkpoint-sqlite | 1.114.2 · 1.3.5 · 3.2.0 |
| pydantic · GitPython · pytest · ruff | 2.14.4 · 3.2.1 · 9.2.0 · 0.17.8 |
| Node · npm · TypeScript | v26.12.1 · 11.20.0 · 5.9.3 |
| JDK（Temurin）· Maven Wrapper | 21.0.13.1 · 3.9.16（样例自带） |
| Spring Boot · H2（任务服务） | 3.5.16 · 2.3.232 |
| Git | 2.56.1 |

`pyproject.toml` 只写了版本下限；上表是这次安装解析到的版本，完整列表在 [docs/stages/evidence/W8/pip-freeze.txt](docs/stages/evidence/W8/pip-freeze.txt)。要得到同一套版本，安装时加 `-c` 指向这个文件（去掉第一段里 `aicoder` 那一行）。

**后端在 Windows 11 和 Ubuntu 24.04 上验证过。** 后端全量在这两个系统上都通过（2026-12-24；第一次在 Linux 上跑时发现的 9 个失败已修，见 [docs/stages/W8.md](docs/stages/W8.md)）。CI 配置在 GitHub 的 Ubuntu 上运行后端和 TUI 的检查。TUI 界面、Java 任务服务和四段演示只在 Windows 上运行过；macOS 没有验证过。

## 发布范围与已知限制

**范围内**：Python 后端与 CLI（含 `aicoder exec`、脚本模型、评测的判定器自测与无密钥回归）、TUI、Java 任务服务（单机、只接受登记的本地样例）。

**明确排除**：

- **真实模型的 A/B 实验**（计划里的 H18）：没有运行，没有任何提升数字；真实模型的评测只有四轮、共 32 次。文档里出现的 32/32、0/32 都是脚本模型的回归，不是模型成绩。
- **真实模型的运行**：只有 `aicoder exec` 做过小规模评测（见上文），交互式 CLI 和 TUI 在真实模型下的完整使用没有验证。
- **Linux / macOS**：见上。
- PyPI 上的 `aicoder` 包由打 tag 触发发布，可能落后于本仓库；本页的验证针对源码安装。

**其他限制**：

- 只支持 litellm 兼容的模型 provider。
- Shell 命令改了什么靠 Git 前后对比看出来：不在 Git 仓库里的工作区，Shell 写的文件看不见，这类运行以 `unverified` 结束。在仓库里，被忽略的文件和工作区外的影响同样看不见：运行可以是 `succeeded`，但会注明这部分未核实。
- 验证规划器按“同名测试”找测试文件（`x.py` 找 `tests/test_x.py`）；不按这个约定命名的项目，声明的 `test_subset` 没有可跑的测试，会如实报 `evidence_missing`。
- 只支持 Python、Node 项目和单模块 Maven；Gradle、多模块 Maven、仓库自定义脚本不在范围内。
- 中断恢复只覆盖本机、单工作区、单写入者；任意外部操作（Shell、网络）不保证恰好执行一次——无法核实的不重跑，逐条确认。
- `trace` 的 Token 指标依赖 provider 是否上报 usage（未上报时为估算值）。
- 交互式 `--message` 的退出码恒为 0（`aicoder exec` 的才跟随状态）。

## 文档

- [架构](docs/architecture.md) — 组成、一次运行、判定、验证、恢复
- [演示](demos/README.md) — 三段演示与负面案例：输入、预期、重置、结果、录屏分镜
- [简历证据表](docs/resume-evidence.md) — 每条技术陈述对应的代码、测试、演示和局限
- [`aicoder exec` 协议](docs/exec-protocol.md) — 事件流、退出码、停止文件
- [任务服务](docs/task-service.md) — `aicoder-server/` 的规则、接口与已知限制
- [评测](docs/evaluation.md) — 题库、判定器、指标口径、已有的结果与未运行的部分
- [RPC 协议](docs/rpc-protocol.md) — 前后端 JSON-RPC 2.0 通信协议
- [权限矩阵](aicoder/docs/permission-matrix.md) — 工具权限和审批规则
- [运行时统一设计](aicoder/docs/runtime-unification.md) — LangGraph 主链架构
- [开发计划与各阶段验收](docs/harness-roadmap.md) — 八周计划和每阶段的验收记录、证据

## 许可证

Apache-2.0
