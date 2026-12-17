"""宿主内部回合请求与结果，既不是历史消息，也不是成品出站消息。

本模块是纯数据类型层：只依赖 ``dataclasses``，零 IO、零副作用、不 import
``app`` 内任何其它模块（避免循环依赖）。

句柄契约要点（供 Mod 侧与宿主调度侧共同遵守）：

1. 主动开口回合：Mod 只递交**当次简报**（``HostTurnRequest.brief``），宿主把它
   拼进**动态区**后交主模型按完整人设生成，再统一清洗拆条、正式落 assistant
   行并分发到当前活跃端。
2. 补课回合：宿主打包 ``pending_inbox`` 积压时间线
   （``HostTurnRequest.pending_ids``）交主模型连贯回应，用于「到点补课」。
3. 两者都**绝不伪造 user 行**：历史日志里不会出现由宿主回合合成的用户发言。
4. 两者都**绝不进 ``system_instruction``**：静态头部恒为 ``<soul>`` +
   ``<user_profile>``，简报/积压只走动态区，不污染 Prompt Cache。
5. 两者都**绝不改写或重排既有历史行**；``raw_logs`` 只增不改。

结果类型 ``HostTurnOutcome`` 用 ``status`` 区分三种终态：

- ``HOST_TURN_OK``：回合已生成并正式落 assistant 行、完成分发；
- ``HOST_TURN_REJECTED``：请求被宿主拒绝（关闭态 / 无 requester / 无积压 /
  参数不合法等），宿主未产生任何回合副作用；
- ``HOST_TURN_FAILED``：请求已被受理但执行失败（主模型异常 / 派发失败等），
  主链路不受影响，宿主只落恰 1 条脱敏日志。

``detail`` 仅用于诊断，不承载任何敏感内容；``HOST_TURN_REJECTED`` 回执的
``detail`` 恒为空（关闭态拒绝统一、零诊断文本），只有 ``HOST_TURN_FAILED``
可带脱敏诊断文本。
"""

from dataclasses import dataclass

HOST_TURN_OK = "ok"
HOST_TURN_REJECTED = "rejected"
HOST_TURN_FAILED = "failed"

_VALID_STATUSES = (HOST_TURN_OK, HOST_TURN_REJECTED, HOST_TURN_FAILED)


@dataclass(frozen=True, slots=True)
class HostTurnRequest:
    """主动开口仅提供当次简报，补课仅引用积压消息 ID；scene 只作透传。

    两者皆空是合法的「默认空请求」，仅供调用方持有默认参数值；它不代表允许
    执行一次空的主动回合——是否真的发起回合由宿主调度侧另行判定。
    """

    brief: str = ""
    pending_ids: tuple[int, ...] = ()
    scene: str = ""

    def __post_init__(self) -> None:
        if type(self.brief) is not str or type(self.scene) is not str:
            raise ValueError("brief and scene must be plain strings")
        if type(self.pending_ids) is not tuple:
            raise ValueError("pending_ids must be a plain tuple")
        if self.brief and not self.brief.strip():
            raise ValueError("brief must not be whitespace only")
        if self.brief and self.pending_ids:
            raise ValueError("brief and pending_ids must not both be set")

        previous = 0
        for msg_id in self.pending_ids:
            if type(msg_id) is not int or msg_id <= previous:
                raise ValueError("pending_ids must be strictly increasing positive integers")
            previous = msg_id

    @property
    def is_catchup(self) -> bool:
        return bool(self.pending_ids)


@dataclass(frozen=True, slots=True)
class HostTurnOutcome:
    """宿主回合请求的终态回执，纯数据、零 IO。

    ``status`` 只允许取 ``HOST_TURN_OK`` / ``HOST_TURN_REJECTED`` /
    ``HOST_TURN_FAILED`` 三值之一，其余取值（含非 ``str`` 类型）一律
    ``ValueError``。
    """

    status: str
    detail: str = ""

    def __post_init__(self) -> None:
        if type(self.status) is not str:
            raise ValueError("status must be a plain string")
        if self.status not in _VALID_STATUSES:
            raise ValueError("status must be one of ok / rejected / failed")
        if type(self.detail) is not str:
            raise ValueError("detail must be a plain string")
