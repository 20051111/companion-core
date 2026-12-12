<!--
  USER.example.md —— 常驻用户画像模板（Companion-Core v0.3 模板脱敏，2026-12-12）

  用法：
    1. 复制到 memory/USER.md 后逐项填写；**复制后请删除本文件全部 <!-- --> 注释块**
       （注释会随 <user_profile> 一起进 system_instruction）。
    2. 真实 memory/USER.md 属个人数据：**主仓库永不入库**（memory/ 整目录已 .gitignore）；
       本模板**不与真实文件自动同步**，**零私人内容**。
    3. 本文件被静态锁死在 system_instruction 头部（<user_profile>），逐字节稳定吃满 Prompt Cache ——
       **保持极简**：只写决定日常相处底色的常驻画像，**不要**写时间戳、近期状态或一次性事实。

  什么不该写在这里：
    · 私有词条 / 项目名 / 专属外号 / 暗语 → 走 v0.2 双通道向量库的 `glossary` 通道（Upsert + 豁免衰减），
      **不要**在 USER.md 里维护静态词典（会制造"上帝视角全知感"且需手动维护）。
    · 一次性事实 / 近期计划 / 情绪状态 → 走 `events` 通道与 <recent_sessions> / <mood_momentum> 动态区。
    · 任何密钥、账号、联系方式、精确住址 → **一律不写**。

  写权限口径（AGENTS.md §4.5）：
    · 当前版本 USER.md 由**用户手写**，程序只读它拼进 system_instruction。
    · 若将来由程序自动维护，**只允许按结构化区块（[Hard_Constraints] / [Shared_Glossary] / [Current_Context]）
      确定性追加或更新**，**严禁 LLM 全文覆写**；程序自动修改前必须在 memory/ 内执行 git commit。
    · v0.3.1 玻璃盒面板的在线编辑属**用户手写**通道，同样守上述口径。
-->

<name>{{用户称呼}}</name>
<location>{{地区 / 城市（只写影响生活语境对齐的粒度，不写精确住址）}}</location>
<background>
{{长期背景：身份 / 学业或职业方向 / 持续性的现状。一次性短期计划不要写在这里。}}
</background>
<schedule>
{{作息特征：工作日与周末的节奏、是否常熬夜、什么时候可能来找你聊天。}}
</schedule>
<interests>
{{日常爱好（写类别与偏好，不硬编码具体私有项目词条——那些走 glossary 通道）。}}
</interests>
<communication>
{{语言与沟通偏好：用什么语言、是否夹带术语、偏好简短还是详细、忌讳什么表达方式。}}
</communication>
