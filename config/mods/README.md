# config/mods/ —— mod 声明目录

> 落地批次：v0.2 **B5.1**（`PLAN.md` §10.2.12）。宿主实现见 `app/mod_host.py`（B5.1 落地后）。

## 目录约定

| 项 | 规定 |
| :--- | :--- |
| 声明文件 | `config/mods/<name>.yaml`，**mod 名由文件名决定** |
| 模板 | `config/mods/<name>.example.yaml` **入库**；本地 `config/mods/<name>.yaml` **被 `.gitignore` 忽略** |
| 数据 | `modsdata/<name>/`（主仓库忽略，**整目录进快照**） |
| 密钥 | **严禁**写入本目录与 `modsdata/`（宿主密钥扫描命中即中止整次快照） |

## 声明字段（B5.1 口径）

```yaml
enabled: false              # 出厂默认 false；关闭态必须零行为变更
module: "mods.<name>"       # 可导入路径；解析后必须落在 <repo_root>/mods/<name>/ 内
snapshot_exclude: []        # 可选；路径相对仓库根（如 "modsdata/<name>/cache"）
```

- **未知字段或类型错** → 该 mod 视为未启用 + 1 条 WARNING，宿主不抛异常。
- 宿主总开关 `mod_host.enabled`（`config.yaml`，默认 `false`）为 `false` 时**不读本目录、不 import 任何 mod 代码**。
- `snapshot_exclude` 沿用 `PLAN.md` §9.6 口径：路径**相对仓库根**，不是相对 mod 目录。

## 写权限

mod 对内核数据**默认只读**（`raw_logs` 窗口 / 召回结果 / `system_state`）。写权限须 **L1 单独立项授权**。
