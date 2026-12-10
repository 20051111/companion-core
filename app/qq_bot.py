"""QQ gateway entry point: assemble the core and run the OneBot adapter."""

import logging
import signal
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.qq_gateway import QQGateway
from app.cli_chat import _configure_logging, build_core
from app.config import ConfigError, load_config
from app.context_builder import ContextBuildError
from app.core import CoreError
from app.session_digest import run_session_digest
from app.store import StoreError

logger = logging.getLogger(__name__)


def _register_stop_signals(gateway: QQGateway) -> None:
    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGBREAK", None)):
        if sig is not None:
            try:
                signal.signal(sig, lambda *_: gateway.stop())
            except (ValueError, OSError, RuntimeError):
                pass  # A non-main thread or platform may not support registration.


def main() -> int:
    try:
        cfg = load_config("config.yaml")
        if not cfg.qq.enabled:
            sys.stdout.write("QQ 网关未启用（qq.enabled=false）\n")
            return 0
        core = build_core()
        with core.store:
            _configure_logging(core.config.logging)
            gateway = QQGateway(core, core.config)
            _register_stop_signals(gateway)
            rc = 0
            shutdown_completed = False
            try:
                rc = gateway.run()
                shutdown_completed = True
            except KeyboardInterrupt:
                gateway.stop()
                shutdown_completed = True
            finally:
                if shutdown_completed:
                    try:
                        run_session_digest(core)
                    except Exception:
                        logger.warning("生成近况摘要失败", exc_info=True)
        return rc
    except (ConfigError, ContextBuildError, CoreError, StoreError, OSError) as exc:
        sys.stderr.write(f"启动失败：{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
