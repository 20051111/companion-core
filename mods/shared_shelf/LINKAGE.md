# `shared_shelf` —— 联动规格（LINKAGE）

> 本文件专门维护 `shared_shelf` 与其它 Mod 之间的订阅挂载、只读状态暴露与独立降级约定；本 Mod 自身的独立设计见 [DESIGN.md](./DESIGN.md)。  
> **状态**：代码已交付（mods 轨 M9）；下述夜间协作口径为**实际落地的公开契约**，生产自动挂卡仍需外部装配。  
> 全局跨 Mod 盘点索引见 [MOD_LINKAGE.md](../MOD_LINKAGE.md)。

---

## 一、独立降级底线

卸载或关闭所有其它 Mod（含 `night_digest`）时，`shared_shelf` 仍可依靠已积累或用户手动维护的本地书架清单，独立完成白天的双路正则匹配与现成词条拼接；仅自动从聊天增量建表能力随 `night_digest` 关闭而暂停。

---

## 二、对外产出（只读共享，不主动打扰）

- **暴露的只读状态**（`exposed_state()`，纯 JSON dict）：`{total, by_category: {book/movie/series/anime/game/music: [{title, aliases, category, status, note, last_mentioned_at, mention_count, source_msg_id}, ...]}}`，每个类别最多 `params.max_inventory_entries` 条（按强态度 → 最近提及排序）。**只暴露按类别摘要，绝不暴露全表**；供未来如 `web_surfer` 等需要了解用户兴趣偏好的 Mod 只读参考。
- **明确不主动向 `mind_spark` 推骚扰引信**：保持安静陪伴定位，不主动催更；本 Mod 不发布任何事件。

---

## 三、对外消费（可选）

| 来源 Mod | 消费方式 | 联动表现 | 状态 |
| :--- | :--- | :--- | :--- |
| `night_digest` | 挂载提示词插入槽位 + 接收睡后统一提取回传 | 每天睡后在全生态一次分析中，静默预生成或增量更新聊过的书/影/剧/番/游/音条目（含常用简称别名、状态与现成精炼词条），白天零模型开销直接拼接 | ✅ 代码已交付（挂卡需外部装配，见 §四） |

---

## 四、夜间协作的实际落地口径

1. **挂卡必须由外部装配方显式传入公开回调**：本 Mod 提供 `bind_digest_card(register)`，需外部装配方调用
   `shared_shelf.bind_digest_card(night_digest.register_digest_card)`（公开三参数契约 `register_digest_card(slot, prompt_fragment, schema) -> bool`）。本 Mod **不 import 兄弟 mod、不自行发现 `night_digest`**；宿主当前未提供通用挂卡钩子，**在此之前生产环境不会自动挂卡**（单测中的 Fake 回调与测试侧显式装配不代表宿主已自动挂载）。任务卡槽位名 `shared_shelf`。
2. **回传只消费公开事件**：仅处理 `on_night_digest_done` 的 `payload.slots["shared_shelf"]`（配合 `payload.start_id` / `end_id` / `dropped`），来源编号必须落在宿主活跃窗口内的**真实用户非空正文行**；落盘成功后经保留的规则句柄热更新词表。
3. **立即触发走 `night_digest` 自己的口**：夜间提取由 `night_digest` 驱动，需立即执行请用 `/night_digest run`；本 Mod 的 `/shelf card` 只展示槽位与挂载状态，**不调用任何模型、不广播其它 Mod 的事件**。
4. **静默降级**：`night_digest` 未启用 / 未回传 / 槽位被丢弃 / 无只读视图 / 校验失败时**零写入、零重试、零猜测**，只记脱敏 WARNING（阶段标识 + 异常类型名，不记作品名、词条或对话原文）；白天规则命中与手动维护的书架照常可用。
