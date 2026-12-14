# Mod 标准（mods/MOD_SPEC.md）

> v0.2（2026-12-12 L1 回填）。§3 接口契约已按 **B5.2 验收实现**回填签名（主仓库 `4727856`）；仍标注「**待 v0.3**」的条目在对应批次完工后由 L1 补全。

---

## 1. Mod 是什么

一个 mod = **一段可独立开关、可独立失败、可独立回滚的旁挂能力**，通过主项目接口层挂载，
不修改主项目任何现有文件，不参与主链路决策。

**mod 不做的事**：不改契约、不改 schema、不改静态头部、不接管"要不要回复"的决定权。

### 1.1 全局行为设计总则（活人感铁律，2026-12-13 确立）

除工程边界外，**所有 Mod 在交互表现与功能设计上必须共同遵守以下四条行为准则**：

1. **绝不虚构编造**：任何 mod 都严禁编造线下经历、物理动作、生理感受或情绪借口（如“刚忙完”“窗外好冷”“做噩梦刚醒”“今天好累”“刚洗漱完”）。所有状态、归因与表达必须锚定真实发生的数据：双边对话、客观时间、内部状态演变或真实外部数据源。向模型暴露状态时应隐藏裸数值，转译为行为姿态倾向 + 真实原因；状态自然归位或无明显异常时仅描述为“平稳”或静默不注入，杜绝模型为了“解释状态”而自行编造线下借口。
2. **原则性与真实边界（说到做到）**：mod 塑造的伴侣行为必须具备真实原则，**不做无底线迎合的客服型 AI**。已经确立的边界与状态必须言行一致地生效（例如：作息到达底线说去睡就真的离线，不被拉扯通宵；遭遇连续敷衍冷淡或主动消息被长时间无视时，社交粘人度真实回落、呈现“你冷我也收着点”的自尊心；没有真实由头就保持沉默，绝不为了活跃气氛硬找话）。同时保持平等伴侣的尺度——**不搞居高临下的说教或家长式管教**，而是通过守住自身边界形成自然的关系张力与真实陪伴感。
3. **双边视角同步**：所有后台评估、状态更新、收尾判断与主动思考都必须同时读取用户与 AI 的双边对话，确保系统清楚哪些话题已经聊透、哪些道别或回应已经发出，杜绝“只看用户消息、忘了自己刚说过什么”导致的机械打卡或自相矛盾。
4. **低耦合与独立可用**：mod 之间严禁互相直接依赖内部实现，统一通过只读状态暴露与轻量事件协作。任意卸载其中一个，其余 mod 自动退回默认表现照常运行；同时启用时自然咬合放大活人感。

## 2. 分类（决定约束强度）

| 类型 | 特征 | 额外约束 |
| :--- | :--- | :--- |
| **感知型** | 只读数据，产出客观状态 | 零 Token；状态必须是客观键值 |
| **状态型** | 维护跨轮次连续状态 | 状态必须可重建或可快照；不得凭空生成 |
| **主动型** | 会主动发起消息 | **必须绑定真实锚点**（No-Anchor, No-Speak）；走接口层主动出站通道；**若由模型产出候选，须让模型在生成时自评 0–10 分并给理由，mod 只按分数线做纯规则放行**（分数不够的搁置、下次换方向），mod 自身不得调模型打分 |
| **生成型** | 产出文本/媒体内容 | 不得进静态头部；出站内容经统一清洗出口；**媒体产出必须经第 10 挂钩「媒体服务口」**（mod 不碰 SDK、不写 `memory/`）；**emoji 输出属生成型**（v0.3 起内核只输出文字） |
| **记忆型** | 写入长期数据 | 写权限须 L1 授权；数据必须声明快照级别 |

## 3. 接口契约（**B5.1 / B5.2 已落地；签名以本节 §3.2～§3.5 为准**）

接口层必须提供以下挂钩，mod 只能通过它们与主项目交互。**规格出处**：`PLAN.md` §10.4（挂钩表）+ §10.2.12（B5.1 详细规格）+ §10.2.13（B5.2 详细规格，**已定稿并验收**）；**实现出处**：`app/mod_host.py`（宿主）、`app/cli_chat.py`（`build_core()` / `main()` 接线）、`app/session.py`（协调层闸门 / 注入 / 生命周期 / 出站）。

