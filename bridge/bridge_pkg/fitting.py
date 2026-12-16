"""Prompt assembly and fitting to the 48 KB Noise-frame budget."""
import json

from .common import MAX_PROMPT_BYTES
from .prompt_text import MIDDLE_TRUNCATED_NOTE, SYSTEM_TRUNCATED_NOTE


def build_prompt(prefix, system_text, body):
    """Order: guideline/spec, system (plain, header stripped), delta."""
    return "\n\n".join(p for p in (prefix, system_text, body) if p)


def build_prompt_fitted(prefix, system_text, body):
    """Fit to the 48 KB Noise-frame budget: shrink system head+tail
    first, then the delta body middle, then the guideline prefix."""
    while True:
        prompt = build_prompt(prefix, system_text, body)
        size = len(json.dumps(prompt).encode())
        if size <= MAX_PROMPT_BYTES:
            return prompt
        excess = size - MAX_PROMPT_BYTES + 100
        if system_text:
            keep = max(0, len(system_text) - excess)
            head = keep * 2 // 3
            tail = keep - head
            system_text = (system_text[:head] + SYSTEM_TRUNCATED_NOTE
                           + ("\n" + system_text[-tail:] if tail else ""))
            continue
        if len(body) > len(MIDDLE_TRUNCATED_NOTE) + 20:
            keep = max(0, len(body) - excess)
            head, tail = keep // 2, keep - keep // 2
            body = body[:head] + MIDDLE_TRUNCATED_NOTE + (body[-tail:] if tail else "")
            continue
        if prefix:
            keep = max(0, len(prefix) - excess - 32)
            prefix = prefix[:keep] + "\n[bridge note truncated]\n[/Bridge note]"
            continue
        return prompt[:MAX_PROMPT_BYTES]
