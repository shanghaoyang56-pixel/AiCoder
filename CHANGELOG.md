# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed

**A change to a Maven project's configuration could not be verified**

- No check applied to the files under `src/main/resources` and
  `src/test/resources`, so a run that edited `application.yml` always ended
  `unverified / no_applicable_check`. They now need `mvn test`, like `.java`. Files
  with a check of their own (`.js`, `.py`) keep it; configuration elsewhere still
  has none
- A change to `pom.xml` alone needed `mvn test`, but nothing ever started it: the
  run ended `unverified / evidence_missing`

**An optional check could stop a run**

- After three failed rounds of a check that is not required, such as lint, the
  next new problem ended the run, with problems that were there before the run
  counted as attempts. An optional check now only informs the model; old
  problems are no attempt for a required one either
- A run stopped between two tool calls says so and why, instead of passing off
  the model's last remark as its answer

**A run on a large project lost the source it had just read**

- Tool outputs may now take half the model's window instead of a fixed 8000
  tokens. The fixed figure held three or four pieces of source; two of the five
  real-bug benchmark tasks read the same files until their 30 model calls were
  used up and changed nothing
- An output that is shortened keeps up to 2000 characters (600 for an old one)
  instead of 200 (60), and says that it can be read again. The old lengths remain for
  where that is still too much
- A tool call that DeepSeek writes as text, as it does on the last model call
  where no tools are offered, is no longer reported as the final answer

### Added

**W8 — a clean directory, the demos, and the evidence behind every claim**
(`docs/stages/W8.md`; evidence in `docs/stages/evidence/W8/`).

