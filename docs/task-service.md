# 任务服务（`aicoder-server`）

W7 / H19–H20。一个单机的 Spring Boot 服务，替本机客户端提交、订阅、取消
[`aicoder exec`](exec-protocol.md) 任务，并解释进程为什么这样结束。代码在
[`aicoder-server/`](../aicoder-server/README.md)；每一条规则都由它自己的测试检查，一半用假 Worker，
一半用真实的 Python 进程。

## 分工

**Java 管排队、进程和状态；Python 负责执行和验收。**

- 一个任务 = 一个 `aicoder exec --json` 子进程，工作区就是进程的当前目录。
- 请求里只有三样：登记的工作区**名称**、需求文本、幂等键。没有路径，没有命令——权限档位、脚本、
  必需检查、能不能改原有的测试、预算都在登记列表里，由这台机器的主人配置。
- **什么算成功只来自 Python 的有效终态。** 进程退出之后，整条流和退出码一起核对（字段固定、序号逐行加一、
  单条 `run_finished` 且在最后一行、退出码与状态对应），全部成立才采信。其余结局都是服务自己写的，并写明原因。

## 一个任务的状态

```
queued ──→ running ──→ succeeded | failed | blocked | unverified | budget_exhausted   （Python 的有效终态）
  │           │
  │           └──→ cancelling ──→ cancelled                                     （请求被接受）
  │           └──────────────→ interrupted                                     （没有可信终态）
  └──→ cancelled
```

| 终态 | 谁下的结论 | 原因码（`finishReason`） |
|---|---|---|
| `succeeded` `failed` `blocked` `unverified` `budget_exhausted` | Python（有效终态） | Python 的 `finish_reason`，例如 `checks_passed` |
| `cancelled` | 服务（取消被接受） | `cancelled_before_start`；Worker 自己停下时是 Python 的 `user_cancelled`；清理进程树后是 `cancelled_by_user` |
| `interrupted` | 服务 | `no_terminal_state`、`stream_contract_broken`、`exit_code_mismatch`、`service_restarted`、`service_stopping`、`service_error` |
| `failed` | 服务（特例） | `usage_error`（退出码 2、没有任何事件：什么都没跑，例如没有密钥）、`worker_launch_failed` |

任务行带版本号，每次状态变化加一；所有迁移都是 `UPDATE … WHERE status = ? AND version = ?`，并且永远
匹配不到已经是终态的行。**终态只会到达一次，不会被后来的任何东西覆盖。**

## 四个接口

| 接口 | 做什么 | 状态码 |
|---|---|---|
| `POST /tasks` | 提交。`{"workspace": "divider-a", "goal": "…", "idempotencyKey": "…"}`（键也可以放在请求头 `Idempotency-Key`） | 201 新建；200 同键同内容的重放（带 `Idempotent-Replay: true`）；400 请求不合法或工作区未登记；409 同键不同内容（`idempotency_key_conflict`）或工作区已被占用（`workspace_busy`）；429 队列已满（`queue_full`） |
| `GET /tasks/{id}` | 查询：状态、原因、最后一条事件、退出码、采信的结果 | 200；404 |
| `GET /tasks/{id}/events` | SSE 订阅，凭序号续传：请求头 `Last-Event-ID` 或查询参数 `?after=N` | 200；404 |
| `POST /tasks/{id}/cancel` | 取消，**同步**：响应回来时进程已经不在了 | 200 已取消；202 还在停（超过等待上限）；404；409 已结束（`already_finished`） |
| `GET /health` | 启动好了没有、登记了哪些工作区（只有名称） | 200 |

查询返回的任务里有：`status`、`finishReason`、`version`、`runId`、`pythonTaskId`、`workerPid`、`exitCode`、
`eventCount`、`lastSeq`、`lastEventKind`、`lateEventsDropped`、`lastLateEvent`、`reason`、`result`（采信的
`RunResult`，没有就是 `null`）、`stderrTail`（Worker 日志的末尾）、三个时间。

SSE 的每一帧：`id` 是事件的 `seq`，`event` 是事件种类，`data` 是 Worker 写的那一行（原样）。
事件永远从库里按序号读出来发，从不从内存里转发，所以重连没有缺口也不会重复。任务到达终态并且事件
都发完之后，流由服务端结束。

## 规则

每一条后面是检查它的测试（`aicoder-server/src/test`）。

1. **一个幂等键只建一个任务。** `tasks.idempotency_key` 唯一；同键的请求在进程里一个一个处理，
   所以同时到达的十个里有一个 201、九个 200，而不是九个“队列已满”。同键不同内容是 409。
   ——`IdempotencyTest`、`RealWorkerTest.tenIdenticalRequestsStartOnePythonWorker`
