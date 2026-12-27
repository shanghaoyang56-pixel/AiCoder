# `aicoder exec`：非交互执行协议

W6 / H16。`aicoder exec` 用和交互式 CLI、TUI、评测相同的运行时跑**一个**任务，没有终端，结果给程序读。本文是调用方（脚本、评测、W7 的任务服务）需要遵守的全部约定；契约由 [aicoder/tests/test_exec.py](../aicoder/tests/test_exec.py) 在真实进程上检查。

## 命令

```
aicoder exec --json [--approve ask|edit|yolo] [--require CHECK]... [--budget NAME=VALUE]...
             [--script FILE] [--cwd DIR] [--model NAME] [--no-git] [--no-auto-commits] [--stop-file FILE]
             [--allow-test-changes]
             "<goal>"            开始一个新任务
aicoder exec --json ... --resume-task RUN_ID   接续一个中断的任务（RUN_ID 省略时取最近一个）
```

- 工作区是 `--cwd`，默认当前目录。进程自己持有工作目录，不改别人的。
- `exec` 的参数**从严解析**：不认识的选项、多出来的参数都是用法错误（退出码 2，标准输出为空）。别的子命令对不认识的参数从宽；`exec` 的调用方是程序，一个拼错的选项不能换来另一种输出。
- 运行改动了**原有的**测试时，即使检查全部通过也以 `unverified / tests_changed` 结束（退出码 4，不自动提交）；只新增测试不受影响。任务本来就要改测试时，加 `--allow-test-changes`（TUI 和命令行会话里是 `/allow-test-changes on`，任务服务里是登记列表的 `allow_test_changes`）。接续任务沿用原来那次的设置。
- 权限由命令行决定，不由 `~/.aicoder/approval_settings.json` 决定。那个文件只提供防护项（路径黑名单、命令白名单、危险命令拦截）。

| `--approve` | 含义 |
|---|---|
| `ask`（默认） | 需要确认的操作一律不批准 |
| `edit` | 文件写入和非危险的 Shell 命令自动批准（跑测试所需的检查命令属于这一档） |
| `yolo` | 安全策略没有直接拦下的一切 |

## 标准输出：每行一个 JSON

正常结束时，标准输出只有 JSON，一行一个，字段固定、顺序固定：

```json
{"schema_version": 1, "task_id": "task-83a0b4856cee", "run_id": "run-5a199ac0373d", "seq": 1, "kind": "run_started", "payload": {…}}
{"schema_version": 1, "task_id": "task-83a0b4856cee", "run_id": "run-5a199ac0373d", "seq": 2, "kind": "budget_updated", "payload": {…}}
…
{"schema_version": 1, "task_id": "task-83a0b4856cee", "run_id": "run-5a199ac0373d", "seq": 22, "kind": "run_finished", "payload": {"run_id": "run-5a199ac0373d", "status": "succeeded", "finish_reason": "checks_passed", …}}
```

| 字段 | 内容 |
|---|---|
| `schema_version` | 目前是 `1`。不认识的版本按不兼容处理。 |
| `task_id` | 这次运行所属的任务。只有 `run_started` / `run_finished` 的载荷里带它——`verification_result` 载荷里也有一个 `task_id`，那是**检查项**的名字（`syntax_check`），不是任务。 |
| `run_id` | 这一次尝试。整条流里不变。 |
| `seq` | 事件在会话日志里的序号，逐行加一。新会话从 1 开始；接续任务时接着上一次的号往下数。 |
| `kind` | 事件种类：`run_started`、`model_call`、`tool_call`、`tool_result`、`verification_result`、`budget_updated`、`run_finished` 等，与会话日志（`aicoder trace` 读的那些）一致。 |
| `payload` | 该事件的载荷，和会话日志里的相同。`run_finished` 的载荷是结构化结果 `RunResult`：`status`、`finish_reason`、`reason`、`changed_files`、`checks`、`unmet`、`rejected`、`usage`、`budget`…… |

每一行写完立即刷新。进程中途被杀，已经写出的一行不少。

**约定**

1. 第一行是 `run_started`。
2. 正常结束，最后一行是**唯一一条** `run_finished`。每次尝试恰好一条终态；运行时自己保证只写一次，`exec` 在运行没有留下终态时补写一条（例如运行开始前就失败），也不会写第二条。
3. **中断的进程可能没有终态。** 进程被杀、崩溃、落在故障点上，流里就没有 `run_finished`。这表示“中断”，**不是“失败”**：调用方不得据此推断状态，应当去看标准错误，或者用 `--resume-task` 接续。`aicoder.exec_io.read_exec_output()` 把这种情况标成 `interrupted`。
4. 接续任务（`--resume-task`）的流只包含接续的那次尝试。运行时会给被中断的那次补一条终态记录，它留在会话日志里，不进入这条流。

## 标准错误：日志

模型的思考、工具调用与结果、检查结果、需要授权的提示、用量，全部写到标准错误，纯文本。标准错误上不会出现事件行，标准输出上不会出现日志。JSON 一律是 ASCII 安全的（非 ASCII 字符转义），标准错误的编码是 UTF-8，与控制台代码页无关。

