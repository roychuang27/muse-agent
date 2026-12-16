"""Reply settle timings and dangling/phantom-action classification."""
import re


TOOLCALL_PATH_SUFFIXES = ("task.json", "toolcall.json")


# Fallback quiet waits, used only when a reply carries no trailing
# `message_end` dispatch. They are deliberately long: the marker makes
# the normal round finish immediately, so these thresholds only trade
# latency on a forgotten marker against cutting off a late follow-up
# bubble whose dispatch would then never run.
SETTLE_QUIET = 45


SETTLE_QUIET_DANGLING = 90


TOOLCALL_GRACE = 30


FILE_GRACE = 3


PHANTOM_MAX_NUDGES = 2


PHANTOM_MIN_REMAINING = 30


def _looks_dangling_leadin(text):
    s = (text or "").rstrip()
    return bool(s) and (s.endswith(":") or s.endswith("...") or s.endswith("…"))


_PHANTOM_STRONG_RES = tuple(re.compile(p, re.I) for p in (
    r"\b(?:already\s+)?(?:launched|started|spawned|delegated|kicked off|"
    r"dispatched|sent off)\b[^.!?\n]{0,80}\b(?:subagents?|explorers?|"
    r"agents?|tasks?|search(?:es)?|checks?|investigations?|audits?)\b",
    r"\b(?:subagents?|explorers?|agents?|tasks?)\b[^.!?\n]{0,60}"
    r"\b(?:launched|started|spawned|running|working|underway|in progress)\b",
    r"\b(?:running|working|waiting|underway|in progress)\b[^.!?\n]{0,40}"
    r"\bin the background\b",
    r"\bin the background\b[^.!?\n]{0,40}\b(?:running|working|waiting)\b",
    r"\bwaiting (?:for|on)\b[^.!?\n]{0,60}\b(?:subagents?|explorers?|"
    r"agents?|results?|background)\b",
    r"\bi(?:'ll| will)\s+(?:report|synthesize|follow up|update you|"
    r"let you know|check back|get back|wait|continue)\b",
    r"\b(?:once|when)\s+(?:it|they|that|those|the\s+\w+)\s+"
    r"(?:returns?|reports?|finish(?:es)?|completes?|comes? back|"
    r"is done|are done)\b",
))


_PHANTOM_OPENING_RE = re.compile(
    r"^\s*(?:checking|reading|launching|running|searching|inspecting|"
    r"delegating|spawning|starting)\b", re.I)


_PHANTOM_COMPLETED_RE = re.compile(
    r"\b(?:found|shows?|showed|reveals?|indicates?|confirms?|completed|"
    r"finished|returned|concluded|results?)\b", re.I)


def _looks_phantom_action(text):
    """Zero-call tools-mode reply claiming/promising local or background
    action no fenced block causes. Questions, quoted/fenced material,
    and past completed work with results are legitimate finals."""
    s = (text or "").strip()
    if not s or s.endswith("?"):
        return False
    s = re.sub(r"```.*?```", " ", s, flags=re.S)
    s = re.sub(r"```.*\Z", " ", s, flags=re.S)
    s = "\n".join(ln for ln in s.splitlines() if not ln.lstrip().startswith(">"))
    s = re.sub(r'"[^"]*"|“[^”]*”', " ", s).strip()
    if not s:
        return False
    short = len(s) < 800
    scan = s if short else s.rsplit("\n\n", 1)[-1].strip()
    if not scan or len(scan) >= 800:
        return False
    strong = any(rx.search(scan) for rx in _PHANTOM_STRONG_RES)
    if strong:
        future = any(rx.search(scan) for rx in _PHANTOM_STRONG_RES[3:])
        if _PHANTOM_COMPLETED_RE.search(scan) and not future:
            return False
        return True
    if short and _PHANTOM_OPENING_RE.match(scan):
        first_sentence = re.split(r"[.!?]", scan, maxsplit=1)[0]
        return not _PHANTOM_COMPLETED_RE.search(first_sentence)
    return False


def _reply_relation(ev, payload):
    from muse_cli.cli import reply_relation
    return reply_relation(ev, payload)