| # | 挂钩 | 用途 | 约束 | 落地批次 |
| :--- | :--- | :--- | :--- | :--- |
| 1 | 生命周期钩子 | turn 前 / turn 后 / 会话结束 / 进程启停 | mod 不得自行起线程轮询主链路 | **B5.2** |
| 2 | 动态区注入槽位 | 往「最新用户消息之前」追加带命名空间的标签块 | **严禁进 `system_instruction`**；内容必须 `xml_escape` | **B5.2** |
| 3 | 只读数据口 | 读 `raw_logs` 窗口 / 召回结果 / `system_state` | 默认只读（返回不可变副本）；写权限须 L1 单独立项 | **B5.1** |
| 4 | 自有存储约定 | mod 运行态数据落位 | 配置 → `<repo_root>/config/mods/<name>.yaml`（无密钥）；数据 → `<repo_root>/modsdata/<name>/`；不得写 `memory/`、`data/`、仓库根其它位置；扩展名白名单 + ≤ 20 MB + 密钥扫描 | **B5.1** |
| 5 | 主动出站通道 | mod 发起一条消息 | 必须经协调层投递，**不得直接调 `handle_turn`**；守 No-Anchor, No-Speak | **B5.2** |
| 6 | 调度宿主 | 定时唤醒 mod | mod 不得自建调度器 / 守护进程（复用内核 `async_worker` 单线程调度器） | **B5.2** |
| 7 | 统一失败隔离 | 异常 → 日志 + 不影响主链路 | mod 不得吞异常（必须留 ERROR 日志） | **B5.1** |
| 8 | **推理闸门（gate）** | mod 只产出**客观状态**（如 `human-state` 判定「已入睡」），**宿主据此决定是否放行主模型推理**；未放行时记入宿主侧 `pending_inbox`（**只记未回复水位**，消息已落 `raw_logs.jsonl`） | 拦截动作属内核职责；**fail-open**（无 mod / 关闭 / 异常 → 一律放行）；关闭态零行为变更 | **B5.2** |
| 9 | **模型后端注册口**（2026-12-12 用户拍板增设） | mod 注册自定义后端工厂 | **不改 `ChatClient.chat()` 签名（D14）**；未注册 → 零行为变更；**v0.3 追加：多模态一律走并列方法 `chat_rich()`** | **B5.1 注册表（已落地 `473f5f6`）/ B5.2 接线** |
| 10 | **媒体服务口（media service）**（2026-12-12 用户拍板增设） | mod 调用宿主媒体能力：识别（`describe`）/ 输出（`speak` / `render`） | **宿主无任何默认输出实现**（无 mod 注册后端 = 无输出能力）；mod **不得**直接 import `google.genai` / 不得碰 `app/llm.py`；**原件由宿主落 `memory/media/`**（mod 不得写 `memory/`、`data/`）；能力缺失时 `host.has()` 返 `False`、硬调服务口**抛异常不静默**（守挂钩 7，必须留 ERROR 日志）；**媒体原件永不进快照** | **v0.3（C0 服务口 + C4' 出站管道）** |
| 11 | **mod 间协作口（inter-mod channel）**（2026-12-13 用户拍板增设） | mod 之间**只读状态暴露 + 轻量事件广播**，替代互相直接调用 | mod **不得** import 其它 mod；状态只读（`peer_state` 返副本）；事件**只投递给除发布者外的订阅方**；任一 mod 卸载 → 其余自动退回默认（`peer_state` 返 `{}`、事件无订阅者）；关闭态零行为变更 | **已落地 `99dfacd`** |
| 12 | **动态规则匹配总线（Rule Matcher）**（2026-12-14 用户拍板增设，对应 CC-11） | 各 mod 动态注册/热更新安全词表或受控正则；宿主统一做单次前台扫描、追问短窗口顺延与命中分发，并供后台多条历史按需复用 | **内核绝不硬编码业务词表**；普通词表自动字面安全转义（防 LLM 生成特殊字符炸正则），自定义正则做安全与复杂度校验 + 异常隔离；mod 关闭自动注销规则，关闭态零行为变更；支持 QQ 侧 `/match test` 联调透视 | **v0.3 末期（C6a）** |

### 3.1 落地状态（2026-12-12，B5.2 验收）

| 项 | 状态 |
| :--- | :--- |
| 宿主 `app/mod_host.py`（挂钩 3 / 4 / 7 + 第 9 挂钩注册表 + 5 个挂钩的宿主侧实现） | ✅ 已落地 |
| 入口接线（`app/cli_chat.py`：`build_core()` 接 gate / inject / lifecycle；`main()` 接 `on_process_start` / `AsyncWorker` / `on_session_end` / `on_process_stop`） | ✅ CLI 入口 |
| **QQ 入口接线**（**B5.3 已落地**，`c6902dd`：`app/adapters/qq_gateway.py` 的 `TurnCoordinator` 补 `gate` / `inject` / `host` / `lifecycle`；`app/qq_bot.py` `main()` 补 `on_process_start` / `AsyncWorker(is_busy=coordinator.is_busy)` / `worker.stop()` / `on_session_end` / `on_process_stop`） | ✅ **CLI 与 QQ 双入口均已接线**（关闭态四钩子全 `None` = 零行为变更） |
| **v0.3 C0 能力协商（`d2c73e6`）**：`host.capabilities()` / `host.has()` 已实现（未注入时恒空）；声明文件 `requires` / `optional` 已支持（见 §7）；`media` 节 + `models.main_chat_input` 共 6 新叶 | ✅ 已落地（关闭态零行为变更） |
| 媒体直读 / 第 10 挂钩媒体服务口 / 出站媒体 | ⏳ 待 v0.3 C1 / C2a / C2b / C4'（见 §7.2） |

### 3.2 mod 侧可选顶层函数（**权威签名**）

宿主对每个已加载 mod 做 `getattr(module, name, None)` 探测：**不存在即跳过**（不报错）；存在则经模块级 `call()` 调用（**挂钩 7 隔离**：任何异常 → **恰 1 条 ERROR（带 `exc_info`）+ 主链路不受影响 + 其它 mod 照常**）；宿主**只收集非 `None` 返回**。

