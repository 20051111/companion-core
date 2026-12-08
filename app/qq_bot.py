"""QQ gateway entry point: assemble the core and run the OneBot adapter."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.qq_gateway import QQGateway
from app.cli_chat import _configure_logging, build_core
from app.config import ConfigError, load_config
from app.context_builder import ContextBuildError
from app.core import CoreError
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
            gateway = QQGateway(core, core.config)
            rc = 0
            try:
                rc = gateway.run()
            except KeyboardInterrupt:
                gateway.stop()
        return rc
    except (ConfigError, ContextBuildError, CoreError, StoreError, OSError) as exc:
        sys.stderr.write(f"启动失败：{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
