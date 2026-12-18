"""mind_spark 宿主入口。启用由宿主声明控制，绑定阶段不读写运行数据。"""

import logging
from pathlib import Path

from . import commands
from .runtime import SparkRuntime

MOD_NAME = 'mind_spark'
COMMAND_NAME = commands.COMMAND_NAME
USAGE = commands.USAGE
logger = logging.getLogger(__name__)
_runtime: SparkRuntime | None = None


def _invoke(method, *args, default=None):
    global _runtime
    try:
        if _runtime is None:
            # 迟到的事件和回合不能重新启动已停止的实例。
            if not (method.startswith('bind_') or method == 'start'):
                return default
            _runtime = SparkRuntime()
        return getattr(_runtime, method)(*args)
    except Exception as exc:
        logger.warning('mind_spark: %s failed (%s)', method, type(exc).__name__)
        return default


def bind_background_client_factory(factory):
    _invoke('bind_background_client_factory', factory)


def bind_view(view):
    _invoke('bind_view', view)


def bind_peer(peer):
    _invoke('bind_peer', peer)


def bind_commands(register):
    # 宿主在 view、peer 之后注册命令；旧代回调不能操控重启后的实例。
    bound = _runtime

    def command(args):
        runtime = bound if bound is _runtime and bound is not None and bound.active else None
        return commands.handle_command(runtime, args)

    try:
        if register(COMMAND_NAME, command, usage=USAGE) is False:
            logger.warning('mind_spark: /spark registration rejected')
    except Exception as exc:
        logger.warning('mind_spark: command registration failed (%s)', type(exc).__name__)


def bind_host_turn(handle):
    _invoke('bind_host_turn', handle)


def bind_rules(handle):
    _invoke('bind_rules', handle)


def bind_fast_worker(submit):
    _invoke('bind_fast_worker', submit)


def on_process_start():
    # ModHost 校验包位于 <root>/mods/mind_spark，不依赖进程工作目录。
    data_dir = Path(__file__).resolve().parents[2] / 'modsdata' / MOD_NAME
    if _invoke('start', data_dir) is None:
        on_process_stop()


def on_process_stop():
    global _runtime
    _invoke('stop')
    _runtime = None


def on_rule_hits(turn, hits):
    _invoke('on_rule_hits', turn, hits)


def on_turn_start(turn):
    _invoke('on_turn_start', turn)


def on_turn_end(turn, reply):
    _invoke('on_turn_end', turn, reply)


def on_event(name, payload):
    _invoke('on_event', name, payload)


def scheduled_jobs():
    return _invoke('scheduled_jobs', default=())


def dynamic_blocks(turn):
    return _invoke('dynamic_blocks', turn, default=())


def exposed_state():
    return _invoke('exposed_state', default={})
