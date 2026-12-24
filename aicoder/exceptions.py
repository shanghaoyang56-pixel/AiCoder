"""Project-level exception hierarchy."""


class AiCoderError(Exception):
    """Base exception for all AiCoder errors."""


class ConfigError(AiCoderError):
    """Raised for invalid configuration (missing API keys, malformed JSON, etc.)."""


class LLMError(AiCoderError):
    """Raised when the LLM API call fails after all retries are exhausted."""

    def __init__(self, model: str, message: str):
        self.model = model
        super().__init__(f"[{model}] {message}")


def is_retryable_llm_error(err: Exception) -> bool:
    """May the same request succeed if it is simply sent again?

    A 4xx answer (bad key, no balance, unknown model, malformed request) will
    be the same next time, except for timeouts, conflicts and rate limits.  An
    error without an HTTP status (a dropped connection) is worth a retry.
    """
    status = getattr(err, "status_code", None)
    if not isinstance(status, int):
        return True
    return not 400 <= status < 500 or status in (408, 409, 425, 429)


class ToolError(AiCoderError):
    """Raised for tool execution failures."""


class RunCancelled(AiCoderError):
    """Raised inside the graph when the user cancels the run.

    The orchestrator turns it into a ``cancelled`` RunResult and persists
    the terminal event; it never reaches the user as a crash.
    """
