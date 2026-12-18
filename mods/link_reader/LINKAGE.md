# `link_reader` 联动规格

当轮 URL 正文代读已实现，不依赖其他 Mod。部署及数据分级见 [DESIGN.md](./DESIGN.md)。

## 宿主联动

本 Mod 默认关闭。正文链路要求声明 `enabled: true`、`network: true`，宿主 `mod_host.enabled`、`mod_host.url_body_enabled`、`mod_host.gate_enabled`、`mod_host.inject_enabled` 全开，且后台通道可用（`async_worker.enabled` 或 `async_worker.mod_jobs_enabled`）。当前服务器 `mod_host.gate_enabled=false`，需改为 `true`。

| 环节 | Mod 职责 | 宿主职责 |
| :--- | :--- | :--- |
| 当轮候选 | `delegate_url_read_request(turn)` 仅返回 `turn.text` 中合规 URL，保序去重，最多 4 条 | 核对当轮文本，按该 Mod 的 C6c 授权提交 `url_body` |
| 当轮代读 | 仅按消息编号关联代读批次，不自行抓取、等待或注入正文 | 挂起、合批、处理超时；将正文作为不可信材料注入当轮动态区，提交被拒、超时或正文为空时按位置给出客观占位 |
| 独立检索 | `on_turn_start` 仅为首条 URL 提交 `search`，非阻塞轮询；代读轮不以检索状态推断正文是否就绪 | 经 `bind_net_explorer` 提供只读探索句柄，独立于正文开关 |
| 后续追问 | 规则命中且结果就绪时提供检索摘录，不复用代读正文 | CC-11 顺延 2–3 轮，动态区展示，不改静态头部 |

关闭正文开关、缺少代读挂钩或挂钩异常时，不走正文挂起，保留原检索提示和追问窗口。正文请求被限流、被拒或返回空正文时，宿主给出占位，检索仍可独立完成。没有网络授权时两路都不能联网；不能把未提交或无结果说成已读。

## 跨 Mod 只读状态

`exposed_state` 提供检索状态与计数、脱敏的 `last_url` 和 `last_title`。`ready` 只说明有检索缓存，不代表当轮正文读取成功。状态不含代读正文，`modsdata/link_reader/cache/` 仅供本 Mod 使用并由 `snapshot_exclude` 排除。

`night_digest`、`web_surfer` 可将标题作为外部来源线索，不保证下游已接入，不把标题当作用户事实。`link_reader` 不主动发消息，也不向 `mind_spark` 提交主动引信。视频 URL 仅按网页处理，无独立字幕读取；无字幕视频理解、超长文档秒级速读和实时速读模型选择仍为后置项。

## 离线回归用例

- `tests/mods/test_link_reader_delegate.py`：以模拟后端和队列接入宿主与会话，检查当轮正文、空正文和拒绝占位，以及默认关闭、仅检索追问和挂钩异常后的检索可用性。
- `tests/test_mod_link_reader.py`：检查当轮候选过滤与四条上限、首条 URL 检索、代读与追问窗口共存、CC-11 窗口过期、缓存脱敏及静态头部隔离。
