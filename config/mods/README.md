# config/mods/ —— mod 声明目录

> 宿主声明加载与校验实现见 `app/mod_host.py`。

## 目录约定

| 项 | 规定 |
| :--- | :--- |
| 声明文件 | `config/mods/<name>.yaml`，**mod 名由文件名决定** |
| 模板 | `config/mods/<name>.example.yaml` **入库**；本地 `config/mods/<name>.yaml` **被 `.gitignore` 忽略** |
| 数据 | `modsdata/<name>/`（主仓库忽略，**整目录进快照**） |
| 密钥 | **严禁**写入本目录与 `modsdata/`（宿主密钥扫描命中即中止整次快照） |

## 声明字段（宿主严格白名单）

```yaml
enabled: false              # 出厂默认 false；关闭态必须零行为变更
module: "mods.<name>"       # 可导入路径；解析后必须落在 <repo_root>/mods/<name>/ 内
snapshot_exclude: []        # 可选；路径相对仓库根（如 "modsdata/<name>/cache"）
network: false              # 可选；是否获批联网权限（默认 false，联网审批唯一来源）
requires: []                # 可选；必需的宿主 capability 列表，缺任一则不加载并记 WARNING
optional: []                # 可选；可选的宿主 capability 列表，缺失时由 Mod 自行降级
```

- **未知字段或类型错** → 该 mod 视为未启用 + 1 条 WARNING，宿主不抛异常；业务参数一律外置到 `modsdata/<name>/params.yaml`，不得写入本声明文件。
- 宿主总开关 `mod_host.enabled`（`config.yaml`，默认 `false`）为 `false` 时**不读本目录、不 import 任何 mod 代码**。
- `snapshot_exclude` 路径**相对仓库根**，不是相对 mod 目录。

## 写权限

mod 对内核数据**默认只读**（`raw_logs` 窗口 / 召回结果 / `system_state`）。写权限须 **L1 单独立项授权**。
