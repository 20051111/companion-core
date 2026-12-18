"""routine_keeper 宿主入口。绑定期只接收句柄，进程启动后才读写清单。"""

import logging
from pathlib import Path

from . import commands
from .runtime import Runtime

MOD_NAME = 'routine_keeper'
COMMAND_NAME = commands.COMMAND_NAME
USAGE = commands.USAGE
logger = logging.getLogger(__name__)
_runtime: Runtime | None = None


def find_repo_root(source: Path) -> Path | None:
    for parent in source.resolve().parents:
        if (parent / 'ARCHITECTURE.md').is_file() and (parent / 'config.example.yaml').is_file():
            return parent
    return None


def _invoke(method, *args, default=None):
    """宿主先绑定、后启动；停止后迟到的回合不应重新创建运行态。"""
    global _runtime
    try:
        if _runtime is None:
            if not (method.startswith('bind_') or method == 'start'):
                return default
            _runtime = Runtime()
        return getattr(_runtime, method)(*args)
    except Exception as exc:
        logger.warning('routine_keeper: %s failed (%s)', method, type(exc).__name__)
        return default


def bind_view(view):
    _invoke('bind_view', view)


def bind_peer(peer):
    _invoke('bind_peer', peer)


def bind_rules(handle):
    _invoke('bind_rules', handle)


def bind_host_turn(handle):
    _invoke('bind_host_turn', handle)


def bind_background_client_factory(factory):
    _invoke('bind_background_client_factory', factory)


def bind_fast_worker(submit):
    _invoke('bind_fast_worker', submit)


def _command(args):
    return commands.handle_command(_runtime, args)


def bind_commands(register):
    try:
        if register(COMMAND_NAME, _command, usage=USAGE) is False:
            logger.warning('routine_keeper: /remind registration rejected')
    except Exception as exc:
        logger.warning('routine_keeper: command registration failed (%s)', type(exc).__name__)


def on_process_start():
    try:
        root = find_repo_root(Path(__file__))
        if root is None:
            raise FileNotFoundError('repository root')
        if _invoke('start', root / 'modsdata' / MOD_NAME) is not None:
            return
    except Exception as exc:
        logger.warning('routine_keeper: initialization failed (%s)', type(exc).__name__)
    on_process_stop()


def on_process_stop():
    global _runtime
    _invoke('stop')
    _runtime = None


def on_rule_hits(turn, hits):
    # CC-11 先于 on_turn_start 分发；Runtime 按 msg_ids 去重。
    _invoke('on_rule_hits', turn, hits)


def on_turn_start(turn):
    # 无新命中也可能是对上次追问的回答。
    _invoke('on_turn_start', turn)


def on_turn_end(turn, reply):
    _invoke('on_turn_end', turn, reply)


def dynamic_blocks(turn):
    return _invoke('dynamic_blocks', turn, default=())


def scheduled_jobs():
    return _invoke('scheduled_jobs', default=())


def exposed_state():
    return _invoke('exposed_state', default={})


def on_event(name, payload):
    """无需事件驱动出站：每次调度读取宿主最新的作息、日历快照。"""