2. **队列有界。** 同时运行的进程数 + 排队上限之外的任务明确拒绝（429），被拒绝的请求不留任何痕迹，
   同一个键稍后可以再提交。同一个工作区同时只能有一个未结束的任务（`workspace_slot` 唯一约束）。
   ——`IsolationCapacityTest`
3. **未登记的工作区不启动任何进程。** 名称里带路径分隔符、`..`、盘符的，一律当作未登记。
   ——`IsolationCapacityTest.anUnregisteredWorkspaceIsRefusedAndStartsNothing`
4. **终态只在进程退出之后写。** `run_finished` 那一行先暂存，进程退出后排空管道，再整条流核对；
   采信时终态和那条事件在同一个事务里写入。流有任何一处不合契约，就是 `interrupted / stream_contract_broken`，
   不从流里反推状态。`task_events` 对 `(run_id, seq)` 唯一，重复的序号插不进去。
   ——`EventStreamVerifierTest`、`InterruptedTest`
5. **取消一旦被接受，结局就定了。** `running → cancelling` 之后到达的任何 `run_finished` 只计数
   （`lateEventsDropped`），不入库、不改状态。排队中的任务取消后不会被领走。
   ——`CancelTest`
6. **取消先请求正常停止。** 写停止文件（[`--stop-file`](exec-protocol.md)），等一段宽限时间；
   没停就结束整棵进程树（先子孙后自己）。停止文件放在数据目录，不放进工作区，用完删掉。
   ——`CancelTest`、`RealWorkerTest.aCancelAsksTheWorkerToStopAndItStopsAtItsNextSafePoint`
7. **没有可信终态就是 `interrupted`，并且不自动重新提交。** 进程被杀、自己崩溃、流不合契约、
   退出码与终态对不上，都是。查询能看到最后一条事件（序号和种类）、退出码、原因。
   ——`InterruptedTest`、`RealWorkerTest`
8. **服务重启后，库里未结束的任务一律标 `interrupted / service_restarted`。** 上次启动的 Worker
   如果还活着（进程号和启动时刻都对得上），结束它。正常停止走另一条路：`interrupted / service_stopping`。
   ——`InterruptedTest.afterARestartWhatWasLeftIsInterruptedAndAnOrphanedWorkerIsEnded`、`ServiceRestartTest`
9. **`interrupted` 的意思是这个任务已经没有任何东西在运行。** 服务记下的进程号是它启动的那个进程。Windows 加虚拟环境
   解释器时它只是启动器，解释器和解释器启动的命令都是它的后代——本机实测，结束启动器时它们一起结束。
   服务不依赖这一点：Worker 运行期间记下它派生的全部进程，Worker 退出、管道排空之后，把还活着的一并结束并写进原因
   （没有启动器的解释器被结束时，它启动的命令会成为孤儿）。进程号只查一次：查两次的话，进程可能在两次之间自己退出，
   第二次就查不到——这曾把被杀 Worker 的任务记成 `service_error`（2026-12-23），现在已经走了的进程不算结束、也不报错。
   ——`ProcessesTest`（含 `aHandleToAProcessThatEndedAfterTheLookupIsHarmless`）、`RealWorkerTest.aWorkerKilledFromOutsideLeavesNoTerminalStateAndIsInterrupted`
10. **已经接受（201）的任务不会因为服务崩溃而消失。** 数据库每次提交立刻落盘（`WRITE_DELAY=0`）。
    ——`ServiceRestartTest`（崩溃前 0.2 秒创建的排队任务，重启后仍在）

## 已知限制

- **单实例。** 一个 H2 文件库，没有鉴权，只监听 `127.0.0.1`。多实例需要外部的锁和真正的消息队列，这里不做。
- **中断的任务不会自动接续。** 要继续，由人用 `aicoder exec --resume-task` 来做；服务没有暴露这条路径。
- **同一个工作区要排队，得等前一个任务结束再提交。** 按工作区排队没有做。
- **进程启动后的几毫秒是个窗口。** 任务行在创建时就落盘了，但进程号是启动之后才记的；服务若恰好在这之间
  崩溃，重启时那个进程没有记录可查，会成为孤儿（它会照常跑完或停在自己的预算上）。Worker 自己崩溃或被杀的
  情形由第 9 条覆盖。
- **Windows 上查询到的 `workerPid` 是启动器的进程号**（虚拟环境解释器）。结束它就结束了整个 Worker，这是本机
  实测的行为，不是服务做的。
- **没有任务列表接口。** 客户端记下自己的任务号。
- **断电不归这里管。** 第 10 条说的是进程崩溃；断电时的持久性取决于 H2 自己的写盘策略。