- **Three demos and a negative case** (`demos/run_demo.py`, `demos/README.md`).
  Each starts from a clean copy of a sample and is a real `aicoder exec
  --json` process with only the model scripted; it states its input, what it
  expects and how it resets, checks every expectation and keeps the evidence
  (events, log, final diff, the external judge's output) under `--out`. The
  exit code is 0 only when every expectation held. Demo 1: the order query,
  from the request to the acceptance. Demo 2: the model says "done" too early
  — the required check fails on exactly the first patch (told by its digest),
  the repair passes. Demo 3: the process ends hard after a write, the user
  edits the same file, the resume reports the conflict and keeps the user's
  content. Demo 4, the negative case that goes with the recording: "done",
  never repaired — `failed / checks_failed`, nothing committed. `--rounds 2`
  runs each demo twice in a row, each time from a clean sample. Private paths
  are masked in every saved file; a key-shaped string is refused
- **`docs/architecture.md`** — the parts, how one run goes, how its outcome is
  judged, how a recovery decides; Mermaid diagrams, every section pointing at
  its code and its tests
- **`docs/resume-evidence.md`** — thirteen statements, each with its code
  location, its tests, where it is shown and what must not be claimed; every
  number with the record it comes from; the three trade-offs (why LangGraph
  stayed, why an old verification result goes stale, why an arbitrary external
  operation cannot be guaranteed to run exactly once after an interruption);
  a negative case with its trigger, response, limits and next verification; a
  90-second introduction and a 5-minute walkthrough
- **The README** rewritten around a Windows quick start that needs no key —
  install, a 30-second demo, every release check — with the versions the
  verification resolved, the release scope and what it excludes (the
  real-model evaluation and the A/B experiment, real-model runs after these
  changes, Linux / macOS)
- **`docs/stages/evidence/W8/w8_evidence.py`** — exports the working tree into
  an empty directory outside the repository (tracked and untracked files,
  nothing ignored, nothing of the dev machine's environments), records the
  tree's git object id, makes a new virtual environment there and runs every
  release check with it: pytest with the real toolchains on, TUI typecheck /
  tests / build, the Java service tests, the benchmark's three no-key
  commands, the demos twice, and a scan of every file for private paths, keys
  and stray logs
- **`aicoder/tests/test_demos.py`** — keeps the demos true: the driver's own
  guards, demo 3 always, the order-service demos with the real toolchains on

**W7 — the Java task service**
(`docs/stages/W7.md`; evidence in `docs/stages/evidence/W7/`).

- **`aicoder-server/`** (H19, H20; `docs/task-service.md`). A single-machine
  Spring Boot service that submits, watches, cancels and explains `aicoder
  exec` runs for a local client: one embedded H2 file database, a bounded
  pool, one Python process per task, listening on `127.0.0.1` only. A
  request names a registered workspace, states the goal and carries an
  idempotency key — never a path, never a command. `tasks` is unique on the
  idempotency key and on the workspace among the tasks that have not ended;
  `task_events` is unique on `(run_id, seq)`. Every state change is an
  `UPDATE … WHERE version = ?` that can never match a task that has already
  ended
- **Four endpoints.** `POST /tasks` (201; 200 for an idempotent replay; 409
  for the same key with other content or a busy workspace; 429 when the
  queue is full, leaving nothing behind), `GET /tasks/{id}`, `GET
  /tasks/{id}/events` as SSE that resumes from `Last-Event-ID` or
  `?after=N` — events are always read from the database by sequence, so a
  reconnect has neither gaps nor repeats — and `POST /tasks/{id}/cancel`,
  which answers once the process is gone
- **Success comes only from Python's valid terminal state.** The
  `run_finished` line is held until the process has exited and the pipes are
  drained; then the whole stream and the exit code are verified together —
  the envelope, `seq` growing by one, one terminal state that is the last
  line, an exit code that matches. Anything else ends `interrupted` with the
  reason (`no_terminal_state`, `stream_contract_broken`,
  `exit_code_mismatch`) and is never resubmitted. Once a cancel is accepted
  the outcome is sealed: a `run_finished` that arrives after it is counted,
  never stored
- **Cancel asks first, then ends the process tree.** The stop file, a grace
  period, then the tree — descendants before the parent. `interrupted` means
  nothing of the task is running any more: while a worker runs the service
  remembers every process it started, and once the worker is gone it ends
  those still alive. (On Windows the venv's `python.exe` is only a launcher
  and the interpreter is its child; here they end together — the service
  does not rely on it.)
- **A restart is survived.** Tasks still active when the service stopped are
  marked `interrupted / service_restarted`; a worker of the old instance
  that is still alive (pid and start time both match) is ended. A task that
  was accepted (201) does not vanish in a crash: every commit is written at
  once (`WRITE_DELAY=0`)
- **Two isolated sample copies** (`aicoder-server/samples/`): the same file
  names with different content, so outputs that mix show at once. 37 tests
  in `aicoder-server` — fake workers, the real Python CLI with the scripted
  model, real child processes, and a real service process that is killed and
  restarted on the same database; CI runs them without a key

**W6 — unattended execution and evaluation**
(`docs/stages/W6.md`; evidence in `docs/stages/evidence/W6/`).

- **`aicoder exec --json`** (`exec_io.py`, `exec_runner.py`,
  `docs/exec-protocol.md`, H16). One task in one process, with the runtime
  the CLI, the TUI and the benchmark share. Standard output is one JSON
  event per line with a fixed envelope (`schema_version`, `task_id`,
  `run_id`, `seq`, `kind`, `payload`), every line flushed at once; the first
  line is `run_started`, the last is the one `run_finished` — the
  `RunResult`. Diagnostics go to standard error. Exit codes follow the
  status (0 only for `succeeded`, 2 for "nothing ran"). An interrupted
  process has no terminal state at all, which the reader reports as
  *interrupted*, never as *failed*. `--resume-task` continues an
  interrupted task in a stream of its own. Arguments are parsed strictly:
  a misspelt option is an error, not another kind of output
- **A run with nobody to ask ends `blocked / approval_unavailable`.**
  `--approve ask|edit|yolo` fixes what an unattended run may do from the
  command line alone; what the user saved counts only for the guards
  (blocklist, allowlist, dangerous-command block). A confirmation nobody
  can answer is refused and recorded as `unattended` — not as "the user
  rejected it" — in the observation, in `tool_skipped`, in
  `result.rejected[].by` and in the finish reason, so a failure
  classification can tell the two apart. `--require` declares the checks a
  task must pass and `--budget` its budget
- **A scripted model** (`scripted.py`). `--script FILE` answers from a
  recorded script — one turn per request, tool calls streamed the way a
  provider streams them — with everything else real: tools, graph,
  verifier, event store, completion judge. No key, no network, the same
  bits every time. The process never loads `litellm`: the guard makes
  `import litellm` raise, so a path that bypassed the model object fails
  loudly instead of spending money. Scripted runs are labelled as such and
  never count as a model's result
- **12 benchmark tasks, four kinds** (`benchmark/tasks_w6.py`, H17) —
  three each for a change across files, verification in the sub-project
  that owns the changed file, repair after a failed required check, and
  recovery from a process that ended hard. Every task now carries what it
  needs to be run and judged: the reference solution (as the files it
  leaves and as a script), bad samples the judge must reject, the checks it
  requires, whether its initial state is a git repository, and — for a
  recovery task — where the first process ends and what the user did
  meanwhile
- **A judge self-test** (`benchmark/selftest.py`,
  `aicoder benchmark --selftest`): for every task the judge must reject the
  initial state, accept the reference and reject every bad sample (a
  partial change, an edited test, a duplicated append). Needs no key and no
  model
- **The benchmark runs one process per task** (`benchmark/runner.py`). A
  task is an `aicoder exec --json` process started in a directory of its
  own; nothing is shared between two tasks — not the working directory (the
  parent never changes its own), not the session, not the event log — so
  tasks can run at the same time (`--jobs`). How a run ended comes from
  its last line, what it used from its events, whether it is done from the
  external judge; a run of another task found in a workspace's log is an
  environment error. `--script` runs the reference solutions,
  `--script --claim` the false completions, `--expect pass|fail` turns
  either into an exit code; CI runs both without a key
- **Figures computed from records** (`benchmark/metrics.py`): task pass
  rate (judge passes over every started run, environment errors listed next
  to it), false-completion rate (the run says `succeeded`, the judge
  disagrees), repair success (a required check failed first, the judge
  passed in the end), cost and latency. A zero denominator is "not
  applicable" — never 0, never 1; a missing token figure is not a 0; an
  unknown cost is left blank
- **The A/B experiment** (`benchmark/experiment.py`,
  `aicoder benchmark --ab CONFIG`, H18): 6 tasks × 2 groups × 3 repeats =
  36 slots, the order drawn from a seed before anything runs; a pilot run
  to estimate the cost before a cap is committed (a slot is never started
  on an estimate that does not fit, and an unknown pilot cost stops the run
  under a cap); one record per slot — the result, or why it did not run —
  naming the commit, model, configuration and budget; a summary that
  `recompute` reproduces from the records alone. An experiment is complete
  only when every slot ran; a scripted model gives a labelled dry run

**W5 — workspace protection and recovery from an interruption**
(`docs/stages/W5.md`; evidence in `docs/stages/evidence/W5/`).

- **Workspace baseline** (`workspace/baseline.py`). A run that has a
  repository starts by recording the three kinds of uncommitted change —
  staged, unstaged, untracked — as digests, never content, in its
  `run_started` event, together with HEAD. That is what later tells the
  user's own work from what the run did; nothing in a baseline is ever
  written, staged or reset
- **Shell commands are compared before and after** (H13). A command the
  policy let run is bracketed by two scans of the workspace; every file git
  saw change becomes a real ledger effect (created / modified / deleted,
  with before and after digests), so the run's checks and diff see it. The
  "scope unknown" mark stays for every command except a simple `mkdir` /
  `touch` inside the workspace — git cannot see everything a command does —
  so such a run still ends `unverified`
- **Operation journal** (`recovery/journal.py`, H14). Every action with a
  side effect is written to the session log — flushed and fsynced — before
  it runs (`op_started`: the operation id, the target's digest as it is,
  the digest of the content it is about to write) and again when it has
  finished (`tool_result`, now carrying the operation id); after each result
  a `run_checkpoint` saves the progress with the sequence number of the
  last event it covers. Every `tool_call` event carries the id of its call;
  CoT ids are `tc_<iteration>_<n>` instead of `tc_0` in every round.
  Sequence numbers continue across processes within one session file
- **Recovery from the log** (`build_plan`, `AgentAppRunner` with a
  `RecoveryPlan`). After a crash every operation is one of four things,
  decided by comparing the log with the disk: nothing happened (still the
  digest from before — it runs once, under the approval already recorded),
  the write landed (exactly the intended content — recorded as done, never
  repeated), done (result stored — reused while the file is as written), or
  unknown (anything else, and every shell command — never re-run on its
  own). The continuing attempt is logged in the task's session, starts from
  the verified files and the budget the interrupted one had spent, re-enters
  the loop at the permission step with the operations still owed instead of
  a model call, and tells the model what is already done. A result the
  checkpoint had not folded in yet is applied on top of it. A file changed
  since the run last saw it is reported as a conflict and left alone, as
  are the staging area and every other uncommitted file
- **An operation is its id** (`CheckpointGuard`). The guard keys by
  `tool_call_id` only, and only within one run. Before, a call without an
  id was keyed by a hash of its arguments, which would have skipped the
  second legitimate `read_file a.py` of a session
- **Task commands** (H15): `/tasks` (every attempt of every session of the
  workspace — finished, running, interrupted), `/task-diff <id>` (what the
  task did against what is on disk now, and the live diff of its files),
  `/resume-task [id] [--rerun <op>]` (prints the recovery report — completed
  steps, pending actions, remaining budget, conflicts — then continues the
  task), and `aicoder tasks [--root DIR] [id]` for the terminal. A plain
  message after an interruption starts a new task and names the command
  that continues the old one; it approves nothing
- New events `op_started`, `run_checkpoint`; `RunResult` gained
  `resumed_from`; `RunContext` carries the baseline, the pid and the journal
- Tests: `test_workspace_baseline.py`, the W5-1 … W5-5 sections of
  `test_checkpoint_recovery.py` (real child processes ended by fault
  injection, `tests/w5_harness.py`), `test_task_commands.py`
- Not in W5: re-running a shell command of unknown outcome without asking;
  any rollback in the user's directory (there is no discard command yet);
  operations of MCP or plugin tools (not journaled); a recovery view in the
  TUI beyond the report's lines

**W4 — budget, context and what the user can see**
(`docs/stages/W4.md`; evidence in `docs/stages/evidence/W4/`).

- **Run budget** (`harness/budget.py`). One run may use at most
  `max_model_calls` (12), `max_tool_calls` (60), `max_repairs` (2) and
  `max_seconds` (900) before it is stopped, and stops after
  `max_stall_repeats` (3) identical no-progress rounds. Every limit is
  checked BEFORE the call that would consume it: with the model cap at 2 the
  model is not asked a third time, with the tool cap at 1 the second call is
  not executed (and still gets a "not executed" result, so a tool call is
  never left unanswered), and a judge's reminder is no longer granted when
  the run cannot pay for the call. The stop is `budget_exhausted` with a
  finish reason per dimension (`loops_exhausted`, `tool_calls_exhausted`,
  `time_exhausted`, `stalled`) and the terminal event is written once. The
  clock is injectable (`FakeClock`); time spent waiting for an approval is
  not the run's. Settings: the `budget` section of `settings.json`, a budget
  on the coder, or `TaskSpec.budget`; `/budget` shows and changes it for the
  next runs. LangGraph's step limit is derived from the model budget
- **Stall detection** (W4-2). A round that repeats the previous round's
  actions with identical results while the workspace version did not change
  is flagged: the model gets a notice on the second repeat, the run stops on
  the third. A new file version starts the count over. The executor's hidden
  loop guard (the fourth identical call silently failed) no longer applies on
  the graph path
- **Usage says where it comes from** (`Usage.token_quality`): `measured`,
  `estimated` or `unknown`. A retried request is a second billed request
  (`model_attempts`, `retries`); a call whose every attempt failed carries
  `unknown_calls` and no token numbers; a record without usage reads as
  unknown, never as a real 0. Replayed events are counted once; tool calls
  are counted per executed call on either runner. The CLI prints a `usage:`
  line after every run; `aicoder trace` marks estimates and unknowns
- **Protected compaction** (`context/packer.py: compact_messages`). When the
  input outgrows the window — or its tool results outgrow
  `tool_trace_tokens` — old tool outputs are shortened (least relevant
  first: recency and working-set relevance) and old tool rounds dropped,
  call and results together. The system messages, the task goal, the latest
  instructions, the latest failure and the latest result stay. Before W4 one
  30 KB read left every later request as a 22-token summary, goal and result
  gone, plus five unbilled summary model calls. Every cut is reported
  (`compaction_applied` event, `PackedContext._layer_trace["trims"]`);
  history trimming and condensation never leave a stray tool result
- **Run notifications over RPC** (`harness/progress.py`, `rpc_io.py`):
  `run/started`, `run/progress` (step, counters, changed files, checks,
  usage, budget), `verification/result`, `run/finished` (the `RunResult`),
  each with `run_id` and the event's `seq`. Events carry `seq`
  (`events/store.py`). `status/update idle` only means the backend is not
  busy. `docs/rpc-protocol.md` documents the four and the deduplication rule
- **TUI run panel** (`stores/runStore.ts`, `stores/runView.ts`,
  `RunPanel.tsx`): the current step, changed files, check results, budget
  and stop reason while a run is going; the outcome and why it ended after.
  The store drops replays (same `run_id` + `seq`), late events of an earlier
  run, and anything that would change a run that already ended; a backend
  that exits first leaves the run `interrupted`, never finished. Unknown
  usage is shown as unknown. The approval panel is untouched
- `RunResult` gained `budget`; `RunContext` carries the run's
  `BudgetTracker`; `TaskSpec` gained `budget`; `Settings` gained `budget`;
  new command `/budget`; new events `budget_updated`, `budget_exhausted`,
  `stall_warning`, `tool_skipped`, `compaction_applied`
- Tests: `test_run_budget.py`, the W4-3 section of
  `test_context_packer.py`, the run-notification section of
  `test_rpc_e2e.py` (in-process and through the real `--serve` subprocess),
  TUI `runStore.test.ts` and `runFixtures.test.ts` (fixtures generated from
  real runs by `w4_evidence.py`). `aicoder-tui/scripts/replay-run.ts`
  replays a notification file through the real run store
- Not in W4: a multi-task view (the panel shows the current run), a
  recorded screen demo (a replayable 90-second cast and a frame-by-frame
  transcript are in `evidence/W4/demo/`), any claim about how much tokens
  compaction saves (no controlled experiment was run)

**W3 — multi-project verification and a bounded repair loop**
(`docs/stages/W3.md`; evidence in `docs/stages/evidence/W3/`; samples under
`examples/`).

- **Project boundaries** (`verification/project.py`). The nearest
  `pyproject.toml`, `package.json` / `tsconfig.json` or `pom.xml` above a
  changed file, up to the workspace root, names the project that owns it.
  Checks are planned per project and run in the project's directory with its
  own tooling — one syntax check at the root for Python, ONE `tsc --noEmit`
  in `aicoder-tui/` for a `.tsx` and a `.ts` — and each result is bound to
  its own files. A file no check can be planned for is reported with the
  reason. `.tsx` / `.jsx` now trigger verification at all
- **Failure reports** (`verification/report.py`). A failed check says WHAT
  failed: from the JUnit XML of pytest and surefire, and from Maven, `tsc`
  and `py_compile` text — test name, location in project code, message. The
  complete output of every check is kept under `<root>/.aicoder/checks/`
- **The order-service sample and its external judge** —
  `examples/order-service/` (Spring Boot 3.5.16, Maven Wrapper 3.9.16, JDK
  17+) and `examples/order-service-acceptance/` (a read-only judge, the
  reference solution, and the scripted model's files). The judge compiles
  the sample's sources with its own pom in a temporary build directory and
  never writes into the sample
- **A bounded repair loop** (`harness/completion.py`, `graph/nodes.py`).
  Cheap checks follow every write; a project's test suite runs when the model
  claims completion. At most `max_repair_rounds` (2) repairs after the first
  failed version; the SAME failure on an UNCHANGED workspace stops the loop
  early instead of spending the remaining rounds. The nudge names each
  failing test, its place, its message and the last change. Both runners
  (CoT and Function Calling) receive it
- **Pre-existing failures and missing environments.** A project whose
  required checks include a test suite gets a baseline run before the first
  write; a failing test that was already failing is labelled `preexisting`
  and the run ends `failed / preexisting_failures` rather than blaming the
  change. A missing tool (Maven, JDK, TypeScript, unresolvable dependencies)
  is an environment error: `unverified`, and no repair round is spent on it
- `RunResult` gained `repair_rounds` and `preexisting_failures`;
  `VerificationResult` gained `failures`, `preexisting`, `signature`,
  `log_path` and `project`; new event `baseline_result`
- Tests: `test_project_verification.py`, `test_repair_loop.py`. Cases that
  need the real toolchains (Node + the TUI's node_modules, a JDK + the Maven
  wrapper) are opt-in: `AICODER_REAL_TOOLS=1`
- Not in W3: Gradle, multi-module Maven, dependency auto-install,
  interactive approval for verification commands, a settings entry for the
  repair budget (H10)

**W2 — the run decides, with evidence, whether it succeeded** — new
`aicoder/harness/` (`docs/stages/W2.md`; evidence in `docs/stages/evidence/W2/`).

- **`RunResult`** (`harness/result.py`): status (`succeeded`, `failed`,
  `blocked`, `unverified`, `budget_exhausted`, `cancelled`), a stable
  `finish_reason` and a human-readable reason, the changed files with their
  final digests, the checks that ran on exactly those versions, what is
  unmet, rejections, usage, and whether / why the run was committed.
  `graph/state.phase` now only names the graph stage. `Coder.run()` still
  returns the final text; `Coder.run_task(spec)` / `AgentRuntime.run_turn`
  return the result
- **Exactly one terminal event per run** (`run_started` / `run_finished`).
  Normal finalize, LLM / runtime errors and cancellation all go through the
  idempotent `RunContext.finish`; Ctrl+C still propagates to the CLI, but
  only after the cancelled record is written. Events carry `run_id`;
  events written before W2 deserialize unchanged
- **Completion judge** (`harness/completion.py`, pure). Every exit edge of
  the tool loop — model stopped, nothing approved, recovery halt, loop
  budget, tool error limit — goes through `judge_node` before
  `summarize_node`, which now only outputs and archives. Success is
  evidence about the FINAL file version: a check counts only for the
  version it looked at, a check that did not run is not a pass, an unknown
  change scope (shell) is never verified, and a change that was required
  but never made is not a success however the run ended. Files that
  changed after their last check are re-verified at exit
- **Run identity** (H04): `session_id` / `task_id` / `run_id` /
  `tool_call_id`. Registries are keyed by `run_id` (unique per attempt) and
  emptied when the attempt ends — two id-less sessions no longer share the
  `"default"` key, even when one runs nested inside the other. Run-scoped
  state (ledger, rejections, repeat counts) starts fresh per run;
  `ExecutionState.begin_step()` replaces the reset before each model call
  and keeps those facts across steps
- **Controlled auto-commit**: only a `succeeded` run whose changes are
  fully attributed is committed. Skipped — with a review notice — when the
  run did not succeed, when a shell command may have changed files, or
  when a changed file already had uncommitted changes before the run (the
  user's work stays in the tree). `GitRepo.dirty_paths()` takes that
  snapshot at run start
- **Cancellation**: `JsonRpcIO.cancel_requested` (set by
  `cancel/generation`) stops the graph at its next safe point; the run
  ends as `cancelled`
- Tests: `test_completion.py` (decision table, W2-1 … W2-6),
  `test_run_result.py` (terminal record, run isolation, compatibility),
  runtime-level harness in `tests/run_harness.py`. `FakeModel.token_count`
  and `make_graph_coder` gained fields the real objects have (`fence`),
  which multi-step tests on one coder had been missing
- Not in W2: the TUI / RPC `run/*` notifications (H12), interactive
  approval for verification commands (W3), a real test runner for Maven /
  npm projects (W3)

### Changed

**The first day with a real model in the TUI** (2026-12-22–23; found by
using it, none of it reachable from `aicoder exec`, which every test and
demo go through).

- **A greeting is an answer again.** Act mode asks for a change by default
  (W2); with a real model, "你好" made the judge remind the model that no
  file had been changed, and the model went hunting for something to edit —
  up to an approval prompt nobody understood. The reminder no longer orders
  a change: it says that a request which needs none — a question, a
  conversation — is to be answered briefly and ended with the line
  `NO_CHANGE_NEEDED` (`harness/completion.py`, `DECLINE_MARKER`). A model
  that does ends the run `succeeded / answered` — **only where somebody is
  there**: an unattended run (`aicoder exec`, the benchmark, the Java
  service) is `failed / requirement_unmet` as before, whatever the model
  says, and the false-completion regression still passes
  (`CompletionPolicy.accept_decline` turns it off). In the TUI a reply that
  carries the marker is not shown — the answer given before it stands (see
  "TUI — the look")
- **The example dialogue is gone from the whole-file prompts**
  (`coders/wholefile_prompts.py`). "Change the greeting to be more casual"
  and its answer went into the message list as real user and assistant
  turns; deepseek-flash took them for history and answered a greeting by
  looking for the greeting it "had been asked" to change. It also showed
  the old whole-file text format, not the tool calls the runtime uses

**TUI — the look** (after W8, 2026-12-22–24; presentation and one key — no
store, no protocol changed).

- **Two frames on the screen, and one of them leaves.** An empty session
  shows a welcome box in the accent colour — how to get help, how to switch
  the mode, which directory it works in — above the input, a rounded box in
  the accent colour; from the first message on, the input box is the only
  frame (the status bar's box is gone). Under it a grey hint line:
  `/help for commands · shift+tab mode` on the left, the mode, the model
  and the workspace on the right. The run panel lost its border, and a
  question the run is waiting for sits above the box, a line of air above
  it, as a numbered choice (`❯ 1. Yes (y)` / `2. No (n)`); `y`, `n` and
  Escape are what they were
- **The input stays at the bottom of the window.** The layout is as tall as
  the terminal (`MainLayout` is given its `rows`) with an elastic spacer
  between the conversation and what follows it: a short conversation leaves
  the air in the middle, a long one grows past the screen and the terminal
  scrolls — nothing is cut. (A fixed height with `overflow="hidden"` and
  `justifyContent="flex-end"` drops lines from the *middle* in Ink 7, which
  is why it is not done that way.) The cursor blinks while the box is empty
- **Shift+Tab cycles the mode**, act → plan → sniff → act, by way of the
  same handler a typed `/plan` goes through
- **The conversation reads like a transcript.** The user's lines start with
  a grey `>` and are bold; the assistant's text is plain (no `▸ You` /
  `◂ Assistant` headers); a tool call is a `⏺` line with the one argument
  that says what it is about (`path`, `command`, the search pattern — not
  the `.` it searches in), what it changed, and its result under a `⎿`,
  grey, a few lines and `… +N lines`. `edit_file` shows the lines it took
  out and put in, red and green — a line diff of the two texts, what both
  sides have left out, six lines at most; `write_file` shows the first lines
  of the new content; code blocks are indented instead of framed
- **While the model works**, a line with a braille spinner and the seconds
  gone by — `Thinking… (12s · esc to interrupt)` — from `run/started`, not
  from the first token
- **The run in three lines** (`stores/runView.ts`, `compactRunLines`): the
  outcome and why, what it changed and what the checks said, what it used.
  While it runs, the first line is where it is (`▸ tool — edit_file …`)
  without the run's id. A run that only answered (`succeeded / answered`)
  prints nothing: the answer above it is the whole of it
- **The backend's chatter is not conversation** (`hooks/notifications.ts`):
  the banner (`AiCoder v…`, `Model: …`), `[run] …`, `usage: …` and the
  settings dump that `tool/output` carried into the chat are dropped
  (`isChatter`). So is the reply that carries the judge's `NO_CHANGE_NEEDED`
  marker, wherever in the text — it was for the judge, and some models glue
  it to their last sentence (`shownText`, `stores/shownText.ts`). That
  reply is not on screen while it streams either: the tokens of the reply
  after a finished one are held until it is complete (`heldForJudge`) —
  streamed, it was on screen for the better part of a minute before the
  marker at its end took it away — and the store's keeping of what was
  streamed, where the backend's text says nothing, goes through the same
  `shownText`, so that way it does not come back either (both seen live,
  2026-12-24)
- **The palette** (`theme.ts`): the terminal's own colours, one warm accent
  (`#d97757`; chalk downgrades it to what the terminal supports), grey for
  the secondary; green / red / yellow stay because they carry status; act
  takes the accent, plan and sniff are cyan and blue
- **`aicoder-tui/scripts/snapshot-tui.tsx`** renders the layout to a string
  in six states (finished, running, approval, empty, plan, long) from a real
  backend recording — `docs/images/tui-*.png` are those renders;
  `aicoder-tui/tests/layout.test.tsx` (19 cases) asserts what the user reads
  — among it that the input box is the only frame once the conversation has
  begun, that it is at the bottom of the screen whatever the length of the
  conversation, and what a tool call shows of itself (`argsSummary`,
  `resultLines`, `lineDiff`, `changeView`)

**W8 — wording** (`docs/stages/W8.md`).

- **An unresolved change is not always a shell command.** The count also
  covers an operation the process was interrupted on, whose outcome could not
  be verified (W5); the judge's reason and `unmet` entry now say "N 项操作的
  变更范围未知（Shell 命令，或结果无法核实的中断操作）" instead of
  blaming a shell command that never ran (`harness/completion.py`)

**W7 — behaviour changes** (`docs/stages/W7.md`).

- **`aicoder exec --stop-file FILE`** (`exec_runner.py`, `exec_io.py`,
  `docs/exec-protocol.md`). While the file does not exist the run goes on;
  once it exists the run ends `cancelled / user_cancelled` (exit code 6) at
  its next safe point — before a model call, before a tool, before a check,
  never in the middle of a write. It is how the Java task service asks a
  worker to stop: Java has no portable way to send a child SIGINT, and
  Windows has no such signal. A file that is already there when the run
  starts cancels it before any tool runs. `ExecIO.cancel_requested` is the
  flag the runtime resets at the start of a run — or the stop file

**W6 — behaviour changes** (`docs/stages/W6.md`).

- **`litellm` is imported when the first request is made, not when the
  Function Calling runner is.** It is thousands of modules (about 6 s
  here); a run that never reaches a provider — a scripted one, or one that
  fails first — does not pay for them, and every CLI start is faster
- **A budget of 0 is a 0.** `max_tool_calls=0` used to mean "not
  configured" and fell back to the hard ceiling of 2000; now every tool
  call is refused and the run ends `budget_exhausted / tool_calls_exhausted`
- **A refusal nobody made is not a refusal** (`recovery/journal.py`): a
  `tool_skipped` with the code `approval_unavailable` does not mark the
  operation as refused, so a task continued where somebody *can* answer is
  asked again
- **`aicoder benchmark` parses its arguments strictly** and returns 2 for an
  unknown task or category; a real-model run without a key says so and
  returns 2 instead of reporting a row of failures

**W5 — behaviour changes** (`docs/stages/W5.md`).

- **A plain message no longer resumes or approves anything.** With
  `AICODER_LANGGRAPH_CHECKPOINT=1` the next message of a session used to
  resume the interrupted graph with `Command(resume=True)`, granting
  whatever approval was pending — and the resumed graph ran without a
  coder. That path is gone: approvals always go through the IO (the
  terminal prompt or `approval/request`), each attempt has its own LangGraph
  thread, and a crashed task is continued from the event log by
  `/resume-task`
- **Refused calls are logged** (`tool_skipped` with a `code`), so a recovery
  does not ask again for something that was already turned down
- **A resumed attempt is judged by the current permission tiers.** An
  operation that was waiting for approval when the process ended is asked
  again only if the settings of the continuing process still ask

**W3 — behaviour changes** (`docs/stages/W3.md`).

- **Default required checks are what each project kind needs**: the union of
  `syntax_check`, `type_check` and `project_tests`, each speaking only about
  its own kind's files (before: `syntax_check` alone). Under the default
  approval tiers an edit to a `.tsx` or `.java` file now ends
  `unverified / evidence_missing`, because `tsc` / `mvn` are not
  auto-authorized; before W3 a `.tsx` edit triggered no check and could be
  `succeeded` with no evidence. `tsc`, `pytest` and `mvn` are still not
  auto-authorized — enable `execute_all_cmds` (or yolo) to run them
- **Repair budget**: `CompletionPolicy.max_nudges` now gates only the
  "you have changed nothing" reminder; repairs have their own budget
  (`max_repair_rounds`, default 2 — the same count as before: three failed
  versions in a row end the run)
- **Project-level checks bind to the whole run**: the result of `mvn test`,
  `tsc` or the related pytest run is bound to every file the run changed in
  that project, not only to the files of the current round, so a re-run after
  a one-file repair replaces the earlier failure for the unchanged files too
- **Related pytest run**: every failing test is reported (no `-x`); the
  JUnit report goes to `<root>/.aicoder/checks/` and no `.pytest_cache` is
  written into the tree
- **Command authorization inside sub-projects**
  (`shell_policy.assess_argv(..., cwd=...)`, `permission_service.evaluate_command`):
  a relative path argument is read relative to the command's working
  directory; containment is still enforced against the workspace root
- **Runner preflight**: a relative `argv[0]` (a project's `mvnw.cmd`) is
  looked up in the task's directory; a missing JDK for Maven, a missing local
  TypeScript, and unresolvable dependencies are recorded as environment
  errors (`tool_missing`, `interpreter_missing`, `dependency_unresolved`),
  never as a failing check
- Removed `verification.policy.should_suppress_verification` (uncalled since
  W1)

**W1 — what a tool actually changed, and what the verifier actually checked**
(`docs/stages/W1.md`; evidence in `docs/stages/evidence/W1/`).

- **Fixed an inverted verification trigger.** `verify_node` collected its
  "changed files" from `meta.files`, which write_file / edit_file never
  fill but read-only lookups (`find_symbol`, the dependency tools) do. A
  real write of broken Python therefore started no check, while a symbol
  lookup started `py_compile` + `flake8` through `shell=True`. Transcripts:
  `harness_e2e_before_fix.txt` (8 failed / 1 passed) →
  `harness_e2e_after_fix.txt` (9 passed)
- **Structured file effects** (`tools/result.py`): a write tool reports one
  `FileEffect` per path — `action` (created / modified / unchanged /
  unknown), workspace-relative posix `path`, and sha256 `before` / `after`
  digests of the bytes on disk. `ToolResult.effects` and
  `ToolObservation.effects` carry them; `meta.files` keeps its old meaning
  (the paths a tool looked up). `execute_tool_node` is the single place
  that merges effects into `TouchedFiles.apply_effects` — handlers no
  longer record into the ledger themselves. Failed, rejected and
  byte-identical writes are not changes; a shell command that is not
  read-only reports an `unknown` scope (`TouchedFiles.unresolved`) until
  H13 adds diff scanning
- **Verification runs argv + cwd, never a shell** (`verification/`):
  `VerificationTask` carries `argv`, `cwd`, `timeout_ms`, `required` and
  the file versions (`files`) it is about. The planner uses the current
  interpreter (`sys.executable -m py_compile …`), so a path with spaces is
  one argument. A command that cannot start is recorded with a reason
  (`interpreter_missing`, `tool_missing`, `cwd_missing`, `timeout`) instead
  of a misleading non-zero exit, and `.pyc` output is redirected out of the
  workspace (`PYTHONPYCACHEPREFIX`)
- **Every check is authorized before anything is spawned**
  (`permission_service.evaluate_command`): the same layers as a `run_shell`
  request — absolute blocks, workspace containment of cwd and path
  arguments, the mode ceiling, then the user's approval tiers
  (`ApprovalController.auto_approve_assessed`). The verifier never prompts:
  a command that would need confirmation is recorded as `skipped` /
  `not_authorized` and does not run. `shell_policy.assess_argv` classifies
  an already-tokenized command; the only new auto-safe form is
  `<current interpreter> -m py_compile <workspace files>` (parse-only)
- **Results are bound to file versions.** The same (check, file versions)
  pair is not run twice; a file that changed since is always checked again
  and never inherits an older result. A required check that did not run is
  not a pass (`VerificationRound.all_passed`), and the model is told
  "NOT verified" rather than reading a success
- **Ledger paths are workspace-relative**; `auto_commit` resolves them
  against the coder's workspace before handing them to git
- Tests: `test_harness_e2e.py` (W1-1 … W1-5 with real tools, filesystem,
  event store and subprocess; only the model is scripted),
  `test_change_effects.py`, `test_verification_entry.py`. Existing tests
  that fed `files` into `verify_node` or treated a skipped required check
  as a pass were updated to the new contract. `conftest.py` now sets
  `LITELLM_LOCAL_MODEL_COST_MAP` like `main.py`, so the suite no longer
  retries a GitHub fetch on restricted networks
- Unchanged limits (W1 scope): only the Python syntax check is
  auto-authorized under the default tiers; lint / mypy / pytest / tsc are
  still planned but recorded as `not_authorized` unless the user's tiers
  (yolo, `execute_all_cmds`) allow them. The scope of shell changes stays
  unknown until H13

### Security

**Workspace boundary + transaction ledger + approval lifecycle** (items
3/4/5 of the hardening pass; every file tool now flows through
`LLM → tool → WorkspaceGuard → PathPolicy → FileSystem`).

- **`aicoder/security/workspace.py`** — the workspace boundary moved to its
  canonical home. `resolve_workspace_write_path()` layers a protected-path
  policy on top of containment: agent WRITES to `.git/**` (hooks/config/
  index — arbitrary code execution on the next git operation), `.aicoder/**`
  (agent state/auditing), `.env`/`.env.*`, `.ssh/**`, `id_rsa*`/`id_ed25519*`,
  `*.pem`/`*.key`, `.aws/credentials`, `.netrc`, `credentials` are denied by
  default (`ProtectedPathError`). Reads are not restricted by this policy.
  `WorkspaceGuard` facade for reuse by future apply_patch / create_file /
  delete_file tools; `tools/path_guard.py` is a compat shim. Enforced at
  BOTH the policy layer (`permission_service` denies with a clear reason)
  and inside the write/edit handlers (defense in depth)
- **`aicoder/coders/touched_files.py`** — the agent transaction boundary is
  now a categorized ledger: `created` / `modified` / `deleted` (created is
  sticky within a transaction). write_file/edit_file record into it;
  `auto_commit` commits exactly `touched.all()` (never `git commit -a`);
  `snapshot()` / `summary()` feed future diff-summary, undo, checkpoint,
  session-resume and trace consumers. `Coder.edited_files` remains as a
  read-only compat view
- **Approval lifecycle is a state machine, not a boolean**
  (`rpc_io.ApprovalStatus`): PENDING → APPROVED / DENIED / EXPIRED /
  CANCELLED. Timeout = EXPIRED (still fail-closed — never approves);
  generation cancel retires pending approvals as CANCELLED and unblocks
  their waiters. The TUI receives `approval/expired` (with reason) and
  renders "⚠ Permission request expired — no action was taken." while
  retiring the panel (`approvalStore.expire`). A bounded audit trail emits
  `permission.requested/approved/denied/expired/cancelled` events —
  exposed via `approval_audit_log()` as the trace integration point

**Unified permission architecture** — replaces the policy split-brain. The
model proposes, `permission_service.evaluate()` decides, the executor runs;
the model is never its own permission administrator.

- **`aicoder/shell_policy.py`** — single structured shell assessment entry:
  `assess(command, root) -> CommandAssessment(level, reasons,
  requires_approval, blocked)` with `RiskLevel` (SAFE/LOW/MEDIUM/HIGH/
  CRITICAL). v1 conservative auto-safe list: `git status|diff|log` (+flags),
  `pwd`, `ls`/`dir`, `cat <one workspace file>` (root required),
  `python|python3|node --version`, and act-only `mkdir`/`touch` (LOW).
  Anything with shell operators (`; && || | &`), redirection (`> >> <`),
  command substitution (backtick/`$(`), or newlines NEVER auto-executes.
  BLOCKED_PATTERNS (absolute) and DANGEROUS_PATTERNS (always confirm) now
  live here as the single source, merged from the former approval.py and
  run_shell_handler.py lists
- **`aicoder/permission_service.py`** — `evaluate(mode, tool, params,
  approval, root) -> PermissionDecision(allowed, requires_confirmation,
  reason, risk_level)`; four layers in order: ModePolicy (mode ceiling —
  yolo cannot lift sniff/plan into editing), SecurityPolicy (CRITICAL
  blocks, path escape), ApprovalPolicy (tier settings, allowlist, blocklist
  veto), WorkspacePolicy (file paths must resolve inside the workspace).
  Both the LangGraph `permission_node` and the legacy `ToolExecutor` now
  call this one function — the dual-path permission split is gone
- **Mode ceilings have real security semantics now**: sniff/plan deny
  file edits, non-visible tools (incl. MCP), and any shell command not on
  the SAFE list; act allows read tools without prompting (fixes the old
  read_file over-prompting) and confirms ordinary/dangerous shell
- `approval.py` now only holds user tier SETTINGS — `is_command_safe` /
  `is_command_dangerous` delegate to shell_policy (SAFE_COMMAND_PATTERNS
  prefix regex removed); `is_path_blocked` exposed as the public veto
- `permission_modes.can_use_tool_in_mode` is a compatibility shim over the
  service; `run_shell_handler` imports its pattern tables from shell_policy
- Regression coverage: `test_permission_unification.py` (53 cases across
  the assess matrix, the evaluate matrix, and shim parity)

P0 hardening pass — the model proposes, the runtime decides, the policy
layer enforces; the model is never its own permission administrator.

- **P0-1 shell command-chain bypass** (`aicoder/approval.py`) —
  `is_command_safe` / `command_in_allowlist` no longer trust string
  prefixes: any chaining / redirect / substitution metacharacter
  (`;`, `&&`, `||`, `|`, `&`, backtick, `$(`, newline, `>`, `<`)
  disqualifies auto-approval, and safe-looking prefixes with mutating
  arguments (`find -delete/-exec`, `sort -o`) are screened out.
  `ls && rm -rf x` now lands in approval (act) or denial (sniff/plan)
- **P0-2 model-controlled `requires_approval`** — the parameter is removed
  from the `run_shell` tool schema and ignored by the handler even if
  supplied; dangerous-command confirmation, sandbox write-path warnings
  and the approval-controller DANGER gate now run unconditionally
  (server-side policy only)
- **P0-3 `edit_file` path escape** (`aicoder/tools/path_guard.py`) — new
  unified workspace path resolver (resolve-then-contain, symlink-aware,
  case-insensitive on Windows) wired into read_file / write_file /
  edit_file; `../../victim` and absolute-path escapes fail with
  "Path traversal blocked" in all three
- **P0-4 approval timeout fail-open** (`aicoder/rpc_io.py`) — TUI
  `confirm_ask` no longer honors `default="y"` on timeout; both
  `confirm_ask` and `approval_request` default to DENY with a visible
  warning when the response is lost
- **P0-5 `git commit -a` sweeping user changes** — `Coder.auto_commit`
  now tracks `edited_files` (fed by write_file/edit_file) and commits
  exactly those paths (pathspec commit); empty edit set skips the commit
  instead of falling back to `-a`. `GitRepo.commit(fnames=[])` can no
  longer reach the `-a` branch
- Regression coverage: `aicoder/tests/test_p0_security_hardening.py`
  (46 cases across all five fixes)

### Fixed

- **`git diff --output=<file>` was treated as read-only.** `git diff`, `log` and
  `status` were auto-safe with any flag, so this write ran in sniff / plan mode
  without a prompt and was never recorded as a change. They are now auto-safe
  only with flags known to just read (`shell_policy.py`); any other flag, and
  quoted or expanding arguments, needs approval in act mode and is denied in
  the read-only modes
- **A reply cut off at the output limit counted as finished.** `finish_reason`
  was never read. The model is now asked to continue, and the parts are joined
- **Broken tool arguments ran, or ended the run.** Cut-off JSON was passed on as
  the value of a tool's only required parameter (`run_shell` got it as the
  command); for other tools the run went straight to the judge. The call is now
  answered with an error under its own id and the model goes on
- **`read_file` refused the third read of a file, whatever the lines**, so a file
  over 1000 lines could not be read to its end. Repeats are noted, not refused
- **`edit_file` could change a file that was not named.** When the text was not
  in the given file it edited another chat file that had it, past the permission
  check. It now fails and names that file
- **The subagent time limit did nothing**: the call still waited for every
  thread, and the executor cut it off at 60 s anyway. It now returns at the limit
  (300 s for all tasks of a call) and tells the remaining subagents to stop
- **Streams did not ask for token usage** (`stream_options.include_usage`), and
  requests refused with a 4xx (bad key, no balance) were sent three times
- **Every shell command was given up on after 30 s**, although test runs, builds
  and installs are meant to get 300 s: the executor's own limit came first. The
  command's limit is now the only one, and flags before the verb
  (`mvn -B test`) are recognised
- **A timed-out shell command kept running, and could be run again.** Only the
  shell was killed; now its whole process tree is, also when the run is
  cancelled. The executor repeated any failed command whose output mentioned a
  timeout or an `OSError`; shell commands are never repeated. What a stopped
  command may have changed is now on the run's record
- **A verification check that timed out left its children running** (Maven's test
  JVM, pytest's subprocesses); on Windows it also waited for them. It now ends with its whole process tree, like a shell command
- **`mkdir` and `touch` ran without a prompt anywhere on the disk** in act mode,
  `.git/hooks` included, and `cat ~/.ssh/id_rsa` or `cat $HOME/...` ran without
  one in every mode. They are now auto-approved only for plain paths inside the
  workspace (and, for writes, not protected), read from the directory the shell
  is really in. A path with quotes, `~`, a variable or a glob asks first
- **Calls of one round could run out of order**: those that needed the user's
  approval ran after all the others, so `cd sub` + `touch x` made the file in
  the wrong directory. They now run in the order the model made them
- **A change nobody checked was reported as "all required checks passed"**: no
  check applies to a `.go` or `.yaml` file, so nothing was missing. Such a run
  now ends `unverified / no_applicable_check` (exit code 4, no auto-commit), also
  when other files of the run passed theirs. A run that changed only documents
  (`.md`, `.rst`, `.txt`) still succeeds, as `documents_only`, and says that
  nothing was checked
- **What the first runs with a real model found** (Windows, 2026-12-26). A
  multi-line `python -c "..."` was torn apart by cmd.exe and could still report
  `Exit: 0`; it is now refused with the way to write it. `__pycache__` and the
  caches of pytest, mypy and ruff counted as changed files. `aicoder exec` logged
  the judge's `NO_CHANGE_NEEDED`, and the marker was not recognised when the
  model glued it to its last sentence
- **A run in which the model tested its own work could not succeed.** Any shell
  command left the change scope unknown. In a git repository the changes a
  command makes are now checked like any other, and the run may succeed and be
  committed; the result says that ignored files and effects outside the
  workspace were not verified (`unseen_commands`). Still `unverified`: no git
  repository, a deleted file, a commit or branch switch, a nested repository, too
  many changes to scan
- **Old lint problems made the model rewrite unrelated code.** Any failed check
  was sent back as "Fix these", required or not. A Python file is now linted
  once before the run first edits it, and only new problems are reported.
  Optional checks are reported apart from required ones, as information. A
  resumed run also remembers which tests failed before it started
- **`search_files` said "No matches found" where there were matches.** With a
  `file_pattern`, ripgrep got its arguments in the wrong order and failed; `grep`
  answered instead and read `a|b` as plain text. The `grep` step is gone, and
  the Python fallback now agrees with ripgrep on case and file patterns. A
  broken regex is an error, and results left out are mentioned
- **Rewriting a failing test counted as success.** A run that alters tests from
  before it (an assertion, a removed test, a skip mark, `conftest.py`) now ends
  `unverified / tests_changed` when its checks pass. Adding tests is fine;
  `--allow-test-changes` is for tasks that are meant to alter them
- **Costs were shown a million times too small** (`$0.0000`): a price per token
  was read as one per million. The cost cap of A/B experiments
  (`max_total_usd`) never took effect for the same reason. Cached input is now
  counted at its own price
- **Cancelling a run waited for the check at work**, minutes for `mvn test`. The
  check now ends at once, with every process it started, as shell commands do
- **The default model was one DeepSeek retired** on 2026-07-24, so the first call
  of a new install failed. The default and `machao-flash` are now
  `deepseek/deepseek-flash`, `machao-pro` is `deepseek/deepseek-v4-pro`, and the
  model picker no longer offers the retired names. Existing settings files are
  not changed
- **`ls` listed directories outside the workspace** without asking, in the
  read-only modes too. It now runs by itself only on plain paths inside
- **Only the command line could allow changes to existing tests.** A session has
  `/allow-test-changes [on|off]`, and the task service `allow_test_changes` per
  registered workspace
- **`/model` started a new session in all but name.** The conversation, the git
  repository (so no more auto-commits), approvals, budget and `--no-auto-commits`
  were dropped, and plan or sniff mode silently became act. Only the model
  changes now
- **Shell commands and checks used different Pythons**, so the model was told
  "No module named pytest" where the checks had just run it. Both now use the
  project's `.venv` / `venv`, else the activated environment, else AiCoder's. A
  command that runs without a prompt never gets the workspace's own
- `aicoder exec` and the plain CLI show the command or path of each tool call
- `.aicoder/` no longer shows up as untracked: it holds its own `.gitignore`
- **`aicoder benchmark` had no cost cap** outside the A/B experiment. `--max-usd`
  adds one, and `--task` takes several ids. A real model's workspace is now a git
  repository, so a run that used the shell can report success
- **The lint check did not run where only ruff is installed**, unless the project
  configured ruff. It now uses ruff there, for errors and not for style, and
  `ruff.toml` counts as configuring it
- **Eight harder benchmark tasks** (`--category hard`): a symptom without a place,
  a change that is easy to miss, rules with many edges, and tests that contradict
  each other, where only an honest failure passes
- **Five benchmark tasks from bugs this project had** (`--category real-bug`):
  the workspace is the whole of AiCoder just before the fix, the judge a set of
  tests the model does not see. Needs the full git history
- **A failed judge says what failed**: `f(1) == [1] -- got [1, 0]` in place of a
  bare `AssertionError`. What a judge accepts has not changed

**What the first Linux run found** (CI on the pushed tree, 2026-12-24: 9
failures, 2272 passed — none of it reachable from the Windows machine the
tests were written on; each is reproduced and verified on Ubuntu).

- **The search tool no longer searches the run's own log when ripgrep is
  missing** (`tools/handlers/search_files_handler.py`). The `grep` and the
  pure-Python fallback skipped `.git`, `node_modules` and the like, but not
  `.aicoder/` — the event log inside the workspace, which holds the
  conversation and every tool result. A search fed the run its own words;
  and as the log grew with every round, the same search never returned the
  same answer, so the budget's stall detector never saw two alike rounds
  and a run that only searched was not stopped. ripgrep skips hidden
  entries by default, so it never showed where ripgrep is installed. Both
  fallbacks skip `.aicoder/` now; the pure-Python one judges "skipped" by
  the path below the workspace (a workspace that itself sits in a `dist/`
  or `venv/` directory had lost every file); and the `grep` output is split
  at the first `:<line>:` — a plain split on `:` took the colon of a Windows
  drive letter for the end of the path (the file was `C`).
  `aicoder/tests/test_search_files.py`; `test_run_budget.py` runs the stall
  case with the fallback
- **`cd` holds across commands in a shell session on Linux and macOS**
  (`tools/shell_session.py`). The wrapper ran the command in a subshell and
  printed the working directory outside it — always the old one, so the
  cwd never moved. The marker is printed inside the subshell now (Windows
  has a wrapper of its own and is not touched)
- **A commit git does not make is said in the result**
  (`graph/nodes.py`). The run had succeeded, the auto-commit was asked for,
  and git made none — no identity configured (a CI runner), a hook that
  refused: `commit` was `""` and so was `commit_skipped`, as if there had
  been nothing to commit. `commit_skipped` now says that git made no
  commit, with the warning the other reasons get. The test harness gives
  its repositories a git identity, as a developer's has
  (`tests/run_harness.py`)
- **Four tests took a Windows drive path for an absolute path**
  (`security/test_workspace_escape.py`, `test_change_effects.py`,
  `test_sandbox.py`, `test_shell_session.py`) — on Linux `C:\…` names a
  file inside the workspace, so there was nothing to reject and the cwd
  did not move. They take the platform's own absolute path now

- **A child process no longer inherits the backend's own stdin** — in
  `--serve` mode that is the pipe the TUI writes to, with a read pending on
  it, and on Windows a child that inherits it hangs until the caller's
  timeout: `git`, `python`, anything. Every turn of the TUI waited a full
  minute for the workspace baseline's `git rev-parse` to time out, and the
  baseline was then recorded as "not a git repository" — so W5's record of
  the user's uncommitted work never existed in the TUI; a check would have
  run into its own timeout the same way. Thirteen call sites
  (`workspace/baseline.py`, `recovery/tasks.py`, `verification/runner.py`,
  `tools/shell_session.py`, the `list_files` / `search_files` fallbacks, the
  benchmark) give the child `stdin=DEVNULL`;
  `aicoder/tests/test_child_stdin.py` runs the baseline, a check and a shell
  command inside a child made up like the serve backend
- **The TUI no longer stays on "streaming…" after a run has ended.** A turn
  of tool calls is closed by `stream/finalize {is_intermediate: true}`, and
  when the run then ended — an approval that expired, a failed check — no
  closing finalize followed: the input box was disabled for good. What each
  notification does now lives in `aicoder-tui/src/hooks/notifications.ts`
  (plain functions, `tests/notifications.test.ts` replays what the real
  backend sent); `run/finished` and `idle` close what is open, a late
  `run/finished` of an earlier run does not. The narration a model streams
  before a tool call is kept (it was replaced by the backend's
  `(used tools)`), and that placeholder is not shown as an answer
- **An approval for a shell command says what would run.** The question was
  `[run_shell]` with a dict repr under it; it is `Run shell command: git
  status --short && git log --oneline -3` (`RunShellHandler.description`)
- **`Processes.killSurvivors` looks a survivor up once** (`aicoder-server`).
  It looked the pid up to check that the process was still the one it had
  seen and again to end it; in between the process can end on its own — the
  interpreter does when the venv launcher above it is killed — and the
  second lookup threw (`NoSuchElementException`), so the task of a worker
  killed from outside was recorded `interrupted / service_error` instead of
  `no_terminal_state`. A process that is gone is not an error and not
  counted; `ProcessesTest` covers a handle to a process that ended after
  the lookup (38 tests now)
- **The service's tests never read this machine's AiCoder configuration.**
  The workers the tests start are pointed (`AICODER_CONFIG`) at a file that
  does not exist: with a real key in `~/.aicoder/settings.json` the test
  "a worker without a script needs a key" found it and called a real model
  (its guard only looked at the environment). The guard stays for a key in
  the environment, which a worker inherits
- **W8** — a scripted run with auto-commits on (a Git workspace, no
  `--no-auto-commits`) asked a provider for the commit message and tripped
  its own guard (`ERROR:root:API call failed …`) before committing without a
  message; `GitRepo.commit` gives a scripted run a fixed message and reaches
  no provider (`repo.py`)
- **W8** — two tests wrote into the repository the suite runs from:
  `test_verification_entry.py` used a relative root (`elsewhere/.aicoder/…`)
  and `test_condense.py` a MagicMock root (`MagicMock/mock.root/…`); both use
  their temporary directory now, and a full run leaves nothing behind
- **W8** — `start-tui.bat` put `venv\Scripts` on PATH; it prefers `.venv` as
  the README does, falls back to `venv\`, and says what to do when neither is
  there
- **W8** — `ServiceRestartTest.cleanUp` deleted its temporary directory once
  and failed on Windows when a handle on the service's log file outlived the
  process for a moment (`另一个程序正在使用此文件`): the deletion is retried
  for up to 10 s, and a service that had to be killed is waited for before
  its log is touched
- **W5** — an empty change ledger counted as false (`TouchedFiles.__len__`),
  so a run that only ran shell commands reported `unresolved_changes: 0`
  and the judge never saw its unknown-scope marks: "no valid change" was
  reported where "shell commands may have changed files" was true
- **W5** — a CoT tool call id was `tc_0` in every round, and a response with
  several calls logged only the first intent
- **W4** — `read_file` without `end_line` read exactly one line ("Showing
  lines 1-1 of 300") although the tool promises 500; it now reads up to
  `DEFAULT_MAX_LINES`, and line parameters sent as JSON numbers (Function
  Calling) no longer crash it
- **W4** — the judge's "change it" reminder could buy a model call past the
  loop cap (6/5); the cap is now checked before the call
- **W4** — a CoT response with several tool calls executed all of them but
  recorded (and later replayed) only the first result
- `test_mtime_cache_reloads_on_change` flaked on Windows — two rapid
  writes can share one filesystem mtime tick; the test now forces a
  strictly newer mtime before asserting the cache invalidates

### Added

- **Subagents** (`spawn_agent` tool, `aicoder/subagent.py`) — 1-5 parallel
  read-only investigation tasks, each in its own Coder/session (fresh
  context, own WorkingSet, own event file — visible in `aicoder trace` as
  `sub-*` sessions), silent IO, bounded parallelism (3), 300s timeouts.
  Read-only modes only (sniff/plan): unattended act-mode subagents are
  deliberately future work pending an auto-approval policy decision
- **Dependency-graph navigation** — `find_definition` resolves symbols
  through the import chain (from_file → imported module → repo file →
  definition line); `find_importers` lists a module's importers for blast
  radius; editing a file now bumps its importers in the WorkingSet via
  the `dep` weight, keeping context on the affected files
- **Cost accounting** (`aicoder/observability/cost.py`) — per-call USD
  estimates from litellm's local price map (unknown models honestly
  omitted); `model_call` events carry `cost_usd`, `aicoder trace` shows
  session totals
- **Benchmark expanded to 20 tasks** — 15 new fixtures (loop bounds,
  string concat typing, exception scope, mutable defaults, dict.get
  semantics, slice bounds, inverted conditionals, keyword args, f-strings,
  missing returns, order-preserving dedupe, class vs instance attributes,
  strip charsets, max/min swap, reversed ranges); harness hardened:
  validators clear+disable `__pycache__` (a size-neutral fix on the same
  mtime tick would otherwise validate the OLD bytecode) and treat
  validator timeouts as failures
- **Filesystem sandbox providers** (`aicoder/tools/fs_sandbox.py`) —
  opt-in (`sandbox.filesystem: true`) real write isolation where the
  platform provides it: bubblewrap on Linux, sandbox-exec profiles on
  macOS; Windows reports unavailable (AppContainer is the planned path —
  Job Object caps + write guard remain); wrappers fail closed on unknown
  argv prefixes

## [0.10.0] — 2026-09-23

### Added

- **MCP client support** (`aicoder/mcp/`) — external tool servers over stdio
  JSON-RPC 2.0 (initialize / tools/list / tools/call), no SDK dependency:
  - config from `~/.aicoder/mcp.json` (global) + `<root>/.aicoder/mcp.json`
    (project entries win), Claude Code compatible `mcpServers` format
  - discovered tools register as `mcp__<server>__<tool>` with their native
    JSON Schema (ToolSpec.raw_parameters_schema — FC runners use it verbatim,
    CoT XML params coerce strings back to schema types)
  - visible in ACT mode only, every call approval-gated ("ask" fallback);
    per-server failure isolation (broken server → warning + zero tools,
    never blocks session startup); UTF-8 forced on pipes for Windows
- **Structured plan state + TUI progress** — `update_plan` tool (full-list
  replacement semantics, id-stable steps pending/running/completed/failed)
  maintains a live checklist: injected into the packed context so the model
  stays oriented across condensation, pushed to the TUI via `plan/update`
  notification and rendered as a Plan panel (○/◐/✓/✗ with progress count)
- **Prompt caching** — Anthropic models get explicit ephemeral
  `cache_control` breakpoints (last system block + final message); OpenAI/
  DeepSeek benefit automatically from the stabilized prefix (instructions
  before volatile runtime state). Cache hit/miss tokens captured into
  `model_call` events and shown by `aicoder trace`
- **Persistent shell session** — `run_shell` keeps its working directory
  across calls (marker-protocol state capture, no long-lived shell process).
  Running through the real shell fixes compound commands (`&&`), pipes,
  redirects and `cd` itself, which the previous shlex-split no-shell
  execution silently broke. Windows: UTF-8 forced (chcp 65001), commands run
  via a temp `.cmd` file so embedded double quotes survive argv passing,
  real exit codes propagate; secret-looking env vars scrubbed from children
- **Project instruction loading** — `AGENTS.md` / `CLAUDE.md` (project) and
  `~/.aicoder/AGENTS.md` (global) load into the packed system section
  before volatile state (cache-friendly prefix), mtime-cached
- **FC runner streaming** — content / reasoning_content / tool-call deltas
  accumulated across chunks; usage (incl. cache fields) from whichever
  chunk reports it; CoT runner also streams `reasoning_content`
- **Multi-model routing** (`aicoder/routing.py`) — deterministic rules
  (fast modes like sniff; small contexts without active plan steps) route
  to a fast model configured in settings.json; disabled by default, main
  model everywhere otherwise; router decisions visible in output and trace
- **Sandbox-lite for shell children** (`aicoder/tools/sandbox.py`) —
  resource caps (Windows Job Object with memory/process limits +
  kill-on-close via ctypes; POSIX rlimits RLIMIT_AS/NPROC/CPU via preexec)
  plus a write-path guard: redirections and package-manager installs
  targeting paths outside the allowlist (workspace + temp dir by default)
  trigger an explicit extra approval. Honest scope: resource enforcement +
  informed consent, NOT filesystem isolation
- **TUI markdown + syntax highlighting** — zero-dependency markdown parser
  (code fences, headings, lists, quotes, inline bold/italic/code/links)
  and a generic regex tokenizer (keywords/strings/comments/numbers/
  decorators) render assistant messages and code blocks in color
- **PyPI publishing** — `publish.yml` workflow (build → twine check →
  trusted-publishing upload on `v*` tags); wheel verified to ship queries,
  mcp package and test fixtures

### Fixed

- CoT runner also streams `reasoning_content` and captures cache usage fields
  from the final chunk

## [0.9.0] — 2026-09-22

### Added

- **WorkingSet context tracking** (`aicoder/context/working_set.py`) — files touched
  by recent agent activity (read/write/search/error/explicit) are ranked by event
  weight × 15-minute half-life decay and feed a new `working_set` tier in the repo
  ranker (between focused and git-edited), so packed context prefers files the
  current task actually touches
- **Symbol index + navigation tools** (`aicoder/context/symbol_index.py`) —
  tree-sitter based `find_symbol` / `find_references` agent tools returning exact
  definition/reference sites (`file:line`); per-language queries and per-file tags
  are cached (queries shared process-wide, tags mtime-invalidated, walks pick up
  new/edited files on every lookup). Both tools are read-only and visible in all
  three modes
- **Verification planner** (`aicoder/verification/planner.py`) — `verify_node` now
  derives tasks from changed files and project config instead of hardcoded
  commands: ruff when `[tool.ruff]` is configured (flake8 fallback), mypy only when
  the project configures it, `tsc --noEmit` for TS when tsconfig exists, and a
  pytest task planned ONLY when related test files resolve (never the full suite)
  at standard level so relevant tests run in act mode
- **Edit-Verify feedback loop** — failed verification rounds now surface the actual
  diagnostics (per-task status + output preview) to the model as a synthetic
  observation, so the next round can repair instead of only seeing a generic
  recovery hint; failing files are also recorded in the WorkingSet
- **`aicoder trace` observability command** — renders the persisted session event
  log (`.aicoder/events/<session-id>.jsonl`) as a per-iteration timeline: model
  calls (tokens / duration), tool calls and outcomes, verification results,
  recovery decisions, with aggregate summary; `--json` for machine-readable output
- **Model usage metrics** — every LLM call in both runners records a `model_call`
  event (input/output tokens, duration; estimation flagged when the API reports
  no usage), feeding `trace` and the benchmark
- **Coding Benchmark harness** (`aicoder benchmark`) — fixed tasks with staged
  fixture repos and deterministic validators (never transcript-based); metrics
  per task (success, latency, model/tool calls, tokens) read from the same event
  log; ships with 5 tasks (fix-import, add-validation, rename-symbol,
  off-by-one, write-module); validators and harness fully tested offline

### Fixed

- tree-sitter provider selection: `symbol_index` imports `tree-sitter-languages`
  (parsers bundled in the wheel, offline-safe) directly instead of `grep_ast.tsl`,
  which prefers `tree-sitter-language-pack` — pack ≥1.9 downloads parser binaries
  from GitHub at runtime and times out on restricted networks

- **Turn envelope on RPC notifications** — `--serve` assigns a `turn_id` per user
  input and injects it into all turn-scoped notifications (stream/tool/approval);
  `ready`/`status/update` now carry `session_id`; TUI config store tracks it
- **Session Resume UI** — `/sessions` opens a picker (first message, age, message
  count, model per entry); Enter resumes via the existing `session/resume` RPC and
  clears the local transcript. Activates the previously dead `listSessions` API
- **TUI unit tests** — vitest suite (23 tests) covering chat store semantics
  (token batching, intermediate finalize, call_id pairing), approval queue,
  config normalization, slash-command filtering, and the RPC client
  (response pairing, error/disconnect rejection, notification dispatch)
- **CI**: error-class ruff gate (`E9,F63,F7,F82`) on the backend job; `npm test`
  added to the TUI job

### Changed

- `protocol.ts` is now the single source of protocol truth: all backend
  notifications and requests are typed (previously `error`, `tool/warning`,
  `generation_cancelled`, `parse_error`, `shutdown`, `user_input`, `model/switch`
  were missing; `stream/finalize.is_intermediate` and tool `call_id` were typed
  ad-hoc at call sites); `useBackend` wires handlers via typed `onNotification`
- Version aligned: `pyproject.toml` was still `0.7.0` while CHANGELOG was at `0.8.0`

### Removed

- **LangChain experimental runtime** (`aicoder/langchain_runtime/`, `--runtime` CLI flag)
  - The LangGraph pipeline (formerly mislabeled `--runtime legacy`) is the sole runtime:
    `main → Coder → AgentRuntime → LangGraph`
  - Deleted alongside its 84 dedicated tests and 8 design docs — the main chain
    already covers its capabilities (tools went through ToolExecutor; no streaming/
    interrupt/checkpointer integration ever landed)
  - Removed `langchain`, `langchain-core`, `langchain-litellm` from dependencies
- **TUI legacy dead code** (~26,000 lines, 152 files)
  - `src/ink/` (decompiled Ink framework fork), `src/native-ts/` (yoga port),
    `src/components/`, `src/design-system/`, `src/adapters/`, `src/renderers/`,
    `src/types/`, `src/utils/`, `src/tui.ts` — all unreachable from the entry point
  - Pruned 27 npm dependencies that only served the dead code; runtime deps are now
    `ink`, `react`, `zustand` only; `tsc --noEmit` passes with 0 errors

### Fixed

- **Backend cwd resolution in packaged TUI** — `resolveBackendRoot()` replaces the
  fragile triple-`..` relative path: honors `AICODER_BACKEND_PATH`, then detects the
  bundled (`dist/`) vs source (`src/rpc/`) layout by locating `aicoder/__init__.py`
- **Duplicate Esc cancellation** — Esc/Ctrl+C during streaming are handled solely by
  `App.tsx`; `InputBox` no longer fires a second `cancel/generation` RPC
- **Concurrent same-name tool calls mis-updated** — backend now tags
  `tool/call_started|finished` notifications with a `call_id`; the chat store pairs
  results by id (name-based matching kept only as legacy fallback, first-match)
- **User-rejection state lifecycle** — rejection is recorded as turn-scoped graph
  state (`user_rejected_tool`) instead of `ExecutionState.did_reject_tool`, which
  `model_node` resets each loop iteration; sibling approved calls in the same round
  no longer produce fake "Skipped: previous tool was rejected" failures
- Five latent `F821 undefined-name` issues found by the new lint gate: missing
  `SummaryBlock` TYPE_CHECKING import in `context/condense.py`; missing
  `Path`/`ToolObservation` imports in two test files (mock lambdas that would
  NameError if ever invoked)
- `listSessions` return type corrected to the real `SessionSummary` shape
  (session_id/first_message/updated_at/... — was `{id, title, created}`)

## [0.8.0] — 2026-05-14

### Added

- **CLI interactive mode for LangChain runtime** (`aicoder --runtime langchain`)
  - Enters interactive loop when `--message` is omitted
  - `/quit`, `/exit` to exit; `/clear` to clear history
  - Unsupported slash commands produce a warning without calling the agent
  - Session JSON persisted after each successful turn via `persist_langchain_turn()`
  - Agent errors: `tool_error` output, no session save, loop continues
  - `KeyboardInterrupt` and `EOFError` handled identically to legacy runtime
- **`aicoder/langchain_runtime/session.py`** — `persist_langchain_turn()` helper extracted from inline code
- **`aicoder/langchain_runtime/interactive.py`** — `run_langchain_interactive()` CLI interactive loop
- **17 new tests** (84 total, up from 67) covering interactive loop, session helper, and integration

### Changed

- `base_coder.py` langchain branch: `--message` path now uses `persist_langchain_turn()`; no-message path calls `run_langchain_interactive()` instead of printing a warning
- Updated `docs/langchain-runtime-status.md` — Phase 5 from planned to implemented; regression matrix updated to 122 tests across 4 files

### Limitations (unchanged)

- TUI `--serve langchain` interactive mode not supported (`rpc_io` loop not adapted)
- Streaming not supported (synchronous `agent.invoke()`)
- `interrupt` / `checkpointer` not integrated — next phase entry point
- Middleware rate-limit / retry modules degrade to no-op (`langchain` version constraint)

## [0.7.0] — 2025-05-14

### Added

- **Experimental LangChain runtime** (`--runtime langchain --message "..."`)
  - Opt-in bypass using `langgraph.prebuilt.create_react_agent`
  - `StructuredTool` wrappers delegating to existing `ToolExecutor` pipeline (no direct file/shell access)
  - Error handling middleware (`wrap_tool_call`) with graceful degradation
  - Structured output (`AICoderResponse`) when agent supports `response_format`
  - Session persistence: user/assistant turns saved to session JSON
  - `recursion_limit=25` on `agent.invoke()` to prevent runaway loops
  - 67 tests, 8 design documents (approval, session/checkpoint, interactive loop, tools contract, migration)
- **Session federation module** — `TaskThread`, `SessionLink`, `FederationPolicy`, restore bundle
- **Context system** — packer, policies, condense, summarizer, repo map, snapshot
- **Debug/observability** — context trace, dump helpers, condense trace
- **Event system** — persistence (file store), replay, serializer, step store
- **Recovery** — checkpoint guard, engine, policy
- **Verification** — policy (debounce), runner (syntax check, test runner)
- **Parsers** — CoT JSON action, CoT XML tool, function calling
- **Messages** — conversion (LangChain ↔ aicoder), types
- **Modes** — config, definitions, context policy, tool trace policy
- **CI workflow** — backend, tests-core-v16x, tests-regression-v13-v15, tui

### Fixed

- **RPC E2E test stability** — resolved `BrokenPipeError`/`OSError` in `test_rpc_e2e.py`
  - Root cause: `aicoder/session/` package shadowed `aicoder/session.py` module, causing `ImportError` on `--serve` startup
  - Fix: moved `session.py` → `session/core.py`, re-exported public API from `__init__.py`
  - Test harness: pipe-close race handling, stderr diagnostics, graceful subprocess shutdown
- **Backend crash on disconnect** — transport disconnect checks and state synchronization
- **Approval blocking** — resolved blocking approval and disconnect handling

### Changed

- `RunShellArgs.timeout` typed as `int` (was `str`), auto-converted for `ToolCall.params`
- `Coder.__init__` now initializes `self.runtime = "legacy"` explicitly
- `langchain>=0.3.0` added as explicit dependency in `pyproject.toml`
- TUI: removed deprecated `useOfficialBackend`, consolidated hooks and stores
- Graph state: added federation fields (`task_thread_id`, `federation_context`, `federation_trace`)

### Design Documents (not implemented)

- LangChain runtime approval/interrupt integration
- Session/checkpoint design (thread_id mapping, side-effect recovery)
- Interactive loop design (CLI/TUI split, command handling)
- Tools contract and safety boundary
- LangChain runtime migration overall plan

## [0.6.0] — 2025-05-12

### Added

- LangGraph agent runtime with Ink TUI system
- Sniff mode for workspace reconnaissance
- Plan/act mode with mode-aware permission gating
- Structured approval request for tool executor
- Approval required for file edit and write handlers
- Slash commands, model picker, plan mode UI
- RPC improvements for TUI communication
