# aicoder-server

AiCoder W7 的任务服务：一个单机的 Spring Boot 应用，替本机客户端提交、订阅、取消
[`aicoder exec`](../docs/exec-protocol.md) 任务，并解释进程为什么这样结束。
规则、状态和已知限制见 [docs/task-service.md](../docs/task-service.md)；验收记录见
[docs/stages/W7.md](../docs/stages/W7.md)。

单机、单库（嵌入式 H2 文件）、一个有界执行池；每个任务一个 Python 子进程；只监听 `127.0.0.1`；
请求只能指向登记列表里的工作区名称。

## 环境

- JDK 17 或更高（验收时使用 Temurin 21.0.13.1）。依赖版本全部由 `spring-boot-starter-parent` 3.5.16 固定。
- Maven 3.9（验收时 3.9.16）。
- AiCoder 的开发环境：仓库根目录的 `.venv`。服务按这个顺序找解释器——设置 `aicoder.server.python`、
  环境变量 `AICODER_PYTHON`、代码根目录旁的 `.venv`、PATH 上的 `python`。
- 不需要模型密钥：样例都用脚本模型（`aicoder exec --script`）。

## 构建与测试

在 `aicoder-server/` 下：

```powershell
mvn -B test                    # 全部测试，约 2 分钟
mvn -B -DskipTests package     # target/aicoder-server-0.1.0.jar
```

| 测试类 | 检查什么 | Worker |
|---|---|---|
| `IdempotencyTest` | 十个同键请求只建一个任务、只起一个 Worker；同键不同内容是冲突（W7-1） | 假 |
| `IsolationCapacityTest` | 两个样例同时跑输出不混；队列满了明确拒绝；未登记的路径不启动进程；一个工作区同时只有一个任务（W7-2） | 假 |
| `SseResumeTest` | 第 3 条之后断线、凭序号重连：去重后与库里的序列一致，无缺口，终态一次（W7-3） | 假 |
| `CancelTest` | 取消排队的不启动；取消运行中的先请求后清理；迟到的成功不改终态；数据库本身也拒绝（W7-4） | 假 |
| `InterruptedTest` | 没有终态、流不合契约、退出码对不上都是 `interrupted`；重启后恢复，并结束真正的孤儿进程（W7-5） | 假 + 真实的 Java 进程 |
| `RealWorkerTest` | 真实的 `aicoder exec`：成功来自有效终态；停止文件让 Worker 在安全点停下；被杀、崩溃；没有密钥（集成） | 真 |
| `ServiceRestartTest` | 真实的服务进程被强杀再启动：同一个库上的恢复（W7-5） | 真 |
| `ProcessesTest` | 结束 Worker 留下的进程：还活着的被结束、已经没了的不算、进程号被别人复用的不碰、先子后父 | 真实的 Java 进程 |
| `EventStreamVerifierTest` | 契约核对器：与 Python 的 `TestReader` 同一批坏流 | 无 |

假 Worker 的测试不需要 Python；标“真”的三类需要，找不到能运行 `aicoder` 的解释器时会失败而不是跳过。
测试里的 Worker 不读这台机器自己的 AiCoder 配置（登记列表把 `AICODER_CONFIG` 指向一个不存在的文件），
所以 `~/.aicoder/settings.json` 里有密钥也不会让测试去调真实模型；只有环境变量里有 `*_API_KEY` 时，
“没有脚本就没有密钥”的那一个用例会跳过并写明原因（Worker 会继承环境变量）。

## 启动

```powershell
copy workspaces.example.json workspaces.local.json     # 按需修改；这个文件名已被 git 忽略
java -jar target\aicoder-server-0.1.0.jar --aicoder.server.registry=workspaces.local.json
```

默认 `http://127.0.0.1:8765`，数据库在 `./data/`。`GET /health` 返回登记的工作区名称。