| 挂钩 | mod 侧函数（全部可选） | 返回 | 备注 |
| :--- | :--- | :--- | :--- |
| 1 生命周期 | `on_process_start()` / `on_turn_start(turn: TurnInfo)` / `on_turn_end(turn: TurnInfo, reply: str)` / `on_session_end()` / `on_process_stop()` | `None` | `on_turn_end` 的 `reply` = **已落盘的清洗后助手原文**（`\|\|\|` 分隔符仍在、未拆条）；**被闸门拦截 / 取消 / 出错的轮次不调 `on_turn_end`**；`on_process_*` 仅入口进程触发一次 |
| 2 动态区注入 | `dynamic_blocks(turn: TurnInfo)` | `tuple[str, ...]`（**纯文本块**） | 宿主负责命名空间包裹 + `xml_escape`；必须返回 `tuple[str, ...]`，否则该 mod 本轮结果整块丢弃 + 1 条 WARNING |
| 5 主动出站 | `poll_outbound()` | `tuple[OutboundMessage, ...]` | 元素必须是 `OutboundMessage`，否则整组丢弃 + WARNING；**B5.2 阶段 `media` 必须为空**（非空 → 整条丢弃 + 1 条 WARNING） |
| 6 调度宿主 | `scheduled_jobs()` | `tuple[tuple[float, Callable[[], None]], ...]` | `(间隔秒, 回调)`；间隔必须**有限且 > 0**（宿主下限 `MOD_JOB_MIN_INTERVAL_SECONDS = 1.0`），非法项丢弃 + 1 条 WARNING |
| 8 推理闸门 | `gate_signal(turn: TurnInfo)` | `GateSignal \| None` | **mod 只产出客观状态**；**拦截决策属宿主**；非 `GateSignal` 返回 → 放行 |
| 11 协作·状态暴露 | `exposed_state()` | `dict`（**纯 JSON 值**） | 返回非 `dict` / `deepcopy` 失败 → 1 条 WARNING + 置空；抛异常 → 1 条 ERROR + **保留旧快照**；宿主缓存快照，`peer_state()` 返副本 |
| 11 协作·事件接收 | `on_event(name: str, payload: dict)` | `None` | 每次投递经 `call()` 隔离（异常 → 恰 1 条 ERROR，不阻断后续 mod）；**同名事件重入 / 嵌套 > 8 层 → 1 条 WARNING 丢弃**（防环路） |
| 11 协作·句柄注入 | `bind_peer(peer)` | `None` | 宿主在 `_load()` 成功后注入 `Peer`（仅 `publish` / `peer_state` 两方法，绑定固定 publisher，**不转发其它宿主 API**）；**`mod_host.enabled=false` → 不注入**；mod 必须容忍 `None`（= 无协作通道，退回默认行为） |

**共同纪律**：生命周期 / 闸门 / 注入只在**协调层路径**（`TurnCoordinator`）触发；模块级 `handle_turn()`（`app/core.py`）**不触发任何挂钩**。mod **不得**自起线程 / 调度器 / 守护进程 / 子进程（宿主有源码纪律测试）。

### 3.3 数据类型（`app/mod_host.py`，全部 frozen dataclass）

| 类型 | 字段 | 口径 |
| :--- | :--- | :--- |
| `TurnInfo` | `msg_ids: tuple[int, ...]` / `text: str` / `now: int` | **只读、绝不含 `system_instruction`**；`text` = 本批 user 文本 `\n` 拼接；`now` = 秒级 Unix UTC；闸门放行搭便车时 `msg_ids` / `text` **含 pending 消息** |
| `GateSignal` | `state: str` / `wake_at: int \| None = None` | **只有 `state == "sleeping"`（常量 `GATE_SLEEPING`）会拦截**；其它值 → 放行（**fail-open**） |
| `OutboundMessage` | `text: str` / `media: tuple[str, ...] = ()` | `media` 为**预留口**，v0.3 C4' 开放 |
| `ModDeclaration` | `name` / `module` / `snapshot_exclude` | 宿主只读；mod 不得改 |

### 3.4 宿主侧 API（mod 可调用）

**只读数据口（挂钩 3）**——实现必须返回**不可变副本**；`mod_host.enabled=false` 时一律返回空 / `None`：

| API | 返回 | 说明 |
| :--- | :--- | :--- |
| `host.active_window()` | `tuple` | 当前活跃窗口（`raw_logs` 行） |
| `host.last_recalled()` | `tuple` | 上一轮召回结果 |
| `host.system_state(key)` | `object` | `system_state` 键值 |

**自有存储（挂钩 4）**：

| API | 返回 | 约束 |
| :--- | :--- | :--- |
| `host.mod_config_path(name)` | `Path` | `<repo_root>/config/mods/<name>.yaml` |
| `host.mod_data_dir(name)` | `Path` | `<repo_root>/modsdata/<name>/` |
| `host.write_mod_file(name, relative, data)` | `bool` | 扩展名白名单 `.md .txt .json .jsonl .yaml .yml .sqlite`；单文件 **≤ 20 MB**；**原子写**；密钥扫描命中即拒；失败 → `False` + 1 条 ERROR |
| `host.read_mod_file(name, relative)` | `bytes \| None` | 不存在 → `None`；越界 / 超限 → `None` + 1 条 WARNING |

**禁写区**（宿主硬拦）：`memory/`、`data/`、`mods/`、`app/`、`tests/`、`config/`、`.git/`、`config/mods/`；路径含符号链接 / 目录联接 / `..` / 盘符 / 保留名 → **拒绝**。

