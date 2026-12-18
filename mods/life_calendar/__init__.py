"""``life_calendar`` 包骨架（Stage 1 · 日历底座与事件清单）。

本阶段**只交付可导入包骨架**，宿主挂钩（``on_process_start`` / ``dynamic_blocks`` /
``on_rule_hits`` / ``scheduled_jobs`` / ``bind_commands`` / ``on_event`` 等）留待后续 Stage 实现。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md）：

- **不改本体**：不修改主项目 ``app/`` 下任何现有文件，不改主链路入口与协调层公开契约；
  本模块**不 import** 宿主包，也不 import 任何兄弟 mod。
- **不进静态头部**：任何日历内容只走动态区尾部注入（``dynamic_blocks``），
  **绝不进** ``system_instruction``。
- **默认关闭**：出厂 ``enabled = false``；关闭态主链路输出与静态头逐字节不变、
  零额外 IO、零日志、零网络。
- **零网络、零 LLM**：公历/农历/中国法定节假日与调休补班一律由内置纯代码表驱动判定；
  不发起任何网络请求，不调用任何模型或 ``fast_worker``。
- **模块级零 IO**：import 本模块不读文件、不写文件、不打日志、不起任何线程 / 子进程 /
  后台执行体；``params.yaml`` / ``events.yaml`` / ``holidays_override.yaml`` 只在后续 Stage 的
  运行期钩子内按需读取。
- **失败隔离**：后续钩子异常一律记脱敏日志并返回安全默认值，绝不抛给宿主，
  绝不吞异常伪装成功。
- **数据隔离**：运行态与个性化数据只落 ``<repo_root>/modsdata/life_calendar/``，
  严禁写 ``memory/``、``data/`` 或仓库根其它位置。
- **零虚构编造**：不编造线下经历、物理动作、生理感受或情绪借口；无锚点保持沉默。
"""

MOD_NAME = "life_calendar"

__all__ = ["MOD_NAME"]
