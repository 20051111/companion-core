"""宿主内部回合请求，既不是历史消息，也不是成品出站消息。"""

from dataclasses import dataclass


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