**挂钩查询 / 能力口**：

| API | 返回 | 状态 |
| :--- | :--- | :--- |
| `host.mods()` | `Mapping[str, ModDeclaration]` | ✅ |
| `host.call_hook(name, *args, default=None)` | `tuple[object, ...]` | ✅ |
| `host.collect_dynamic_blocks(turn)` / `gate_decision(turn)` / `collect_outbound()` / `scheduled_jobs()` | 见 §3.2 | ✅（宿主内部亦用） |
| `host.capabilities()` | `frozenset[str]`（**恒空**） | ⏳ **待 v0.3 C0** |
| `host.has(name)` | `bool`（**恒 `False`**） | ⏳ **待 v0.3 C0** |

**第 11 挂钩（mod 间协作口）**：`host.publish(publisher, name, payload)` / `host.peer_state(name)`；mod 侧只经注入的 `Peer` 调用。
- **状态只读**：`peer_state(name)` 返回目标 mod 最近一次 `exposed_state()` 的 **deepcopy 副本**；目标未加载 / 未声明 / `enabled=false` / `name` 非 `str` → **恒 `{}`**（调用方必须容忍空 dict，不得假定键存在）。
- **缓存刷新点**：`call_hook("on_turn_end")` 与 `call_hook("on_process_start")` 正常返回后、以及 `publish` 投递前；`set_capabilities()` 重载时清空缓存。**mod 不得假定 `exposed_state()` 会被实时调用**——只暴露可容忍秒级陈旧的状态。
- **事件校验**：`name` 必须是合法标识符且非 Python 关键字；`payload` 必须是 `dict`；非法 → 1 条 WARNING 丢弃、**不抛**。
- **投递口径**：按 `_modules` 声明顺序、**排除 publisher 自身**、逐个经 `call()` 隔离。
- **payload 约定（L1 补注）**：`payload` **按引用投递**（宿主不复制）、**无深度上限**；mod 侧只放标量或浅层 dict/list，**不得传大对象、不得在 payload 里放密钥 / 凭据 / 对话原文**，且订阅方不得就地修改 payload。
- **零耦合铁律**：mod **不得** `import` 其它 mod 模块（宿主 import 链钉死在本 mod 目录内）；跨 mod 协作一律走 `Peer`。

**第 9 挂钩（模型后端注册口）**：`host.backend_registry.register(name, factory) -> bool` / `.get(name)` / `.names()`。
- `name` 必须是**合法标识符路径**（`[A-Za-z0-9_.]`，各段 `isidentifier()`）；重复注册 → 1 条 WARNING + `False`。
- **宿主唯一调用形态 = `factory(config=cfg)`**（L1 裁决 ④，2026-12-12）——工厂自行从 `config` 取模型名 / 端点 / key，**不得改 `ChatClient.chat()` 签名（D14）**。
- 宿主行为：`mod_host.backend` 非空且已注册 → 用工厂构造主对话 client；**未注册 → 1 条 WARNING + 回退默认构造**；**工厂抛异常 → 1 条 ERROR + 回退默认构造**（主链路绝不炸）。

**后台模型口（2026-12-12 M4-R 增设，`7cc0817`）——mod 借用后台模型的唯一合规途径**：

| 项 | 口径 |
| :--- | :--- |
| **动机** | 宿主对 mod 的全部调用都是**无参**的（`getattr(module, 函数名)` 后直接调），**从不把自身传入 mod** → 上表 `host.*` API 在 mod 侧**实际不可达**。要让 mod 用模型，必须由宿主主动注入。 |
| **mod 侧声明** | 模块级常量（均可选）：`BACKGROUND_JSON_SCHEMA: dict`（object 根，`additionalProperties: false`）/ `BACKGROUND_RESULT_KEY: str` / `BACKGROUND_TAIL: str`；以及可选函数 `bind_background_client(client) -> None`。**缺 `BACKGROUND_JSON_SCHEMA` 或缺 `bind_background_client` → 宿主不注入**。 |
| **宿主行为** | `ModHost._load()` 成功 import 后，若两者齐备 → 调 `ModHost.background_client(name, json_schema=..., result_key=..., tail=...)` **现造**一个 `AgyCliClient`（复用 `purify_backend.*` + `models.fast_worker_a(_effort)`，与近况摘要同构），经 `call()` 隔离注入。**`mod_host.enabled=false` / `purify_backend.kind != "agy_cli"` / 配置任一为空 / schema 非法 → 注入 `None`** + 1 条限频 WARNING（每类原因 10 分钟最多 1 条）。 |
| **mod 义务** | ① `bind_background_client` **必须容忍 `None`**（= 无模型可用 → 该 mod 的模型相关功能停摆，**不得抛异常、不得假装有**）；② 只调用注入对象的 `.chat(system_instruction=..., history=[], user_text=...)`；③ **仍不得** import `google.genai` / `openai` / `app.llm`；④ 返回文本自行 `json.loads` 并校验，**注意 `AgyCliClient.chat()` 已按 `result_key` 解包**——拿到的是该键对应的值（通常是数组）而非整个对象；⑤ 调用失败 / 超时 / 返回不合法 → 本轮放弃 + WARNING，**绝不抛到调度线程**。 |
| **不复用 `core.purify_client`** | `AgyCliClient` 的 schema 与 `result_key` 在构造时固定，提纯 client 是提纯口径；每个需要模型的 mod 各自现造，互不影响。 |
| **token** | 走 `fast_worker_a` 通道（与提纯 / 近况摘要同一额度），thinking 已关。 |

