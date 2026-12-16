"""Protocol constants and small shared helpers."""
import hashlib
from datetime import datetime
from datetime import timezone

from .errors import ClientGone


PROTOCOL = 1


LOOPBACK = {"127.0.0.1", "::1", "localhost"}


MAX_PROMPT_BYTES = 48000


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha(text):
    return hashlib.sha256(str(text).encode()).hexdigest()[:16] if text else ""


def safe_delta(on_delta, suffix):
    try:
        on_delta(suffix)
    except ClientGone:
        raise
    except (BrokenPipeError, ConnectionResetError) as e:
        raise ClientGone() from e


def usage(prompt_text, completion_text):
    est = lambda t: max(1, len(t) // 4) if t else 0  # noqa: E731 ~chars/4
    p, c = est(prompt_text), est(completion_text)
    return {"inputTokens": p, "outputTokens": c, "totalTokens": p + c,
            "prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}
