"""``link_reader`` 的规则层（CC-11 规则总线注册用）：**纯数据 + 纯函数、零 IO、零日志**。

本模块只提供三样东西：

1. **稳定规则 ID**（:data:`URL_RULE_ID` / :data:`DOMAIN_RULE_ID`）与命中判定；
2. **URL 触发关键词**（:data:`URL_KEYWORDS`）：全部是**普通字面词**，由宿主统一做字面安全转义，
   本模块内不写任何正则、不做任何模式编译；宿主匹配器区分大小写，因此同时收录常见大小写形态；
3. **追问窗口轮数**（:func:`carry_turns`）与可直接注册的一组规格（:func:`rule_spec`）、
   以及把已出现链接的域名转成字面词的 :func:`domain_keywords`。

边界：

- 不 import ``app``、不 import 兄弟 mod、不 import 第三方库；模块级零副作用
  （import 时不读文件、不写文件、不打日志、不联网、不起任何后台执行体）；
- 关键词规模远低于宿主上限（单组字面词 ≤ 256 项、每项 ≤ 256 码点、合计 ≤ 8192 码点、拒绝空白项）；
- 词表只负责「这句话里是否出现链接」的粗筛；真正的 URL 识别、校验与脱敏由同包 ``urls`` 承担，
  注入文案由 ``blocks`` 承担，本模块不产出任何面向模型的文本；
- 所有函数对 ``None`` / 非 ``str`` / 异常输入一律降级为空元组 / 默认值，**绝不抛异常**。
"""
from __future__ import annotations

from urllib.parse import urlsplit

from .urls import validate_url

__all__ = (
    "DEFAULT_CARRY_TURNS",
    "DOMAIN_RULE_ID",
    "HOST_MAX_KEYWORDS",
    "HOST_MAX_KEYWORD_CHARS",
    "HOST_MAX_KEYWORD_LENGTH",
    "RULE_IDS",
    "URL_KEYWORDS",
    "URL_RULE_ID",
    "asks_for_excerpt",
    "carry_turns",
    "domain_keywords",
    "is_own_rule",
    "rule_spec",
)

#: URL 规则负责稳定顺延；增量域名词表使用独立 ID，避免重置 URL 的剩余轮数。
URL_RULE_ID = "link_reader_url"
DOMAIN_RULE_ID = "link_reader_domain"

#: 启动时固定注册的规则 ID（域名规则有词时才注册）。
RULE_IDS: tuple[str, ...] = (URL_RULE_ID,)

#: 追问顺延轮数兜底默认值（与 ``params.DEFAULTS.carry_turns`` 同一口径）。
DEFAULT_CARRY_TURNS = 2

# —— 宿主 CC-11 单组字面词表的硬上限（与 ``app/rule_patterns.py`` 同一口径，只读引用其数值） ——
HOST_MAX_KEYWORDS = 256
HOST_MAX_KEYWORD_LENGTH = 256
HOST_MAX_KEYWORD_CHARS = 8192

#: URL 触发关键词：全部为非空、无空白的**纯字面词**（宿主区分大小写，故收录常见大小写形态）。
#: 命中只代表「这句话里有链接」；是否真的取回、是否注入由运行态决定，未就绪时只给客观占位。
URL_KEYWORDS: tuple[str, ...] = (
    "http://",
    "https://",
    "HTTP://",
    "HTTPS://",
    "Http://",
    "Https://",
    "www.",
    "WWW.",
)


# --------------------------------------------------------------------------- 纯函数


def is_own_rule(rule_id: object) -> bool:
    """是否本 Mod 注册的规则 ID（只做字面比较，非 ``str`` 一律 ``False``）。"""
    return type(rule_id) is str and (rule_id in RULE_IDS or rule_id == DOMAIN_RULE_ID)


def asks_for_excerpt(text: object) -> bool:
    """窗口外仅点名域名还不够，必须明确询问内容才可单次查缓存。"""
    return isinstance(text, str) and any(
        word in text for word in ("要点", "摘要", "总结", "概括", "主要内容", "讲了什么", "说了什么")
    )


def carry_turns(params: object) -> int:
    """从 ``params`` 取追问顺延轮数；非法 / 缺失回退 :data:`DEFAULT_CARRY_TURNS`。"""
    value = getattr(params, "carry_turns", None)
    if type(value) is int and 0 <= value <= 10:
        return value
    return DEFAULT_CARRY_TURNS


def domain_keywords(urls: object) -> tuple[str, ...]:
    """把若干链接转成可直接注册的**域名字面词**（用于追问窗口的域名关键词）。

    只做纯数据整理：丢弃非字符串 / 非法（内网、含凭据、非 http(s)、超长）链接、去重、
    按宿主硬上限裁剪词数。域名一律小写、去掉端口与路径；**不写正则、不做模式编译**。
    """
    if not isinstance(urls, (tuple, list)):
        return ()
    picked: list[str] = []
    seen: set[str] = set()
    used = 0
    for url in urls:
        if type(url) is not str:
            continue
        if validate_url(url) is None:
            continue
        try:
            host = urlsplit(url).hostname
        except Exception:
            continue
        if type(host) is not str:
            continue
        word = host.strip().lower().rstrip(".")
        if not word or len(word) > HOST_MAX_KEYWORD_LENGTH or word in seen:
            continue
        if len(picked) >= HOST_MAX_KEYWORDS:
            break
        if used + len(word) > HOST_MAX_KEYWORD_CHARS:
            break
        seen.add(word)
        picked.append(word)
        used += len(word)
    return tuple(picked)


def rule_spec(params: object, extra_keywords: object = ()) -> dict:
    """一组可直接交给宿主规则句柄 ``register(**spec)`` 的规格。

    ``extra_keywords`` 仅用于静态扩展；运行时域名热更新必须另用 ``DOMAIN_RULE_ID``。
    """
    words: list[str] = list(URL_KEYWORDS)
    if isinstance(extra_keywords, (tuple, list)):
        for word in extra_keywords:
            if type(word) is str and word.strip() and word not in words:
                words.append(word)
    return {
        "rule_id": URL_RULE_ID,
        "keywords": tuple(words[:HOST_MAX_KEYWORDS]),
        "carry_turns": carry_turns(params),
    }