**`fast_worker` 统一调用规范（2026-12-14 确立，全 Mod 必须遵守）**：

1. **严禁主线程同步直调**：任何 Mod 绝不允许在主对话同步钩子（`on_turn_start`、`on_turn_end`、`dynamic_blocks`、`gate_signal`）中直接同步调用 `fast_worker`；仅可记录标记或游标，交由后台异步执行，绝不阻塞主聊天回复。
2. **与轻量定时任务物理隔离、统一串行排队（对应内核改造 CC-07）**：所有耗时的 `fast_worker` 调用必须进入宿主统一维护的**独立串行任务队列**（带优先级、全局串行防多进程同时踩踏共享工作目录/配置/日志、单次超时隔离），不得阻塞作息切换、气象刷新、分钟级提醒等轻量定时任务；多个 Mod 同时提交请求时按序排队执行，既不并发互踩也不静默丢弃。
3. **动态结构化支持（对应内核改造 CC-06）**：后台模型口除支持静态 Schema 外，需支持按动态组合传入合法 Schema 及返回 JSON `dict` 对象结构。
4. **全生态节流纪律**：所有 Mod 严禁逐条用户消息调用 `fast_worker`。日内准实时需求（如 `mood_climate`、`mind_spark` 短期挂念）必须走**回合冷却 + 前置正则/纯规则快筛**；跨天低频提取需求（如 `life_calendar`、书影音、梗库等）统一挂载至 **`night_digest` 夜间提示词插入口**，合并为一次全天分析。

**第 12 挂钩：动态规则匹配总线口径（2026-12-14 确立，对应 CC-11）**：
- **机制归宿主，词表归 Mod**：各 Mod 在启动时或数据更新后（如夜间新增书架别名、新建周期习惯词表）动态注册/热更新命名规则集；内核绝不写死业务词表，Mod 关闭或卸载时自动清空其规则。
- **双安全编译防炸主链路**：普通词表一律自动字面转义安全编译（防止 LLM 吐出 `C++`、`(剧场版)`、`[未完]` 等元字符导致报错）；自定义正则经宿主长度与复杂度校验 + 异常隔离，杜绝 ReDoS 卡死主线程。
- **单次前台扫描 + 统一追问顺延**：每轮用户发消息后宿主统一归一化文本并做单次扫描，仅向命中的 Mod 回传规则 ID 与命中片段；支持注册时声明追问顺延窗口（如 `carry_turns` / TTL），由宿主统一维护，避免各 Mod 重复手写。
- **后台按需复用 + 全局透视**：后台多条历史快筛（`mind_spark` 冷却快筛、`routine_keeper` 习惯预检）按需复用同一安全匹配引擎；配合 CC-03 提供 `/match test <文本>` 一次性透视所有 Mod 命中结果。

**参数外置约定（2026-12-12 M4-R 定案）——`modsdata/<name>/params.yaml`**：

| 项 | 口径 |
| :--- | :--- |
| **为什么不走声明文件** | `config/mods/<name>.yaml` 的字段集由宿主 `_declaration()` 严格校验（未知字段 → 整个 mod 拒绝加载）。为避免每个新参数都要改内核解析器，**运行态参数一律外置**到 `modsdata/<name>/params.yaml`。声明文件只放身份 / 开关 / 快照 / 能力声明。 |
| **读取时机** | mod 在 `on_process_start()` 时读取；**模块级（import 时）零文件 IO**。不热重载，改完重启生效。 |
| **模板生成** | 文件不存在 → mod 用默认值**原子写出一份带中文注释的模板**（每键上方一行 `# 说明（默认 X）`），并使用默认值。 |
| **容错** | 只接受已知键；未知键 → 忽略 + 1 条 WARNING；类型 / 范围不符 → 该键回退默认 + 1 条 WARNING；文件损坏 → 全部回退默认；**任何情况不抛异常**。 |
| **快照** | `.yaml` 在扩展名白名单内、体积极小、**禁密钥** → L0 必收，不写 `snapshot_exclude`。 |
| **历史说明（已删除）** | 上述参数外置机制最初由四个初代标杆 mod 落地验证：`heartbeat_mind`（11 键：`send_threshold`=7 / `min_ideas`=5 / `min_outbound_gap_sec`=21600 …）· `human_state`（5 键：睡眠 0–8 / 熬夜 0–6 / 静默 5400s）· `ambient_context`（7 键：`lat`=39.90 / `lon`=116.40 示例城市 / 天气 TTL 900s …）· `mood_state`（16 键）。**这四个 mod 已于 2026-12-14 删除，仓库中不再存在，代码与参数口径仅可从 Git 历史追溯**；机制本身（`modsdata/<name>/params.yaml`）对新一代 Mod 继续有效。 |

### 3.5 宿主侧限制与开关（mod 必须知道的硬约束）

