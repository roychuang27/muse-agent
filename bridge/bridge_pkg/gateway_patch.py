"""Chunked Noise-envelope send patch for muse-cli's Gateway."""
import os
import struct

from . import muse_api  # noqa: F401  (puts muse-cli on sys.path)
from muse_cli import gateway as _gwmod


# muse-cli sends each request as ONE Noise frame (<=65535 bytes) and never
# chunks, so any attachment bigger than ~48KB fails with
# NoiseInvalidMessage. The receive side already reassembles chunked
# frames; mirror that on send (probed live in muse-openai-api).
def _chunked_send_envelope(self, service_id, frame_bytes):
    outer = _gwmod.ServiceRequest(service=service_id, payload=frame_bytes).SerializeToString()
    chunk_id = struct.unpack("<q", os.urandom(8))[0]
    size = 60000
    parts = [outer[i:i + size] for i in range(0, len(outer), size)] or [b""]
    with self._send_lock:
        for idx, part in enumerate(parts):
            fr = _gwmod.NoiseTransportFrame(chunk_id=chunk_id, chunk_index=idx,
                                            total_chunks=len(parts), payload=part)
            self.ws.send_bytes(bytes(self.noise.encrypt(fr.SerializeToString())))


if not getattr(_gwmod.Gateway, "_bridge_chunked_send", False):
    _gwmod.Gateway._send_envelope = _chunked_send_envelope
    _gwmod.Gateway._bridge_chunked_send = True
