"""Gateway pool: one muse-cli connection per in-flight turn."""
import queue as queue_mod

from . import muse_api  # noqa: F401  (puts muse-cli on sys.path)
from muse_cli.cli import connect
from muse_cli.gateway import AuthError, GatewayError

from .common import safe_delta
from .errors import BridgeError


class GatewayPoolMixin:
    def _new_gateway(self):
        try:
            if self._gateway_factory is not None:
                return self._gateway_factory()
            return connect(self.cfg)
        except BridgeError:
            raise
        except AuthError as e:
            raise BridgeError(503, f"muse-cli auth error: {e} "
                                   "(re-run `muse-cli auth export`)", "auth_error") from e
        except (GatewayError, TimeoutError) as e:
            raise BridgeError(502, f"could not connect to Muse gateway: {e}",
                              "gateway_error") from e

    def _acquire_gateway(self, on_delta=None):
        while True:
            try:
                return self._idle_gateways.get_nowait()
            except queue_mod.Empty:
                pass
            with self._pool_lock:
                create = self._gateway_count < self.max_concurrent
                if create:
                    self._gateway_count += 1
            if create:
                try:
                    return self._new_gateway()
                except BaseException:
                    with self._pool_lock:
                        self._gateway_count -= 1
                    raise
            try:
                return self._idle_gateways.get(timeout=0.5)
            except queue_mod.Empty:
                if on_delta is not None:
                    safe_delta(on_delta, None)

    def _release_gateway(self, gw, broken=False):
        if gw is None:
            return
        if broken:
            try:
                gw.close()
            except Exception:
                pass
            with self._pool_lock:
                self._gateway_count -= 1
        else:
            self._idle_gateways.put(gw)

    def _drop(self):
        while True:
            try:
                gw = self._idle_gateways.get_nowait()
            except queue_mod.Empty:
                break
            try:
                gw.close()
            except Exception:
                pass
            with self._pool_lock:
                self._gateway_count -= 1
