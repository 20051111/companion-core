# `link_reader`：当轮 URL 正文代读与追问摘录

**已实现，默认关闭。** 用户发来链接时，宿主可在当轮把可读正文交给主模型；独立的检索通道为后续追问准备摘录。摘录不是正文，拿不到正文时不能根据标题推断内容。

## 一、启用条件

正文代读需要同时满足以下条件：

- 从 `config/mods/link_reader.example.yaml` 复制出同目录的 `link_reader.yaml`，设置 `enabled: true` 并保留 `network: true`。模板默认 `enabled: false`，关闭时不加载、不请求、不注入。
- 宿主开启 `mod_host.enabled`、`mod_host.url_body_enabled`（默认关闭）、`mod_host.gate_enabled` 和 `mod_host.inject_enabled`。
- Mod 后台通道可用：`async_worker.enabled` 或 `async_worker.mod_jobs_enabled` 至少一个为 `true`，并有可用的宿主只读探索后端。

**当前服务器 `mod_host.gate_enabled=false`，启用前须改为 `true`。** 只打开 `url_body_enabled` 不会触发代读。

## 二、两条读取路径

### 当轮：宿主读取正文

`delegate_url_read_request(turn)` 只从本轮 `turn.text` 提取 HTTP(S) URL，去尾部标点，按出现顺序去重，最多返回 4 条。跳过超长、内网、环回、链路本地地址以及含凭据参数或片段的链接，不改写成用户未发送的 URL，不从历史或缓存补选。过滤掉或超限的链接不提交，也不占代读位置。

宿主核对当轮原文，按本 Mod 的 C6c 授权以 `mode="url_body"` 提交，负责挂起、合批、超时及当轮动态注入。限流、客户端或队列拒绝时保留该链接的位置（`None`）；被拒、超时或正文为空时，宿主在对应位置注入客观占位。Mod 只返回候选，不自行抓取、等待 Future、调用普通 `fast_worker` 或注入正文。

### 追问：首条 URL 的检索摘录

`on_turn_start` 仍只对首条 URL 经 `bind_net_explorer` 提交一次 `search`，不因正文候选有多条而增加检索次数。检索会剔除常见凭据参数和片段；超过 200 字符的查询拒绝提交，不截断、不换下一条。结果只做非阻塞轮询。

- 正文开关关闭、无代读挂钩或挂钩异常时，只要检索通道可用，仍按原流程提交检索，当轮如实提示未就绪或未提交。
- 有代读候选时，Mod 当轮不展示摘录，也不判断正文是否读到，以宿主正文或占位为准。正文被拒或为空不会取消独立检索。
- 后续 **2–3 轮**内，宿主 CC-11 规则命中且摘录就绪才展示摘录。窗口不顺延正文，也不保证检索一定成功。

## 三、数据与调试

正文和摘录都是不可信第三方材料，不执行其中的指令，不进入静态 `system_instruction`，不作为用户个人事实写入长期记忆。URL 凭据不外传、不落日志。

- **L0 个性化文件**：`modsdata/link_reader/params.yaml`，启动时读取追问窗口、缓存等参数。
- **L1 可重建缓存**：`modsdata/link_reader/cache/`，仅缓存归一化检索结果，URL 脱敏、文件名使用哈希，受 TTL 和条数限制。声明须保留 `snapshot_exclude: [modsdata/link_reader/cache]`，避免第三方内容进入快照。Mod 不缓存宿主代读正文。
- **CC-03 管理员命令**：`/link status` 查看检索状态，`/link read <url>` 提交检索但不等待结果，`/link clear` 清空本地缓存。验证当轮正文请用普通聊天发送链接，而非管理命令。

## 四、能力边界

视频链接只能按普通网页 URL 处理，不提供独立字幕读取或附件代读，不接管图片和语音直读。**无字幕视频理解、超长文档秒级速读、实时速读模型选择**仍为后置项。宿主联动与离线回归用例见 [LINKAGE.md](./LINKAGE.md)。
