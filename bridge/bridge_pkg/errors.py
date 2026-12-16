"""Bridge error types."""


class BridgeError(RuntimeError):
    def __init__(self, status, message, code="server_error", retryable=False):
        super().__init__(message)
        self.status, self.code = status, code
        # True only when the prompt provably never reached Muse, so the
        # turn may be retried on a fresh gateway without duplicating it.
        self.retryable = retryable


class BridgeTimeout(BridgeError):
    def __init__(self, message, partial=""):
        super().__init__(504, message, "timeout")
        self.partial = partial


class ClientGone(Exception):
    pass
