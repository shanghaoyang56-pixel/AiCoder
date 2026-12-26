"""search_files Handler — ripgrep 搜索，参考 Cline 的 --json + context + 按文件分组"""
import base64, fnmatch, json, os, re, subprocess, time
from .base import ToolHandler
from ..result import ToolCall, ToolResult

MAX_RESULTS = 300
MAX_OUTPUT_BYTES = 200 * 1024  # 200KB
MAX_FILE_BYTES = 1024 * 1024  # the Python fallback leaves larger files out, and says so
TIME_LIMIT = 30  # seconds

# Directories the pure Python fallback never descends into — what
# ripgrep does by default (hidden entries, gitignored trees), in plain form.
# `.aicoder` is the agent's own state inside the workspace: its event log
# holds the conversation and every tool result, so a search that includes it
# feeds the run its own words — and as the log grows with each round, the
# same search never returns the same answer, which hid every stall from the
# budget (seen on Linux CI, where ripgrep was not there to skip it).
SKIP_DIRS = (".git", ".aicoder", "node_modules", "__pycache__", ".venv", "venv", "dist", ".mypy_cache")


class SearchFilesHandler(ToolHandler):
    name = "search_files"
    requires_approval = False

    def validate_params(self, tool_call: ToolCall) -> str:
        if not tool_call.get("path"):
            return "Missing required parameter: path"
        if not tool_call.get("regex"):
            return "Missing required parameter: regex"
        return ""

    def execute(self, tool_call: ToolCall, coder) -> ToolResult:
        rel_path = tool_call.get("path")
        regex = tool_call.get("regex")
        file_pattern = tool_call.get("file_pattern", "")

        full_path = coder.abs_root_path(rel_path)
        if not os.path.isdir(full_path):
            full_path = os.path.dirname(full_path)
            if not os.path.isdir(full_path):
                return ToolResult.fail(self.name, f"Directory not found: {rel_path}")

        # 优先 ripgrep --json
        try:
            output = self._search_rg(full_path, regex, file_pattern, coder.root)
            if output is not None:
                return ToolResult.ok(self.name, output)
        except Exception:
            pass

        # 回退：Python 正则。There is no `grep` in between: it reads `a|b` or
        # `\d` differently from both, and answered "no matches" where there
        # were some — an answer the model has no way to doubt.
        try:
            return ToolResult.ok(self.name, self._search_python(full_path, regex, file_pattern, coder.root))
        except re.error as e:
            return ToolResult.fail(self.name, f"Invalid regex '{regex}': {e}")
        except Exception as e:
            return ToolResult.fail(self.name, f"Search failed: {e}")

    def _search_rg(self, full_path: str, regex: str, file_pattern: str, cwd: str) -> str | None:
        """使用 ripgrep --json 搜索；None 表示 ripgrep 没能完成搜索"""
        args = ["rg", "--json", "--max-count", str(MAX_RESULTS)]
        if file_pattern:
            args += ["--glob", file_pattern]
        args += ["-e", regex, "--", full_path]

        # ripgrep writes UTF-8 whatever the locale is (a Chinese Windows
        # would decode it as GBK)
        result = subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace",
                                cwd=cwd, timeout=TIME_LIMIT, stdin=subprocess.DEVNULL)
        if result.returncode > 1:
            return None

        results_by_file: dict[str, list[tuple[int, str]]] = {}
        # not splitlines(): JSON leaves U+2028 and its like unescaped
        for line in result.stdout.split("\n"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "match":
                data = obj["data"]
                path = os.path.relpath(_rg_text(data["path"]), cwd)
                results_by_file.setdefault(path, []).append(
                    (data["line_number"], _rg_text(data["lines"]).rstrip()))
        return _render(results_by_file, regex, file_pattern)

    def _search_python(self, full_path: str, regex: str, file_pattern: str, cwd: str) -> str:
        """纯 Python 回退。Raises ``re.error`` for a pattern Python cannot read."""
        pattern = re.compile(regex)  # case-sensitive, as ripgrep is
        wanted = _glob_filter(file_pattern)
        results_by_file: dict[str, list[tuple[int, str]]] = {}
        count = too_large = 0
        deadline = time.monotonic() + TIME_LIMIT
        notes = []

        for path in _files_below(full_path):
            if count >= MAX_RESULTS:
                break
            if time.monotonic() > deadline:
                notes.append(f"[Stopped after {TIME_LIMIT}s: not every file was searched — narrow the path]")
                break
            rel = os.path.relpath(path, cwd)
            if not wanted(rel):
                continue
            try:
                if os.path.getsize(path) > MAX_FILE_BYTES:
                    too_large += 1
                    continue
                with open(path, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            if "\0" in text:
                continue  # binary
            for number, line in enumerate(text.split("\n"), 1):
                if pattern.search(line):
                    results_by_file.setdefault(rel, []).append((number, line.rstrip()))
                    count += 1
                    if count >= MAX_RESULTS:
                        break
        if too_large:
            notes.append(f"[{too_large} file(s) over {MAX_FILE_BYTES // 1024}KB were not searched]")
        return _render(results_by_file, regex, file_pattern, notes)


def _rg_text(field: dict) -> str:
    """ripgrep gives ``text``, or base64 ``bytes`` for what is not UTF-8."""
    if "text" in field:
        return field["text"]
    return base64.b64decode(field["bytes"]).decode("utf-8", errors="replace")


def _files_below(root: str):
    # by the names below the root, not the whole path: a workspace that itself
    # sits in a `dist/` or `venv/` has files like any other
    for folder, subfolders, names in os.walk(root):
        subfolders[:] = sorted(d for d in subfolders if d not in SKIP_DIRS)
        for name in sorted(names):
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                yield path


def _glob_filter(file_pattern: str):
    """``--glob`` of ripgrep, as far as a search needs it: a pattern without a
    slash is about the file name, ``{a,b}`` lists alternatives, ``!`` excludes."""
    if not file_pattern:
        return lambda rel: True
    exclude = file_pattern.startswith("!")
    globs = [g.lstrip("/") for g in _expand_braces(file_pattern.lstrip("!"))]

    def matches(rel: str) -> bool:
        rel = rel.replace("\\", "/")
        name = rel.rsplit("/", 1)[-1]
        found = any(
            fnmatch.fnmatchcase(rel if "/" in g else name, g)
            or ("**/" in g and fnmatch.fnmatchcase(rel, g.replace("**/", "")))
            for g in globs
        )
        return found != exclude

    return matches


def _expand_braces(pattern: str) -> list[str]:
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    return [
        full for option in m.group(1).split(",")
        for full in _expand_braces(pattern[:m.start()] + option + pattern[m.end():])
    ]


def _render(results_by_file: dict[str, list[tuple[int, str]]], regex: str, file_pattern: str,
            notes: list[str] | None = None) -> str:
    """The matches grouped by file; whatever was left out is said."""
    notes = list(notes or [])
    where = f" in files matching '{file_pattern}'" if file_pattern else ""
    total = sum(len(matches) for matches in results_by_file.values())
    if not total:
        return "\n".join([f"No matches found for '{regex}'{where}", *notes])

    parts: list[str] = []
    size = shown = 0
    for path, matches in results_by_file.items():
        lines = []
        for number, text in matches[:MAX_RESULTS - shown]:
            line = f"|{number:>5}: {text}\n"
            size += len(line.encode("utf-8", "replace"))
            if size > MAX_OUTPUT_BYTES:
                break
            lines.append(line)
        if lines:
            parts += [f"{path}\n|----\n", *lines, "|----\n\n"]
            shown += len(lines)
        if size > MAX_OUTPUT_BYTES:
            notes.insert(0, f"[Results truncated at {MAX_OUTPUT_BYTES // 1024}KB limit]")
            break
        if shown >= MAX_RESULTS:
            notes.insert(0, f"[Showing first {MAX_RESULTS} results — there may be more]")
            break
    return "\n".join(["".join(parts) + f"\nFound {total} matches for '{regex}'{where}", *notes])