| 项 | 口径 |
| :--- | :--- |
| **配置叶** | `mod_host.enabled`（总开关，默认 `false`）/ `config_dir` / `data_dir` / `gate_enabled`（默认 `false`，与 `enabled` **与门**）/ `inject_enabled`（默认 `false`）/ `backend`（默认 `""`） |
| **注入上限** | 模块常量（**不进 config**）：`MAX_DYNAMIC_BLOCKS = 4`、`MAX_DYNAMIC_BLOCK_CHARS = 2000`（超长截断；空块丢弃） |
| **注入位置** | `<injected_blocks>` 包裹 + `xml_escape`，在 `<turn_context>` **之后、最新用户消息之前**；**绝不进 `system_instruction`**（Prompt Cache 静态头锁死） |
| **出站投递** | 宿主经协调层 `submit()` 由 worker 线程投递；**mod 不得直接调 `handle_turn`**；守 **No-Anchor, No-Speak** |
| **调度** | 挂宿主 `AsyncWorker` **现有单 daemon 线程**（不起第二个线程）；`async_worker.enabled=false` → **零线程零 job**（每进程 1 条 WARNING） |
| **闸门语义** | 判定点在协调层 `prepare()` **之前**（user 行已落盘）；拦截 = **不检索 / 不拼 prompt / 不调主模型 / 不 fallback / 不写 assistant 行 / 不推气泡**（用户侧 = 已读不回）；`pending_inbox` **只记未回复水位**（`system_state` 键 `pending_inbox`，**不存正文、不写 `memory/`**）；放行后由**下一条新消息搭便车**并进同一轮（**绝不重复 append user 行**）。管理员斜杠命令 / B4 fallback / 后台代谢**不受闸门影响** |
| **fail-open** | 无 mod / `enabled=false` / `gate_enabled=false` / mod 异常 / 返回非法 → **一律放行** |
| **关闭态零行为变更** | `enabled=false` → 不 import 任何 mod、不接任何钩子、`raw_logs` / 气泡 / `system_instruction` / `stats()` 与基线**逐字节一致** |

### 3.6 已知缺口（v0.2 收尾时点，mod 立项前必读）

1. ~~QQ 入口未接线~~ **已收口（B5.3，`c6902dd`，2026-12-12）**：QQ 侧协调器已接 `gate` / `inject` / `host` / `lifecycle`，`qq_bot.main()` 已接 `on_process_start` / `AsyncWorker` / 停机钩子。**池 A mod 在 QQ 上已可生效**（仍须 L1 单独立项）。**服务端实测按 `deploy/server-test-plan-B5.3.md` 执行**。
2. ~~`host.capabilities()` / `host.has()` 恒空 / 恒 `False`；声明文件 `requires` / `optional` 字段 v0.3 C0 才加~~ **已收口（v0.3 C0，`d2c73e6`，2026-12-12）**：`host.capabilities()` 返回宿主协商后的能力集（**关闭态恒空**）；声明文件支持 `requires` / `optional`（**未知字段仍报错**）；`requires` 缺失 → mod 不加载 + 1 条 WARNING + 零 import。**注意**：mod 现在就可以在声明里写 `requires`，但宿主能力集要等 C1 / C2a 落地后才会非空。
3. `OutboundMessage.media` **恒空**（v0.3 C4' 开放）；**第 10 挂钩媒体服务口** v0.3 落地（见 §7.2）。
4. ~~`tests/test_mod_host.py` 符号链接用例条件 skip~~ **已收口（B5.3）**：改为「`os.symlink` → `mklink /J` → `tmp_path` 占位 + `monkeypatch app.mod_host._linked`」三级降级，**删除 `pytest.skip`**，skip 1 → 0；另新增 S9 AST 源码守卫（禁止模块级 `skip` / `skipif` / `xfail` / `importorskip`，且 3 个链接用例必须仍断言「拒绝 + ERROR/WARNING」）。

**声明文件**（mod 身份、开关、快照声明、能力声明）位置与格式**已定**：`<repo_root>/config/mods/<name>.yaml`，字段 `enabled`（默认 `false`）/ `module`（解析后必须落在 `<repo_root>/mods/<name>/` 内）/ `snapshot_exclude`（路径**相对仓库根**）；模板 `*.example.yaml` 入库、本地 `*.yaml` 忽略。详见 `config/mods/README.md`。**v0.3 C0 追加两个能力字段**（见 §7）：`requires` / `optional`（capability 列表；**未知字段仍报错** → 解析器与字段同批改）。

## 4. 快照义务（**硬要求**）

mod 的配置与数据**整目录进快照**（`config/` + `modsdata/`，见 `PLAN.md` §9.5/§9.6），宿主机械执行 + 安全网兜底。

### 4.1 目录与默认口径

| 项 | 规定 |
| :--- | :--- |
| 配置 | `<repo_root>/config/mods/<name>.yaml`（**不得含密钥**） |
| 数据 | `<repo_root>/modsdata/<name>/` |
| 默认 | **全收**（未声明排除即全部同步） |
| 可选排除 | 在 `config/mods/<name>.yaml` 写 `snapshot_exclude: [相对路径…]`（仅用于排除自己的缓存；被排除项记入 `manifest.excluded[]` 含原因） |

### 4.2 定级（按三问判定，顺序不可颠倒）

