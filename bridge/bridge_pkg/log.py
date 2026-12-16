"""Backend log line on stderr (metadata only, never contents)."""
import sys
import threading
import time


_LOG_LOCK = threading.Lock()


def log(message):
    """One dedicated backend log line on stderr: [HH:MM:SS] muse-bridge: ...

    Routine successful /health probes are not logged; turn lifecycle,
    toolcall parsing, nudges and errors are. Prompt/reply contents are
    never logged, only sizes and metadata.
    """
    stamp = time.strftime("%H:%M:%S")
    with _LOG_LOCK:
        sys.stderr.write(f"[{stamp}] muse-bridge: {str(message).rstrip()}\n")
        sys.stderr.flush()
