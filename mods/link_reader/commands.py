"""``link_reader`` 管理员命令解析与文本展示（CC-03 ``/link``）。

本模块是**纯逻辑层**：零宿主 import、零网络、模块级零 IO（不读文件、不写文件、不起任何后台执行体），
只调用外部注入的运行态（:class:`mods.link_reader.runtime.Runtime` 的公开方法）与同包
``urls.redact`` 的脱敏口径。所有异常都在 :func:`handle_command` 内隔离，宿主只会拿到纯文本。

子命令：

- ``/link status``：查看网络通道 / 挂起 / 缓存统计与提交计数（全部脱敏）；
- ``/link read <url>``：立即提交**一次**只读探索；**结果当轮拿不到**，只在后续追问窗口命中时注入；
- ``/link clear``：清空本地缓存（内存 + ``modsdata/link_reader/cache``）；
- 其它 / 空参数 / ``help``：回显用法。

硬约束：

- **绝不声称已读、绝不编造页面内容**：命令只回显「已提交 / 未提交 / 拒绝」状态，
  外部摘录正文一律不出现在命令输出里；
- **绝不回显 token**：链接一律经 ``urls.redact`` 只留 ``scheme://host[:port]``，
  日志只记异常类型名，绝不记链接、query 或外部正文；
- **任何异常都返回安全文案，绝不向宿主抛异常**。
"""

from __future__ import annotations

import logging

from .urls import redact

logger = logging.getLogger(__name__)

COMMAND_NAME = "/link"

USAGE = (
    "/link status | read <url> | clear\n"
    "/link status：查看网络通道、挂起、缓存统计与提交计数（脱敏）\n"
    "/link read <url>：立即提交一次只读探索；结果当轮拿不到，后续追问窗口命中时才注入\n"
    "/link clear：清空本地缓存（内存 + modsdata/link_reader/cache）"
)

#: 「本命令不等待、也不代表已读」的固定提醒（逐字固定，注入到 read / status 回显里）。
PENDING_REMINDER = "本命令不等待结果，也不代表已读取该链接内容。"

_INACTIVE_TEXT = "link_reader 未激活"
_FAILED_TEXT = "link_reader 命令执行失败（详见日志）"

__all__ = (
    "COMMAND_NAME",
    "PENDING_REMINDER",
    "USAGE",
    "handle_command",
)


def _type_name(exc: object) -> str:
    """异常类型名（只留字母数字下划线并截断），绝不取异常消息（可能夹带链接或外部正文）。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - 常规异常不会走到这里
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _text(value: object, fallback: str) -> str:
    """只接受非空字符串回显；否则用安全兜底文案。"""
    return value if isinstance(value, str) and value.strip() else fallback


def _status(runtime: object) -> str:
    getter = getattr(runtime, "status_text", None)
    if not callable(getter):
        return "link_reader 状态不可用。"
    return _text(getter(), "link_reader 状态不可用。") + "\n" + PENDING_REMINDER


def _read(runtime: object, payload: str) -> str:
    if not payload:
        return "用法：/link read <url>"
    submit = getattr(runtime, "submit_url", None)
    if not callable(submit):
        return "提交通道不可用，未读取任何内容。"
    reply = _text(submit(payload), "提交状态不可用，未读取任何内容。")
    target = redact(payload) or "（链接已脱敏或不可解析）"
    return f"目标：{target}\n{reply}\n{PENDING_REMINDER}"


def _clear(runtime: object) -> str:
    clear = getattr(runtime, "clear_cache", None)
    if not callable(clear):
        return "缓存清理不可用。"
    removed = clear()
    count = removed if type(removed) is int and removed >= 0 else 0
    return f"已清空本地缓存（删除 {count} 条）。"


def _dispatch(runtime: object, argument: object) -> str:
    if runtime is None:
        return _INACTIVE_TEXT
    text = argument.strip() if isinstance(argument, str) else ""
    if text.startswith(COMMAND_NAME):
        text = text[len(COMMAND_NAME):].strip()
    if not text:
        return USAGE
    head, _, tail = text.partition(" ")
    action, payload = head.lower(), tail.strip()
    if action in ("help", "帮助"):
        return USAGE
    if action == "status":
        return _status(runtime)
    if action in ("read", "test"):
        return _read(runtime, payload)
    if action == "clear":
        return _clear(runtime)
    return "未知子命令：仅支持 status / read <url> / clear\n" + USAGE


def handle_command(runtime: object, argument: object) -> str:
    """``/link`` 唯一入口；任何异常均转为脱敏日志与纯文本提示，绝不抛给宿主。"""
    try:
        return _dispatch(runtime, argument)
    except Exception as exc:
        try:
            logger.warning("link_reader: command failed (error=%s)", _type_name(exc))
        except Exception:  # pragma: no cover - 日志设施不可用时静默
            pass
        return _FAILED_TEXT
