"""``link_reader`` 宿主入口（Stage 2 · 宿主挂钩适配 + 失败隔离）。

本文件是本 Mod 与宿主之间的**唯一**入口，只做「挂钩适配 + 失败隔离」；业务逻辑全部在同包的
``urls`` / ``blocks`` / ``rules`` / ``params`` / ``runtime`` / ``commands``，一律在钩子内**延迟取用**
（见 :func:`_module`）。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md）：

- **不改本体**：不修改主项目 ``app/`` 下任何现有文件，不改主链路入口与协调层的公开契约；
  本模块**不引入**宿主包，也不 import 任何兄弟 mod。
- **模块级零 IO、零日志、零网络、零后台执行体**：import 本模块不读文件、不写文件、不打日志、
  不发起网络请求、不起任何后台执行体。
- **不进静态头部**：外部材料只走动态区尾部注入（``dynamic_blocks``），**绝不进入**
  ``system_instruction``，也绝不沉淀进后续 History 正文。
- **默认关闭**：出厂 ``enabled = false``；关闭态宿主根本不加载本模块，主链路输出与静态头逐字节
  不变、零额外 IO、零日志、零网络。
- **零同步 LLM / 零阻塞**：正文代读只返回当轮候选，授权、提交、等待与正文或占位注入均由宿主负责；
  检索摘录仍只提交首条 URL 并非阻塞轮询，供后续追问使用。
- **零虚构**：返回候选不代表已读；代读轮不以摘录状态推断正文是否就绪，无代读时保留原占位。
- **失败隔离**：任何钩子异常 → 记 1 条脱敏 WARNING（阶段标识 + 异常类型名，绝不记链接、query、
  外部正文或对话原文）并返回安全默认值；绝不抛给宿主，绝不吞异常伪装成功。
- **数据隔离**：运行态与个性化数据只落 ``<repo_root>/modsdata/link_reader/``
  （缓存落其 ``cache/`` 子目录），严禁写 ``memory/``、``data/`` 或仓库根其它位置。
- **不做后台预取**：只在 ``on_turn_start`` 发现**当轮用户文本**含链接时提交一次探索。
"""

MOD_NAME = "link_reader"

#: 管理员调试命令（CC-03；仅管理员生效，名字与权限均由宿主裁决）。
COMMAND_NAME = "/link"

__all__ = (
    "COMMAND_NAME",
    "MOD_NAME",
    "bind_commands",
    "bind_net_explorer",
    "bind_rules",
    "delegate_url_read_request",
    "dynamic_blocks",
    "exposed_state",
    "find_repo_root",
    "on_process_start",
    "on_process_stop",
    "on_rule_hits",
    "on_turn_start",
)

# --------------------------------------------------------------------------- 模块级运行态（零 IO）

#: 宿主注入的只读探索句柄（``None`` = 通道未获批 / 不可用）。
_explore: object = None
#: 绑定阶段保留的规则句柄（词表热更新用；宿主换代会自然失效）。
_rule_handle: object = None
#: 运行态（``on_process_start`` 构造；``None`` = 未激活，全部钩子返回安全默认值）。
_runtime: object = None
#: 运行态数据目录（``<repo_root>/modsdata/link_reader``）。
_data_dir: object = None
#: 当前句柄已接受的 URL 顺延轮数和域名规则规格；两条规则独立更新。
_registered_url_carry: int | None = None
_registered_terms: tuple | None = None
#: 上一次已提交探索的回合指纹（防同一回合被重复通知导致重复提交）。
_last_turn_key: object = None


# --------------------------------------------------------------------------- 内部工具


def _warn(message: str, *args: object) -> None:
    """记 1 条脱敏 WARNING；日志本身失败不得影响主链路。"""
    try:
        import logging

        logging.getLogger(__name__).warning(message, *args)
    except Exception:  # pragma: no cover - 日志设施不可用时静默
        pass


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息（可能夹带链接或外部正文）。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - type() 不应失败
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _module(name: str) -> object:
    """延迟取用同包业务模块（模块级零 import；失败抛异常由调用方隔离）。"""
    import importlib

    package = __package__ or __name__
    return importlib.import_module("." + name, package)