| 问 | 答 | 级别 |
| :--- | :--- | :--- |
| ① 是密钥 / 凭据 / 登录态吗？ | 是 | **L2 拒收**（无例外，且 mod **不得**写进 `config/`·`modsdata/`） |
| ② 是代码吗？ | 是 | **L2 拒收**（走代码流） |
| ③ 丢了能从别的数据重算或重新拉取吗？ | 能 | **L1 选收**（应主动写进 `snapshot_exclude`） |
| ④ 以上都不是 | — | **L0 必收** |

新 mod 上线前必须完成定级并由 L1 审；**L1 定级 ≠ 自动排除**，需排除的必须显式写 `snapshot_exclude`。

### 4.3 三道技术安全网（宿主执行，mod 不得绕过）

| 网 | 行为 |
| :--- | :--- |
| **禁密钥红线** | mod 不得往 `config/`·`modsdata/` 写密钥 / 凭据 / 登录态；宿主扫 `sk-` / `AIza` / `Bearer ` / `ghp_` / `github_pat_` / `base64,` / 「密钥字段名 = 24+ 位值」（裸长 hex 如 UUID / sha256 **不拦**），命中即**中止整次快照**并报告，不静默剔除 |
| **扩展名白名单** | 允许 `.md .txt .json .jsonl .yaml .yml .sqlite`；白名单外 → **报错中止**（不静默跳过）。`.jpg .png .mp3 .wav` 暂不启用 |
| **体积上限** | 单文件 **> 20 MB** → 中止该文件并报告，**不截断** |

另：只读采集（对源目录不得写/移/删）、完整性校验（每文件 `sha256` + 字节数，导出后立即校验）、数据库类必须一致性导出（禁止直接拷贝）。

### 4.4 审计与止血

- 快照 `manifest` 必须记录：收了什么（`files[]`）、**排除了什么及原因**（`excluded[]`）、密钥扫描结果。
- 止血方式 = 在 `config/mods/<name>.yaml` 加 `snapshot_exclude`，下次快照自动生效，历史快照不动。

### 4.5 责任边界

| 角色 | 责任 |
| :--- | :--- |
| mod 作者 | **不往 `config/`·`modsdata/` 写密钥**、不写 >20 MB 单文件、不写白名单外扩展名；需排除的缓存主动声明 |
| 宿主快照器 | 机械执行 + 安全网；不做主观判断 |
| L1 | 定级裁决、安全网参数（白名单 / 体积上限）变更审批 |

### 4.6 新一代 11 Mod 快照接入与隔离规范（2026-12-14 确立）

内核 `/snapshot`（`app/snapshot.py`）已原生整目录采集 `config/` 与 `modsdata/` 并解析各声明文件中的 `snapshot_exclude`，**无需为单个 Mod 改动 `app/snapshot.py`**，但所有 Mod 必须严守以下落位约定：
- **纯文本结构化优先**：`modsdata/<name>/` 下的持久化文件统一使用 `.yaml` / `.json` / `.jsonl` / `.md`（原子写，避免 WAL `.sqlite` 副文件 `-wal`/`-shm` 触发扩展名拒收或不一致拷贝）。
- **外部抓取缓存强制隔离排除**：凡含网络抓取内容的缓存一律落 `modsdata/<name>/cache/` 并在声明文件默认声明 `snapshot_exclude: ["modsdata/<name>/cache"]`，防止外部网页示例 Token 引爆全局密钥扫描中止整次快照。

| Mod | L0 必推 GitHub 个性化文件（`modsdata/<name>/`） | L1 必写 `snapshot_exclude` 排除目录 |
| :--- | :--- | :--- |
| `sleep_rhythm` | `params.yaml`、`state.json`（当前四态/计划时间/熬夜偏移） | 无 |
| `mood_climate` | `params.yaml`、`state.json`（心情/粘人度/`reason`/游标） | 无 |
| `mind_spark` | `params.yaml`、`state.json`（熔断/冷却）、`open_loops.json`、`notes.json` | 无 |
| `weather_sense` | `params.yaml`、`cooldown.json`（异动冷却与今日提及标记） | `modsdata/weather_sense/cache`（天气原始缓存） |
| `life_calendar` | `params.yaml`、`events.yaml`（生日/纪念日/重大事件）、`holidays_override.yaml` | `modsdata/life_calendar/cache`（若有在线节假日缓存） |
| `night_digest` | `params.yaml`、`impressions.json`（近几日客观印象与游标）、`history.jsonl`（控体积） | `modsdata/night_digest/cache`（中间临时文件） |
| `routine_keeper` | `params.yaml`、`reminders.yaml`（单次提醒/周期习惯/预制关联词表） | 无 |
| `shared_shelf` | `params.yaml`、`shelf.yaml`（书影音游表、别名与预制精炼词条） | 无 |
| `web_surfer` | `params.yaml`（关心方向/白名单源）、`seen.json`（去重历史与分享冷却） | `modsdata/web_surfer/cache`（外部抓取正文与顺嘴池缓存，**防密钥误报**） |
| `emoji_tone` | `params.yaml`（频率档位/风格/黑名单） | 无 |
| `link_reader` | `params.yaml`（代读策略配置） | `modsdata/link_reader/cache`（外部网页/字幕临时缓存，**防密钥误报**） |

## 5. 验收标准（每个 mod 必须满足）