## 退出码

| 退出码 | 含义 |
|---:|---|
| 0 | `succeeded` |
| 1 | `failed` |
| 2 | 用法或配置错误：什么都没跑，没有事件，没有终态（参数不对、没有密钥、没有可接续的任务） |
| 3 | `blocked` |
| 4 | `unverified` |
| 5 | `budget_exhausted` |
| 6 | `cancelled` |

只有 `succeeded` 是 0。被外部终止的进程没有自己的退出码，由操作系统或外壳给出（故障点用 137）；`exec` 自己崩溃时同样是“没有终态”（退出码 1，标准错误里有堆栈）——调用方一律按“中断”处理，不从退出码反推状态。映射在 `aicoder.exec_io.EXIT_CODES`；状态与退出码的对应关系由契约测试逐项检查。

## 缺少授权

没有人可以回答确认，所以 `exec` 里的确认一律拒绝，并且如实记录：

- 观察结果写的是 “No approval: this run has nobody to ask.”，不是“用户拒绝”；
- 结果里 `rejected[].by` 是 `unattended`；
- 运行以 `blocked / approval_unavailable` 结束，退出码 3；未获批准的操作没有执行。

交互式运行里用户拒绝的仍然是 `blocked / key_operation_rejected`，两者在失败分类里分得开。

## 停止文件：`--stop-file FILE`

调用方请运行停止的办法。W7 的任务服务用它做到“先请求正常停止，超时再清理进程”：Java 没有可移植的办法给子进程发 SIGINT，Windows 上根本没有这种信号，一个文件是各平台都通的唯一通道。契约由 `TestStopFile` 在真实进程上检查。

- 文件不存在，运行照常。文件一旦出现，运行在**下一个安全点**结束——调用模型之前、执行工具之前、验证之前，绝不会在写入做到一半时。正在运行的 Shell 命令和验证检查（例如 `mvn test`）不必等它跑完，会连同它启动的进程一起立刻停掉。结局是 `cancelled / user_cancelled`，退出码 6，终态事件照常写在流的最后一行；已经做完的改动留在工作区。
- 工具执行途中不会被打断：一次很长的命令跑完才会停。要更早结束只能由调用方结束进程，那样流里没有终态（见上文约定 3）。
- 运行开始前文件就已经存在：运行在第一个安全点结束，一次模型调用、一个工具都不会发生。
- 路径必须在已存在的目录里，否则是用法错误（退出码 2）。文件放在工作区之外，用完由调用方删除。标准错误写一行 `stop requested (… exists): the run ends at its next safe point`。

```
aicoder exec --json --approve edit --stop-file /run/t_1a2b.stop "…"
```

任务服务怎么用它见 [task-service.md](task-service.md)。

## 脚本模式：`--script FILE`

不调模型，答案来自一个 JSON 文件（一轮一轮的 `{"text": …, "calls": [{"tool": …, "params": {…}}]}`），其余一切照常：工具、图、验证器、事件存储、完成判定器都是真实实现。不需要密钥，不联网，每次逐位相同。

- 走 Function Calling 路径，和默认的真实模型一样。
- 进程**不加载** `litellm`：守卫让 `import litellm` 直接报错（已加载时则让 `litellm.completion` 报错），任何绕过模型对象的调用路径都会让运行响亮地失败，而不是悄悄花钱。标准错误最后一行写明 `scripted run: no provider module was loaded`。
- 脚本用完之后再请求，模型回答 “(the script ended: no more turns)”，不带工具调用，运行按常规结束。
- Token 是估算值，费用未知。脚本运行的结果**不是模型结果**，评测里单独标注，不计入任何模型的成功率。

## 读结果

```python
from aicoder.exec_io import read_exec_output

stream = read_exec_output(process.stdout)
if stream.interrupted:
    …  # no terminal state: the process did not end normally
else:
    result = stream.result()          # RunResult
    status = stream.status            # succeeded / failed / blocked / …
stream.problems                       # anything that broke the contract
```

`read_exec_output` 不抛异常：不是 JSON 的行、字段不对的行、序号断了、`run_id` 变了、终态不止一条或不在最后一行，都列在 `problems` 里。

## 调用方要记住的

- 先看最后一行是不是 `run_finished`，再看它的 `status`；不要从退出码反推状态以外的信息。
- 退出码 2 表示什么都没跑；这时标准输出为空。
- `blocked / approval_unavailable` 说明这次任务需要的权限比命令行给的多；换 `--approve` 档位重跑，或者改由可以回答的人来跑。
- `unverified` 表示改动没有拿到完整证据（比如不在 Git 仓库里运行过 Shell 命令，范围未知），不是“失败”，也不能交付。
- 要请运行停止就写它的停止文件（`--stop-file`），等它自己以 `cancelled` 结束（退出码 6）。宽限时间过了才结束进程的，流里没有终态——这一次是被调用方结束的，不是 Python 报告的取消，由调用方自己记录并写明是怎么停的。