def _field(source: object, name: str) -> object:
    """兼容对象属性与映射两种形态的只读取值。"""
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _turn_key(turn: object) -> object:
    """回合指纹（``msg_ids`` + ``now``）；两者都取不到时返回 ``None``。"""
    if turn is None:
        return None
    try:
        raw_ids = _field(turn, "msg_ids")
        ids = tuple(item for item in raw_ids if type(item) is int) if isinstance(raw_ids, tuple) else None
        stamp = _field(turn, "now")
        now = stamp if type(stamp) is int else None
    except Exception:
        return None
    if ids is None and now is None:
        return None
    return (ids, now)


def find_repo_root(source: object) -> object:
    """向上寻找同时含 ``ARCHITECTURE.md`` 与 ``config.example.yaml`` 的仓库根；不做任何写操作。"""
    try:
        from pathlib import Path

        for parent in Path(source).resolve().parents:
            if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
                return parent
    except Exception:
        return None
    return None


def _usage() -> str:
    """``/link`` 用法文本（延迟取自同包 ``commands``；不可用时回退空串）。"""
    try:
        return _module("commands").USAGE
    except Exception:
        return ""


# --------------------------------------------------------------------------- 宿主句柄注入


def bind_net_explorer(handle: object) -> None:
    """CC-08：存下宿主只读探索句柄；运行态已就绪则同步注入。

    宿主在模块加载后注入，顺序可能早于或晚于 :func:`on_process_start`，因此两处都要兜住；
    ``None`` / 不可调用一律按「通道未获批」处理（运行态只记 ``not_submitted``，绝不自行联网）。
    """
    global _explore
    _explore = handle if callable(handle) else None
    runtime = _runtime
    if runtime is None:
        return
    try:
        runtime.bind_net_explorer(_explore)
    except Exception as exc:
        _warn("link_reader: net explorer binding failed (error=%s)", _type_name(exc))


def bind_rules(handle: object) -> None:
    """CC-11：注册 URL 字面词规则（``carry_turns`` 取 ``params``），并保留句柄供域名关键词热更新。"""
    global _rule_handle, _registered_url_carry, _registered_terms
    if handle is not _rule_handle:
        _registered_url_carry = None
        _registered_terms = None
    _rule_handle = handle
    _refresh_rules()


def bind_commands(register: object) -> None:
    """CC-03：恰好注册一次 ``/link``；失败只记 1 条 WARNING，不重试、不占用保留名。"""
    try:
        if not callable(register):
            raise TypeError("register is not callable")
        if register(COMMAND_NAME, _command, usage=_usage()) is False:
            raise RuntimeError("registration rejected")
    except Exception as exc:
        _warn("link_reader: command registration failed (error=%s); /link stays off", _type_name(exc))


# --------------------------------------------------------------------------- 规则注册与热更新


def _refresh_rules() -> None:
    """同一句柄只在顺延轮数变化时重注册 URL；注册成功后才记住规格，失败留待重试。"""
    global _registered_url_carry, _registered_terms
    handle = _rule_handle
    if handle is None:
        return
    try:
        rules = _module("rules")
        runtime = _runtime
        params = getattr(runtime, "params", None)
        carry = rules.carry_turns(params)
        register = getattr(handle, "register", None)
        if not callable(register):
            _warn("link_reader: rule handle unavailable; link matching stays off")
            return
        if _registered_url_carry != carry:
            if register(**rules.rule_spec(params)) is False:
                _warn("link_reader: rule registration rejected (rule=%s)", rules.URL_RULE_ID)
                return
            _registered_url_carry = carry

        terms = runtime.rule_terms() if runtime is not None else ()
        if not terms:
            # 同一句柄重启运行态时，旧域名不能继续命中新运行态的缓存。
            if _registered_terms is not None:
                unregister = getattr(handle, "unregister", None)
                if callable(unregister):
                    unregister(rules.DOMAIN_RULE_ID)
                _registered_terms = None
            return
        if _registered_terms == (terms, carry):
            return
        if register(rules.DOMAIN_RULE_ID, keywords=terms, carry_turns=carry) is False:
            _warn("link_reader: rule registration rejected (rule=%s)", rules.DOMAIN_RULE_ID)
            return
        _registered_terms = (terms, carry)
    except Exception as exc:
        _warn("link_reader: rule registration failed (error=%s)", _type_name(exc))


# --------------------------------------------------------------------------- 生命周期


