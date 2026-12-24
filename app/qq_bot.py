"""QQ gateway entry point: assemble the core and run the OneBot adapter."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.qq_gateway import QQGateway
from app.async_worker import AsyncWorker
from app.cli_chat import (
    _bind_profile_backup,
    _configure_logging,
    _start_purify_drain_timer,
    build_core,
)
from app.config import ConfigError, load_config
from app.context_builder import ContextBuildError
from app.core import CoreError
from app.session_digest import start_idle_digest
from app.store import StoreError


def main() -> int:
    try:
        cfg = load_config("config.yaml")
        if not cfg.qq.enabled:
            sys.stdout.write("QQ 网关未启用（qq.enabled=false）\n")
            return 0
        core = build_core()
        with core.store:
            _configure_logging(core.config.logging)
            host = getattr(core, "mod_host", None)
            if host is not None:
                host.call_hook("on_process_start")
            gateway = QQGateway(core, core.config)
            # Real gateways expose coordinator.is_busy; test doubles without it degrade to "not busy".
            is_busy = getattr(getattr(gateway, "coordinator", None), "is_busy", None)
            digest_stop = start_idle_digest(core, is_busy=is_busy)
            worker = AsyncWorker(core, is_busy=is_busy)
            _bind_profile_backup(core, worker)
            pager = getattr(core, "pager", None)
            timer_stop = _start_purify_drain_timer(pager) if pager is not None else None
            rc = 0
            try:
                worker.start()
                rc = gateway.run()
            except KeyboardInterrupt:
                gateway.stop()
            finally:
                if timer_stop is not None:
                    timer_stop.set()
                digest_stop.set()
                worker.stop()
                if host is not None:
                    core.lifecycle("on_session_end", ())
                    core.lifecycle("on_process_stop", ())
        return rc
    except (ConfigError, ContextBuildError, CoreError, StoreError, OSError) as exc:
        sys.stderr.write(f"启动失败：{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
