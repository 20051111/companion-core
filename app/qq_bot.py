"""QQ gateway entry point: assemble the core and run the OneBot adapter."""

import sys
from collections.abc import Sequence
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.qq_gateway import QQGateway
from app.async_worker import AsyncWorker
from app.cli_chat import (
    _bind_profile_backup,
    _configure_logging,
    _parse_config_arg,
    _start_purify_drain_timer,
    build_core,
)
from app.config import ConfigError, load_config
from app.context_builder import ContextBuildError
from app.core import CoreError
from app.session_digest import start_idle_digest
from app.store import StoreError


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config_arg = _parse_config_arg(argv, description="Companion Core QQ 网关入口")
        config_path = Path(config_arg).resolve() if config_arg else None
        cfg = (
            load_config("config.yaml")
            if config_path is None
            else load_config(config_path, repo_root=config_path.parent)
        )
        if not cfg.qq.enabled:
            sys.stdout.write("QQ 网关未启用（qq.enabled=false）\n")
            return 0
        core = build_core() if config_path is None else build_core(config_path)
        with core.store:
            _configure_logging(core.config.logging)
            host = getattr(core, "mod_host", None)
            if host is not None:
                host.call_hook("on_process_start")
            gateway = QQGateway(core, core.config)
            # Real gateways expose coordinator.is_busy; test doubles without it degrade to "not busy".
            is_busy = getattr(getattr(gateway, "coordinator", None), "is_busy", None)
            async_enabled = bool(getattr(getattr(core.config, "async_worker", None), "enabled", False))
            digest_stop = None if async_enabled else start_idle_digest(core, is_busy=is_busy)
            worker = AsyncWorker(core, is_busy=is_busy)
            _bind_profile_backup(core, worker)
            pager = getattr(core, "pager", None)
            timer_stop = None if (async_enabled or pager is None) else _start_purify_drain_timer(pager)
            rc = 0
            try:
                worker.start()
                rc = gateway.run()
            except KeyboardInterrupt:
                gateway.stop()
            finally:
                if timer_stop is not None:
                    timer_stop.set()
                if digest_stop is not None:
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
