"""Delta-protocol bridge implementation, split into small modules.

muse_api/gateway_patch: muse-cli import + chunked Noise send patch.
errors/log/common: shared errors, log line, protocol constants.
agents_md/delta/tools/tool_spec/tool_validate/prompt_text/fitting:
request parsing and prompt construction.
toolcall_parse/reply_rules: reply classification.
gateway_pool/sessions/reply/turn: MuseBridge (mixins).
http_server: HTTP/SSE surface.
"""
from . import gateway_patch  # noqa: F401  (applies the send patch on import)
