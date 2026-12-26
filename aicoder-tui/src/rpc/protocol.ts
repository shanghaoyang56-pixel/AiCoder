// JSON-RPC 2.0 protocol types

export interface JsonRpcRequest {
  jsonrpc: "2.0";
  id: number;
  method: string;
  params?: unknown;
}

export interface JsonRpcNotification {
  jsonrpc: "2.0";
  method: string;
  params?: unknown;
}

export interface JsonRpcResponse {
  jsonrpc: "2.0";
  id: number;
  result?: unknown;
  error?: JsonRpcError;
}

export interface JsonRpcError {
  code: number;
  message: string;
  data?: unknown;
}

/**
 * Envelope fields the backend injects into turn-scoped notifications.
 * `turn_id` identifies the current user turn; `session_id` the session.
 */
export interface TurnEnvelope {
  turn_id?: string;
}

// Backend → TUI notifications
export interface BackendNotifications {
  "ready": {
    model?: string;
    planMode?: boolean;
    mode?: "sniff" | "plan" | "act";
    yolo?: boolean;
    phase?: string;
    session_id?: string;
  };
  "input/request": {
    root: string;
    commands?: string[];
    inchat_files?: string[];
    addable_files?: string[];
  };
  "stream/token": { text: string } & TurnEnvelope;
  "stream/finalize": { text: string; is_intermediate?: boolean } & TurnEnvelope;
  "assistant/output": { text: string } & TurnEnvelope;
  "tool/call_started": {
    tool: string;
    args: Record<string, unknown>;
    call_id?: string | null;
  } & TurnEnvelope;
  "tool/call_finished": {
    tool: string;
    result: string;
    success: boolean;
    call_id?: string | null;
  } & TurnEnvelope;
  "tool/output": { message: string; bold?: boolean } & TurnEnvelope;
  "tool/error": { message: string } & TurnEnvelope;
  "tool/warning": { message: string } & TurnEnvelope;
  "plan/update": { steps: PlanStepPayload[] } & TurnEnvelope;
  "approval/request": { id: string; question: string; diff?: string } & TurnEnvelope;
  "approval/expired": {
    id: string;
    question: string;
    reason: "expired" | "cancelled";
  } & TurnEnvelope;
  "confirm/ask": { id: string; question: string; default?: string } & TurnEnvelope;
  "status/update": {
    model?: string;
    tokens?: number;
    cost?: number;
    planMode?: boolean;
    mode?: "sniff" | "plan" | "act";
    yolo?: boolean;
    phase?: string;
    session_id?: string;
  };
  "generation_cancelled": Record<string, never>;
  "parse_error": { raw: string };
  "error": { message: string };
  "shutdown": Record<string, never>;
  "user_input": { message: string };
  // W4 / H12 — the run as the backend sees it.  Every one carries `run_id`
  // and `seq` (the event's number in the run): the same pair seen again is
  // a replay, a different `run_id` is a late arrival from another run.
  "run/started": RunStartedParams & TurnEnvelope;
  "run/progress": RunProgressParams & TurnEnvelope;
  "verification/result": VerificationResultParams & TurnEnvelope;
  "run/finished": RunFinishedParams & TurnEnvelope;
}

// TUI → Backend requests
export interface BackendRequests {
  "approval/respond": { id: string; approved: boolean };
  "confirm/respond": { id: string; confirmed: boolean };
  "input/submit": { text: string };
  "cancel/generation": Record<string, never>;
  "model/list": Record<string, never>;
  "model/switch": { model: string };
  "session/list": Record<string, never>;
  "session/resume": { id: string };
  "session/new": Record<string, never>;
}

export type NotificationMethod = keyof BackendNotifications;
export type RequestMethod = keyof BackendRequests;

/** One structured plan step (update_plan tool / plan-update notification). */
export interface PlanStepPayload {
  id: string;
  description: string;
  status: "pending" | "running" | "completed" | "failed";
}

