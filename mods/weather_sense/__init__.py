"""``weather_sense`` 包占位与边界声明（Stage 1：仅声明，**不含任何挂钩实现**）。

本文件当前只提供模块文档字符串与 ``MOD_NAME`` 常量，供后续 Stage 在同一文件上安全扩展
（``on_process_start`` / ``dynamic_blocks`` / ``scheduled_jobs`` / ``bind_rules`` /
``on_rule_hits`` / ``bind_commands`` / ``exposed_state`` / ``bind_peer`` 全部留待后续 Stage）。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md / MOD_SPEC.md §3）：

- **不改本体**：不修改 ``app/`` 下任何现有文件，不改 ``handle_turn`` / ``TurnCoordinator`` /
  ``ChatClient.chat()`` 契约。
- **不进静态头部**：任何气象内容只走动态区尾部注入，**绝不进** ``system_instruction``。
- **零主动通道**：不实现 ``poll_outbound`` / ``gate_signal``，不调用宿主主动回合或出站投递，
  不触碰 ``app/session.py`` 私有方法，不伪造 user 行；本 mod 只做「后台静默缓存 + 纯规则判定 +
  动态区注入 + 规则总线命中 + 事件投递」。
- **零外部依赖**：不 import ``app``、其它 mod、任何模型 SDK；只用标准库与既有 ``yaml``。
- **模块级零副作用**：import 本模块不读文件、不写文件、不打日志、不发起网络、不起任何后台执行体
  或并发 / 子进程类原语（源码扫描哨兵会拒绝此类模块名出现在 ``mods/**/*.py`` 中）。
- **失败隔离**：任何钩子异常 → 记日志并就地降级，绝不抛给宿主，绝不吞异常伪装成功。
- **默认关闭**：出厂 ``enabled = false``；关闭态主链路输出与静态头逐字节不变、零额外 IO、
  零日志、零网络。
- **零虚构编造**：不编造线下经历、物理动作、生理感受或情绪借口；无锚点保持沉默。
"""
from __future__ import annotations

__all__ = ("MOD_NAME",)

#: 宿主侧使用的 mod 名称（与 ``config/mods/weather_sense.yaml``、``modsdata/weather_sense/`` 一致）。
MOD_NAME = "weather_sense"