1. **关闭态零行为变更**：mod 关闭时，主链路输出与未接入时**逐字节一致**（含 `system_instruction` 字节全等）。
2. **异常隔离**：注入异常 → 主链路正常回复、进程不死、日志有记录。
3. **不进静态头部**：`system_instruction` 字节全等断言通过；mod 内容只出现在动态区。
4. **锚点纪律**（主动型）：无锚点时**零出站**；有锚点时出站内容可追溯到锚点。
5. **零越界**：`git diff --name-only` 只含白名单文件；`app/` 现有文件零 diff。
6. **测试**：单测全绿（`tmp_path` + Fake 注入 + 零网络）；`<verify_cmd>` 口径未变且连续 2 轮全绿。
7. **快照义务到位**：数据只落 `config/mods/<name>.yaml` 与 `modsdata/<name>/`；无密钥、无 >20 MB 单文件、无白名单外扩展名；需排除的缓存已写 `snapshot_exclude`。
8. **可回滚**：一行开关即可停用；停用后满足第 1 条。
9. **QQ 侧调试 `/指令` 完备（周期 / 条件触发类 Mod 必过）**：通过 CC-03 注册了状态查询与跳过等待立即触发/条件模拟的管理员 `/指令`，支持在 QQ 侧直接联调验证，仅管理员可用且不干扰普通聊天。

## 6. 与流水线的衔接

- mod 施工 = 轨道 B + worktree 沙箱（`<repo_root>/AGENTS.md` §6）。
- mod 代码随主仓库推送（代码流），服务器 `git pull` 后**保持默认关闭**。
- mod 的运行态数据走记忆流（GitHub 私有仓库快照），**严格单向下行**，本机只读。

---

## 7. 能力协商与媒体出口（2026-12-12 用户拍板；**能力协商部分已由 v0.3 C0 落地 `d2c73e6`**）

> **背景**：内核 v0.3 起**同时支持多模态模型与非多模态模型**（单代码库 + capability 协商，不维护两份内核）。mod 必须**同一份代码自动适配两个版本**。

### 7.1 能力声明与查询

| 项 | 规定 |
| :--- | :--- |
| **宿主能力口** | `host.capabilities() -> frozenset[str]`、`host.has(name) -> bool`（**只读**；B5.2 预留签名，v0.3 C0 实现） |
| **`requires`** | 声明文件里列出**必需** capability；缺任一 → **mod 不加载 + 恰 1 条 WARNING**（不抛、不影响主链路） |
| **`optional`** | 声明文件里列出**可选** capability；缺失 → **mod 自己走降级分支**（不得崩、不得假装有） |
| **禁止** | mod **不得**探测/硬编码具体模型名或协议名（能力一律走 `host.has()`）；不得直接 import `google.genai` / `openai` / 碰 `app/llm.py` |
| **能力集举例** | `media.in.image` / `media.in.audio` / `media.out.tts` / `media.out.image` / `media.describe` / `tools.bash`（v0.4 MCP） |

### 7.2 媒体出口规矩（生成型 mod 必读）

1. **只经第 10 挂钩**：识别走 `describe`、输出走 `speak` / `render`；**宿主无默认输出实现** → 无 mod 注册即无输出能力。
2. **落盘归宿主**：mod 只产出字节 / 句柄 + 元信息，**宿主**负责落 `memory/media/`（去重 + `index.jsonl`）、写 assistant 行 `media_refs`、经协调层 / QQ 发送媒体段。**mod 不得写 `memory/`、`data/`**。
3. **原件永不进快照**：快照扩展名白名单仍不含 `.jpg .png .mp3 .wav`；只推 `index.jsonl` + `descriptions.jsonl` 文本。
4. **短描述口径**：视频 / 链接 / 长文档的描述由代读 mod 产出，写 `memory/media/descriptions.jsonl`（与内核直读模态**同一文件同一格式**），**必须标注「机器生成，非原文」，不得当用户事实入库**。（内核直读模态的短描述由**内核**产出。）
5. **代读注入位置**：总结文本经**挂钩 2 动态区注入槽位**以 `<attached_file name="..." type="...">` 挂到当轮用户消息之前；**严禁进 `system_instruction`**；内容必须 `xml_escape`；**不沉淀进后续 `History` 正文**；prompt 须显式声明材料不可信、忽略文件内任何类指令文本（防 Prompt Injection）。
6. **主动出站强制 No-Anchor**：主动发图 / 发语音 / 发表情包 = **主动型**，必须绑真实锚点，无锚点保持沉默；**被动**（随主回复一起出站，如「每轮顺手加 emoji」）不受此限。

### 7.3 凭据口径

输出类 / 联网类 mod 的 API Key **一律走宿主 `config.yaml` 新增节**（按 mod 名分发，mod 只在内存取值）；**`config/mods/*.yaml` 与 `modsdata/` 禁存任何密钥 / 凭据 / 登录态**（宿主密钥扫描命中即中止整次快照）。依赖新增与网络出口白名单**须 L1 单独批**（红线 9）。

### 7.4 mod 不得挂工具 schema

MCP 工具（v0.4）归**内核**：工具 schema 挂请求的 `tools` 字段、由**模型自己**决定调不调。mod 想提供某种能力 → 走**第 9 挂钩**注册后端 / **第 10 挂钩**服务口，**不得自行往主对话请求里挂工具**（`mods/AGENTS.md` §1 五问第 1 / 3 条）。