```powershell
curl.exe -s -X POST localhost:8765/tasks -H "Content-Type: application/json" -d "@request.json"
curl.exe -s localhost:8765/tasks/<id>
curl.exe -sN localhost:8765/tasks/<id>/events
curl.exe -s -X POST localhost:8765/tasks/<id>/cancel
```

`request.json`：

```json
{"workspace": "divider-a", "goal": "divider.py 的 divide(a, b) 没有参数校验：b 为 0 时抛出 ValueError('b must not be zero')。", "idempotencyKey": "demo-1"}
```

接口、状态码和返回字段见 [docs/task-service.md](../docs/task-service.md#四个接口)。

## 登记列表

一个 JSON 文件：名称指向一个可信的本地样例目录，以及在这里运行时固定的选项。启动时整份核对，
有一处不对服务就不启动。请求里只写名称。

```json
{
  "workspaces": [
    {
      "name": "divider-a",
      "path": "samples/divider-a",
      "script": "samples/scripts/divider-a.fix.json",
      "approve": "edit",
      "require": [],
      "allow_test_changes": false,
      "budget": {},
      "env": {}
    }
  ]
}
```

| 字段 | 含义 |
|---|---|
| `name` | 登记名：小写字母、数字、连字符 |
| `path` | 样例目录。相对路径按登记文件所在目录解释。**任务会写进这个目录** |
| `script` | 脚本模型的脚本文件（`--script`），不需要密钥；不写就调用真实模型 |
| `approve` | `--approve` 的档位：`ask`、`edit`（不写就是它）、`yolo` |
| `require` | 任务必须通过的检查（`--require`），例如 `["project_tests"]` |
| `allow_test_changes` | `true` 时任务可以改动原有的测试（`--allow-test-changes`），不写就是 `false`。请求不能改它；同一个目录可以用两个名称登记，一个允许、一个不允许 |
| `budget` | 预算（`--budget`）：`max_model_calls`、`max_tool_calls`、`max_repairs`、`max_seconds`、`max_stall_repeats` |
| `env` | 额外传给 Worker 的环境变量（测试用它注入 `AICODER_FAULT`） |

## 设置

| 设置 | 默认 | 含义 |
|---|---|---|
| `server.address` / `server.port` | `127.0.0.1` / `8765` | 只开放本机 |
| `spring.datasource.url` | `jdbc:h2:file:./data/aicoder-server;AUTO_SERVER=FALSE;WRITE_DELAY=0` | 一个 H2 文件；每次提交立刻落盘 |
| `aicoder.server.registry` | `./workspaces.json` | 登记列表 |
| `aicoder.server.python` | （自动） | Python 解释器 |
| `aicoder.server.package-root` | （自动） | `aicoder` 包所在的目录 |
| `aicoder.server.data-dir` | `./data` | 停止文件等运行数据 |
| `aicoder.server.concurrency` | `2` | 同时运行的 Python 进程数 |
| `aicoder.server.queue-capacity` | `8` | 排队等候的上限；两者都占满时返回 429 |
| `aicoder.server.cancel-grace-seconds` | `10` | 取消时写完停止文件后等这么久 |
| `aicoder.server.kill-timeout-seconds` | `10` | 清理进程树后等这么久 |
| `aicoder.server.drain-timeout-seconds` | `3` | 进程退出后给标准输出留的排空时间 |
| `aicoder.server.max-subscribers-per-task` | `8` | 每个任务同时最多的 SSE 订阅 |

## 代码

```
src/main/java/com/aicoder/server/
  api/         四个接口、请求与响应的形状、错误
  engine/      准入（Admission）、执行池（TaskExecutors）、一次运行的全程（TaskRunner）、
               契约核对（EventStreamVerifier）、取消（CancelService）、启动恢复与停止（TaskLifecycle）、
               SSE（EventStreamer）
  task/        状态、tasks / task_events 的读写（带版本号的迁移）
  worker/      启动 Python 进程、停止文件、进程树
  workspace/   登记列表
src/main/resources/schema.sql   两张表和它们的唯一约束
samples/                        两个隔离的可信样例副本和脚本模型的脚本
```