def on_process_start() -> None:
    """定位仓库根、加载 ``modsdata/link_reader/params.yaml``（缺失即自生成模板）、构造运行态。

    任何失败 → 记 1 条脱敏 WARNING，本 Mod 保持**未激活**（全部钩子返回安全默认值）。
    """
    global _runtime, _data_dir, _last_turn_key
    _runtime = None
    _data_dir = None
    _last_turn_key = None
    try:
        from pathlib import Path

        root = find_repo_root(Path(__file__))
        if root is None:
            _warn("link_reader: repository root not found; module stays inactive")
            return
        data_dir = root / "modsdata" / MOD_NAME
        params_module = _module("params")
        params = params_module.load_params(data_dir / params_module.PARAMS_FILE_NAME)
        runtime = _module("runtime").Runtime(data_dir, params, explore=_explore)
        _data_dir = data_dir
        _runtime = runtime
    except Exception as exc:
        _runtime = None
        _data_dir = None
        _warn("link_reader: initialization failed (error=%s); module stays inactive", _type_name(exc))
        return
    _refresh_rules()


def on_process_stop() -> None:
    """进程结束：释放运行态引用（不做任何 IO、不打日志）。

    规则句柄与探索句柄**保留**：宿主重新加载时会重新注入新句柄；旧代句柄若已失效，
    后续注册会被宿主拒绝（记 1 条脱敏 WARNING），不影响主链路。
    """
    global _runtime, _data_dir, _last_turn_key
    _runtime = None
    _data_dir = None
    _last_turn_key = None


# --------------------------------------------------------------------------- 规则命中 / 回合 / 动态区


def on_rule_hits(turn: object, hits: object) -> None:
    """CC-11 命中回调：只记本轮是否命中本 Mod 规则（含 ``carried`` 顺延命中）。"""
    runtime = _runtime
    if runtime is None:
        return
    try:
        runtime.note_hits(turn, hits)
    except Exception as exc:
        _warn("link_reader: rule hit handling failed (error=%s)", _type_name(exc))


def delegate_url_read_request(turn: object) -> tuple[str, ...]:
    """仅返回当轮正文代读候选；网络授权与代读开关由宿主在注册和调用时检查。"""
    runtime = _runtime
    if runtime is None or not callable(_explore):
        return ()
    try:
        candidates = _module("urls").delegate_urls(_field(turn, "text"))
        if candidates:
            runtime.note_delegate(turn, candidates)
        return candidates
    except Exception as exc:
        _warn("link_reader: URL delegation failed (error=%s)", _type_name(exc))
        return ()


def on_turn_start(turn: object = None) -> None:
    """当轮开始：**仅当轮用户文本含链接时**提交一次首条探索（无后台预取、不重复提交）。"""
    global _last_turn_key
    runtime = _runtime
    if runtime is None:
        return
    try:
        key = _turn_key(turn)
        if key is not None and key == _last_turn_key:
            return  # 同一回合被重复通知：不重复提交
        _last_turn_key = key
        runtime.on_turn_start(turn)
    except Exception as exc:
        _warn("link_reader: turn start failed (error=%s)", _type_name(exc))
        return
    _refresh_rules()


def dynamic_blocks(turn: object = None) -> tuple:
    """挂钩：命中时返回纯文本不可信块元组（结果已就绪 / 客观占位 / 坦诚拒绝）；未命中返回 ``()``。

    只走动态区尾部注入，**绝不触碰** ``system_instruction``。
    """
    runtime = _runtime
    if runtime is None:
        return ()
    try:
        blocks = runtime.dynamic_blocks(turn)
        if not isinstance(blocks, tuple):
            return ()
        return tuple(block for block in blocks if isinstance(block, str) and block)
    except Exception as exc:
        _warn("link_reader: dynamic block failed (error=%s)", _type_name(exc))
        return ()


def exposed_state() -> dict:
    """挂钩：纯 JSON 只读状态（脱敏、不含外部正文与 URL token）；未激活返回空 dict。"""
    runtime = _runtime
    if runtime is None:
        return {}
    try:
        state = runtime.exposed()
    except Exception as exc:
        _warn("link_reader: exposed_state failed (error=%s)", _type_name(exc))
        return {}
    return state if isinstance(state, dict) else {}


# --------------------------------------------------------------------------- 管理员命令


def _command(argument: object) -> str:
    """``/link`` 挂钩适配；命令实现与异常隔离集中在同包 ``commands``。"""
    try:
        return _module("commands").handle_command(_runtime, argument)
    except Exception as exc:
        _warn("link_reader: command failed (error=%s)", _type_name(exc))
        return "link_reader 命令执行失败（详见日志）。"
