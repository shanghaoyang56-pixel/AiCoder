"""
JSON-RPC over stdio 的 IO 实现
供外部 TUI（如 aicoder-tui）通过子进程 stdio 通信
"""
import json
import os
import sys
import time
import uuid
import threading
from dataclasses import dataclass, field
from enum import Enum
from queue import Queue, Empty

from .io import InputOutput


def _ensure_utf8(stream):
    """Wrap a text stream to guarantee UTF-8 encoding (fixes Windows GBK default)."""
    if stream.encoding and stream.encoding.lower().replace("-", "") == "utf8":
        return stream
    import io
    return io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace", line_buffering=True)


class ApprovalStatus(str, Enum):
    """审批生命周期 — 不是 Boolean。EXPIRED/CANCELLED 都意味着未获批准。"""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


@dataclass
class ApprovalRecord:
    id: str
    kind: str  # "confirm" | "approval"
    question: str
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: float = field(default_factory=time.time)
    resolved_at: float | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "question": self.question[:200],
            "status": self.status.value,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
        }


_APPROVAL_AUDIT_CAP = 200


class JsonRpcIO(InputOutput):
    """通过 JSON-RPC stdio 与 TypeScript TUI 通信的 IO 实现"""

    def __init__(self, reader=None, writer=None):
        """``reader`` / ``writer`` default to the process stdio; a test can
        pass its own streams (W4) without touching the real ones."""
        super().__init__(pretty=False, yes=False)
        self.reader = _ensure_utf8(sys.stdin) if reader is None else reader
        self.writer = _ensure_utf8(sys.stdout) if writer is None else writer
        self._lock = threading.Lock()
        self._pending_responses: dict[str, Queue] = {}
        self._input_queue: Queue = Queue()  # 持久化输入队列，防止消息丢失
        self._reader_thread: threading.Thread | None = None
        self._running = False
        self._current_model_name = "unknown"
        # Stack pairing tool_call_started/tool_call_finished notifications.
        # Tool execution is strictly sequential (one started->finished pair at
        # a time), so a LIFO stack pairs ids correctly even without threading
        # ids through ToolCall/ToolResult.
        self._active_tool_calls: list[str] = []
        # Current user-turn id, injected into turn-scoped notifications so the
        # TUI can group stream/tool events per turn. None while idle.
        self._turn_id: str | None = None
        # Approval state machine: live records + bounded audit trail
        # (permission.requested/approved/denied/expired/cancelled events —
        # the trace integration reads approval_audit_log()).
        self._approval_records: dict[str, ApprovalRecord] = {}
        self._approval_audit: list[dict] = []
        # Set by `cancel/generation` (W2): the running graph sees it at its
        # next safe point and ends the run as `cancelled`.  Reset when the
        # next run starts.
        self.cancel_requested = False

    def start(self):
        """启动后台 reader 线程"""
        self._running = True
        self._reader_thread = threading.Thread(
            target=self._read_loop, daemon=True
        )
        self._reader_thread.start()

    def stop(self):
        """停止 reader 线程"""
        self._running = False
        # Unblock the background stdin reader so --serve can exit cleanly
        # on /quit and during test teardown.
        # On Windows, closing the TextIOWrapper or its buffer does NOT
        # interrupt a blocking readline() at the C level.  We must close
        # the underlying OS file descriptor directly.
        try:
            raw = getattr(self.reader, "buffer", self.reader)
            fd = raw.fileno()
            os.close(fd)
        except Exception:
            pass
        try:
            self.reader.close()
        except Exception:
            pass
        if self._reader_thread and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=1.0)

    def _read_loop(self):
        """后台线程：从 stdin 逐行读取 JSON-RPC 消息"""
        try:
          for line in self.reader:
            if not self._running:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self._notify("parse_error", {"raw": line})
                continue

            msg_id = msg.get("id")
            method = msg.get("method")

            # 响应：匹配 pending request
            if msg_id and msg_id in self._pending_responses:
                q = self._pending_responses.pop(msg_id)
                q.put(msg.get("result"))
                continue

            # 请求：TUI 发来的方法调用
            if method:
                self._handle_request(method, msg.get("params", {}), msg_id)
        except Exception as e:
            sys.stderr.write(f"[rpc] read_loop CRASHED: {e}\n"); sys.stderr.flush()

    def _handle_request(self, method: str, params: dict, msg_id: str | None):
        """处理来自 TUI 的请求"""
        if method == "input/submit":
            text = params.get("text", "")
            self._input_queue.put(text)  # 始终入队，不丢失
            if msg_id:
                self._send_response(msg_id, {"status": "ok"})
            return

        if method == "cancel/generation":
            self.cancel_requested = True
            self._cancel_pending_approvals()
            self._notify("generation_cancelled", {})
            if msg_id:
                self._send_response(msg_id, {"status": "ok"})
            return

        if method == "approval/respond":
            approval_id = params.get("id", "")
            approved = params.get("approved", False)
            q = self._pending_responses.get(approval_id)
            if q:
                q.put(approved)
            if msg_id:
                self._send_response(msg_id, {"status": "ok"})
            return

        if method == "confirm/respond":
            confirm_id = params.get("id", "")
            confirmed = params.get("confirmed", False)
            q = self._pending_responses.get(confirm_id)
            if q:
                q.put(confirmed)
            if msg_id:
                self._send_response(msg_id, {"status": "ok"})
            return

        if method == "session/list":
            from .session import list_sessions
            sessions = list_sessions()
            if msg_id:
                self._send_response(msg_id, sessions)
            return

        if method == "session/new":
            self._input_queue.put("/clear")
            if msg_id:
                self._send_response(msg_id, {"status": "ok"})
            return

        if method == "session/resume":
            session_id = params.get("id", "")
            self._input_queue.put(f"/resume {session_id}")
            if msg_id:
                self._send_response(msg_id, {"status": "ok"})
            return

        if method == "model/list":
            from .models import list_model_names

            if msg_id:
                self._send_response(msg_id, {
                    "models": list_model_names(),
                    "currentModel": self._current_model_name,
                })
            return

        if method == "model/switch":
            model_name = params.get("model", "")
            if model_name:
                self._input_queue.put(f"/model {model_name}")
            if msg_id:
                self._send_response(msg_id, {"status": "ok"})
            return

        if msg_id:
            self._send_response(msg_id, None, error={
                "code": -32601,
                "message": f"Unknown method: {method}",
            })

    def _notify(self, method: str, params: dict | None = None):
        """发送 JSON-RPC notification（无需响应）"""
        if params is None:
            params = {}
        if self._turn_id is not None and "turn_id" not in params:
            params["turn_id"] = self._turn_id
        msg = json.dumps({
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        })
        with self._lock:
            self.writer.write(msg + "\n")
            self.writer.flush()

    def _send_response(self, msg_id: str, result, error=None):
        """发送 JSON-RPC response"""
        msg = {"jsonrpc": "2.0", "id": msg_id}
        if error:
            msg["error"] = error
        else:
            msg["result"] = result
        with self._lock:
            self.writer.write(json.dumps(msg) + "\n")
            self.writer.flush()

    def _wait_response(self, request_key: str, timeout: float = 300):
        """阻塞等待 TUI 回复"""
        q = Queue()
        self._pending_responses[request_key] = q
        try:
            return q.get(timeout=timeout)
        except Empty:
            return None
        finally:
            self._pending_responses.pop(request_key, None)

    # ── 运行事件 → run/* 通知（W4 / H12） ──

    def attach_event_store(self, event_store) -> None:
        """See every event appended to *event_store* from now on.

        AgentAppRunner calls this when a run starts; each event becomes at
        most one notification for the TUI — ``run/started``, ``run/progress``,
        ``verification/result``, ``run/finished`` — carrying ``run_id`` and
        the event's ``seq``, so the TUI can drop replays and late arrivals.
        """
        from .harness.progress import RunProgress

        progress = RunProgress(session_id=event_store.session_id, turn_id=self._turn_id or "")
        event_store.subscribe(lambda record: self._forward_event(progress, record))

    def _forward_event(self, progress, record) -> None:
        try:
            from .events.serializer import event_to_dict

            note = progress.feed(event_to_dict(record))
            if note is not None:
                self._notify(note["method"], note["params"])
        except Exception:
            pass  # showing progress must never break a run

    # ── 审批状态机 ──

    def _audit(self, event: str, record: ApprovalRecord, **extra) -> None:
        entry = {"event": f"permission.{event}", **record.to_dict(), **extra}
        self._approval_audit.append(entry)
        if len(self._approval_audit) > _APPROVAL_AUDIT_CAP:
            del self._approval_audit[:-_APPROVAL_AUDIT_CAP]

    def _begin_approval(self, kind: str, question: str) -> str:
        record = ApprovalRecord(id=str(uuid.uuid4()), kind=kind, question=question)
        self._approval_records[record.id] = record
        self._audit("requested", record)
        return record.id

    def _resolve_approval(self, approval_id: str, approved: bool) -> None:
        record = self._approval_records.pop(approval_id, None)
        if record is None:
            return
        record.status = ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED
        record.resolved_at = time.time()
        self._audit(record.status.value, record)

    def _close_approval(self, approval_id: str, status: ApprovalStatus) -> None:
        """EXPIRED / CANCELLED — 均为未获批准，通知 TUI 撤下请求面板。"""
        record = self._approval_records.pop(approval_id, None)
        if record is None:
            return
        record.status = status
        record.resolved_at = time.time()
        self._audit(status.value, record)
        self._notify("approval/expired", {
            "id": record.id,
            "question": record.question,
            "reason": status.value,
        })

    def _cancel_pending_approvals(self) -> None:
        """生成被取消时：所有 PENDING 审批置 CANCELLED 并解除阻塞等待。"""
        for approval_id in list(self._approval_records.keys()):
            q = self._pending_responses.get(approval_id)
            if q is not None:
                q.put(False)
            self._close_approval(approval_id, ApprovalStatus.CANCELLED)

    def approval_audit_log(self) -> list[dict]:
        """审计副本（permission.* 事件流）— trace 集成的读取入口。"""
        return list(self._approval_audit)

    # ── InputOutput 接口实现 ──

    def get_input(self, root, inchat_files, addable_files, commands,
                  read_only_fnames, edit_format=""):
        """等待 TUI 发送用户输入（支持排队）"""
        self._notify("input/request", {
            "root": root,
            "inchat_files": list(inchat_files) if inchat_files else [],
            "addable_files": list(addable_files) if addable_files else [],
            "commands": list(commands) if commands else [],
        })
        # RPC/TUI mode should keep the backend process alive while idle.
        # Use a blocking wait here instead of a finite timeout so the TUI
        # does not get disconnected after several minutes of inactivity.
        return self._input_queue.get()

    def tool_output(self, message="", bold=False):
        self._notify("tool/output", {"message": message, "bold": bold})

    def tool_error(self, message=""):
        self._notify("tool/error", {"message": message})

    def tool_warning(self, message=""):
        self._notify("tool/warning", {"message": message})

    def user_input(self, message, log_only=True):
        if not log_only:
            self._notify("user_input", {"message": message})

    def confirm_ask(self, question, default="y"):
        approval_id = self._begin_approval("confirm", question)
        self._notify("confirm/ask", {
            "id": approval_id,
            "question": question,
            "default": default,
        })
        result = self._wait_response(approval_id)
        if result is None:
            # Fail-closed: EXPIRED — 超时/丢失响应绝不等于批准。
            self._close_approval(approval_id, ApprovalStatus.EXPIRED)
            self.tool_warning("Confirmation expired — no action was taken (defaulting to DENY).")
            return False
        self._resolve_approval(approval_id, bool(result))
        return bool(result)

    def approval_request(self, question, diff=None):
        """审批请求（用于文件编辑等操作）"""
        approval_id = self._begin_approval("approval", question)
        self._notify("approval/request", {
            "id": approval_id,
            "question": question,
            "diff": diff,
        })
        result = self._wait_response(approval_id)
        if result is None:
            # Fail-closed: EXPIRED — 超时/丢失响应绝不等于批准。
            self._close_approval(approval_id, ApprovalStatus.EXPIRED)
            self.tool_warning("Approval expired — no action was taken (defaulting to DENY).")
            return False
        self._resolve_approval(approval_id, bool(result))
        return bool(result)

    def request_structured_approval(self, kind, description, preview=""):
        """Tool executor 调用的审批接口 — 走 approval_request 通道"""
        return self.approval_request(description, diff=preview)

    def print_assistant_output(self, text):
        self._notify("assistant/output", {"text": text})

    def plan_update(self, steps: list[dict]):
        """通知 TUI 结构化计划状态更新（update_plan 工具触发）"""
        self._notify("plan/update", {"steps": steps})

    def print_streaming(self, chunk):
        self._notify("stream/token", {"text": chunk})

    def finalize_streaming(self, full_text, is_intermediate=False):
        self._notify("stream/finalize", {"text": full_text, "is_intermediate": is_intermediate})

    def tool_call_started(self, tool_name: str, params: dict, call_id: str | None = None):
        """通知 TUI 工具调用开始（结构化 IO）

        call_id 来自 graph 层的 tool_call_id（FC provider id / CoT tc_N），
        未提供时生成 uuid 兜底 —— 通知与 graph/trace 跨层可关联。
        """
        resolved_id = call_id or str(uuid.uuid4())
        self._active_tool_calls.append(resolved_id)
        self._notify("tool/call_started", {
            "tool": tool_name,
            "args": params,
            "call_id": resolved_id,
        })

    def tool_call_finished(self, result, params: dict | None = None):
        """通知 TUI 工具调用结束（结构化 IO）"""
        from .tools.result import ToolResult
        call_id = self._active_tool_calls.pop() if self._active_tool_calls else None
        if isinstance(result, ToolResult):
            self._notify("tool/call_finished", {
                "tool": result.tool_name,
                "result": result.output or result.error or "",
                "success": result.success,
                "call_id": call_id,
            })
        else:
            self._notify("tool/call_finished", {
                "tool": "",
                "result": str(result),
                "success": True,
                "call_id": call_id,
            })

    def _build_status(self, coder, phase="idle") -> dict:
        """构建统一的状态广播 payload（model / mode / planMode / yolo / phase / session_id）"""
        return {
            "model": coder.main_model.name if coder.main_model else "unknown",
            "planMode": coder.tool_exec_state.is_plan_mode,
            "mode": coder.tool_exec_state.mode,
            "yolo": bool(getattr(coder, "_approval", None) and coder._approval.settings.yolo),
            "phase": phase,
            "session_id": coder.session_id,
        }

    def serve(self, coder):
        """进入 RPC 服务主循环"""
        self.start()
        self._current_model_name = coder.main_model.name if coder.main_model else "unknown"
        self._notify("ready", self._build_status(coder))

        try:
            from .commands import SwitchCoder, switch_coder

            while self._running:
                try:
                    # Idle until input arrives — input/request must not carry
                    # the previous turn's id.
                    self._turn_id = None
                    commands = coder.commands.get_commands() if coder.commands else []
                    user_input = self.get_input(
                        coder.root,
                        coder.get_inchat_relative_files(),
                        coder.get_addable_relative_files(),
                        commands,
                        [],
                    )
                    if user_input is None:
                        break

                    # One turn id per user input (slash command or message);
                    # covers everything emitted while handling it, including
                    # the trailing idle status/update and error paths.
                    self._turn_id = str(uuid.uuid4())

                    # 处理斜杠命令
                    if user_input.startswith("/"):
                        if user_input.strip() == "/quit":
                            break
                        if user_input.strip() == "/clear":
                            coder.done_messages = []
                            coder.cur_messages = []
                            continue
                        # 交给命令系统分发（如 /plan, /act, /model 等）
                        if coder.commands and coder.commands.is_command(user_input):
                            # 创建 assistant message 容器，让 tool_output 有地方附着
                            self._notify("stream/token", {"text": ""})
                            try:
                                cmd_result = coder.commands.run(user_input)
                            except SwitchCoder as e:
                                cmd_result = e
                            finally:
                                self._notify("stream/finalize", {"text": ""})
                            if isinstance(cmd_result, SwitchCoder):
                                kwargs = cmd_result.kwargs
                                kwargs["io"] = self
                                kwargs.setdefault("fnames", list(coder.abs_fnames))
                                coder = switch_coder(coder, kwargs)
                                self._current_model_name = coder.main_model.name if coder.main_model else "unknown"
                            self._notify("status/update", self._build_status(coder))
                            continue

                    mode = coder.tool_exec_state.mode
                    thinking_phase = "sniffing" if mode == "sniff" else ("planning" if coder.tool_exec_state.is_plan_mode else "acting")
                    self._notify("status/update", self._build_status(coder, thinking_phase))
                    result = coder.run(with_message=user_input)
                    if isinstance(result, SwitchCoder):
                        kwargs = result.kwargs
                        kwargs["io"] = self
                        kwargs.setdefault("fnames", list(coder.abs_fnames))
                        coder = switch_coder(coder, kwargs)
                        self._current_model_name = coder.main_model.name if coder.main_model else "unknown"
                    self._notify("status/update", self._build_status(coder, "idle"))

                except KeyboardInterrupt:
                    break
                except Exception as e:
                    self._notify("error", {"message": str(e)})

        finally:
            self.stop()
            try:
                self._notify("shutdown", {})
            except Exception:
                pass
            # Close stdout to prevent the process from hanging during
            # Python's shutdown sequence when the parent stops reading.
            try:
                self.writer.close()
            except Exception:
                pass
