# mods/ —— Mod 规划与开发规范

> **状态**：宿主接口基础层（挂钩 1–12、v0.3 C0 能力协商）及 CLI / QQ 双入口均已落地；Mod 所需的内核底座升级 **CC-01～CC-11（含第 12 挂钩动态规则匹配总线、受控联网探索与过期记忆卫生）已全部合入 `main`**，详见 [CORE_CHANGES.md](./CORE_CHANGES.md)。当前已实装 9 个 Mod（`weather_sense` / `life_calendar` / `sleep_rhythm` / `mood_climate` / `mind_spark` / `night_digest` / `routine_keeper` / `shared_shelf` / `link_reader`）；`web_surfer` 标注为 **`[规划中 / 暂搁置，未实装]`**，`emoji_tone` 已移出 v0.3.1 发行版。  
> **叠加关系**：本目录规范叠加在全局规范与 `<repo_root>/AGENTS.md`（项目红线）之上；冲突时以项目红线为准。

---

## 一、根目录权威文档（7 份，职责互斥零冗余）

| 文件 | 唯一职责 |
| :--- | :--- |
| [MODLIST.md](./MODLIST.md) | **唯一权威 Mod 总清单与产品梯队**（新一代 11 个定稿 Mod、重构砍掉/归核记录、施工硬约束速查） |
| [DEV_ORDER.md](./DEV_ORDER.md) | **唯一权威实际开发顺序表**（宿主前置 Gate、Mod 先后、分阶段交付、联调顺序与当前阻塞） |
| [MOD_LINKAGE.md](./MOD_LINKAGE.md) | **全局联动总表**（汇总所有 Mod 的只读状态、事件广播、外部引信口与冲突优先级裁决） |
| [CORE_CHANGES.md](./CORE_CHANGES.md) | **全局内核改造总表**（汇总所有 Mod 依赖的内核/宿主改造项 CC-01～CC-11 落地状态） |
| [AGENTS.md](./AGENTS.md) | **Mod 开发与行为铁律**（工程红线、零虚构/原则性/双边同步行为红线、禁止清单、施工纪律） |
| [MOD_SPEC.md](./MOD_SPEC.md) | **Mod 技术与行为标准**（行为设计总则、挂钩权威签名、`fast_worker` 统一调用规范、快照义务、验收标准） |
| [README.md](./README.md) | 本入口索引与单 Mod 文档标准 |

> 旧版验证宿主用的 4 个初代标杆代码（`human_state` / `mood_state` / `ambient_context` / `heartbeat_mind`）已于 2026-12-14 从仓库删除，可从 Git 历史追溯；本目录不再包含任何旧版代码。
> **排期口径**：产品梯队看 `MODLIST.md`，实际先做谁与何时开工看 `DEV_ORDER.md`。

---

## 二、单 Mod 专属目录标准（2026-12-13 确立）

每个 Mod 目录 `mods/<name>/` 统一按以下文档结构沉淀设计：
- **`DESIGN.md`**（必选）：本 Mod 自身的独立功能、行为表现与减法清单（聚焦体验表现，不掺杂跨 Mod 耦合细节）；
- **`LINKAGE.md`**（必选）：本 Mod 专属的对外产出、外部消费、独立降级底线与冲突裁决，并同步登记到 [MOD_LINKAGE.md](./MOD_LINKAGE.md)；
- **`CORE_CHANGES.md`**（按需，凡涉及内核/宿主改造必建）：本 Mod 依赖的内核改造要求与关闭态零变更约束，并同步登记到 [CORE_CHANGES.md](./CORE_CHANGES.md)。

---

## 三、落位与上线口径

1. **代码与文档**：`mods/<name>/` 放主仓库内，按批次走 worktree 沙箱流水线；合并推送后服务器 `git pull` 保持默认关闭，逐个验证再开。
2. **配置与数据**：声明文件放 `<repo_root>/config/mods/<name>.yaml`（模板 `*.example.yaml` 入库，字段 `enabled` / `module` / `snapshot_exclude` / `network` / `requires` / `optional`）；运行态参数与数据放 `<repo_root>/modsdata/<name>/`，**两目录均禁存任何密钥或凭据**。