/** Session index entry returned by `session/list` (SessionMeta.to_dict()). */
export interface SessionSummary {
  session_id: string;
  created_at: number;
  updated_at: number;
  first_message: string;
  model_name: string;
  edit_format: string;
  token_in?: number;
  token_out?: number;
  message_count?: number;
  root?: string;
}

// ---------------------------------------------------------------------------
// W4 / H12 — run notifications
// ---------------------------------------------------------------------------

export type RunStatus =
  | "running"
  | "succeeded"
  | "failed"
  | "blocked"
  | "unverified"
  | "budget_exhausted"
  | "cancelled";

/** One run's budget: what it may use, what it used, what stopped it. */
export interface BudgetPayload {
  max_model_calls?: number;
  max_tool_calls?: number;
  max_repairs?: number;
  max_seconds?: number;
  max_stall_repeats?: number;
  stall_warn_at?: number;
  limits?: {
    max_model_calls?: number;
    max_tool_calls?: number;
    max_repairs?: number;
    max_seconds?: number;
    max_stall_repeats?: number;
    stall_warn_at?: number;
  };
  used?: { model_calls?: number; tool_calls?: number; repairs?: number; seconds?: number };
  remaining?: { model_calls?: number; tool_calls?: number; seconds?: number };
  /** "" while the budget holds; else model_calls | tool_calls | time | stalled */
  stopped?: string;
  stop_detail?: string;
  stall?: { repeats?: number; action?: string; limit?: number; warn_at?: number };
}

/** Token figures say where they come from.  `input_tokens` is null when
 * nothing is known — a missing figure is never a real 0. */
export interface UsagePayload {
  model_calls?: number;
  tool_calls?: number;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cost_usd?: number | null;
  /** measured | estimated | unknown (absent in records written before W4) */
  token_quality?: string;
  estimated?: boolean;
  model_attempts?: number;
  unknown_calls?: number;
}

/** One verification result, bounded (see aicoder/harness/progress.py). */
export interface CheckView {
  task_id: string;
  status: string;
  required?: boolean;
  exit_code?: number | null;
  reason?: string;
  error_message?: string;
  files?: Record<string, string>;
  project?: string;
  duration_ms?: number | null;
  reused?: boolean;
  failures?: { test?: string; kind?: string; message?: string; location?: string }[];
  output_preview?: string;
}

/** The terminal record of a run (aicoder.harness.result.RunResult.to_dict()). */
export interface RunResultPayload {
  run_id: string;
  status: RunStatus;
  finish_reason: string;
  final_response?: string;
  reason?: string;
  session_id?: string;
  task_id?: string;
  changed_files?: Record<string, string>;
  unresolved_changes?: number;
  unseen_commands?: number;
  checks?: CheckView[];
  unmet?: string[];
  rejected?: { tool_name?: string; reason?: string; by?: string }[];
  usage?: UsagePayload;
  commit?: string;
  commit_skipped?: string;
  repair_rounds?: number;
  budget?: BudgetPayload;
  error?: string;
  duration_ms?: number;
}

export interface RunStartedParams {
  run_id: string;
  seq: number;
  session_id?: string;
  task_id?: string;
  turn_id?: string;
  goal?: string;
  expect_change?: boolean | null;
  required_checks?: string[];
  budget?: BudgetPayload;
  started_at?: number;
}

export interface RunProgressParams {
  run_id: string;
  seq: number;
  session_id?: string;
  /** thinking | model | tool | verifying | recovery | budget | context */
  step: string;
  iteration?: number;
  detail?: string;
  model_calls?: number;
  tool_calls?: number;
  changed_files?: string[];
  changes?: Record<string, string>;
  checks?: CheckView[];
  usage?: UsagePayload;
  budget?: BudgetPayload;
}

export interface VerificationResultParams {
  run_id: string;
  seq: number;
  check: CheckView;
}

export interface RunFinishedParams {
  run_id: string;
  seq: number;
  result: RunResultPayload;
}
