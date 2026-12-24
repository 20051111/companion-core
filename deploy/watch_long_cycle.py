"""Read-only long-cycle supervision & 48h summary script for companion-core (QQ Bot server).

Strict safety guarantees:
- 100% READ-ONLY against repo files, memory/, data/episodic.db (?mode=ro), modsdata/, config.yaml.
- NEVER prints API keys, tokens, QQ numbers, raw conversation text, or memory content.
- Pure Python standard library (zero extra dependencies; works in both Windows and Linux .venv).

Usage:
  .venv/Scripts/python.exe deploy/watch_long_cycle.py --snapshot
  .venv/Scripts/python.exe deploy/watch_long_cycle.py --append ../companion_watch_48h.jsonl
  .venv/Scripts/python.exe deploy/watch_long_cycle.py --summary ../companion_watch_48h.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

_KEY_PATTERNS = re.compile(
    r"(?:sk-[A-Za-z0-9_\-]{6,}|AIza[A-Za-z0-9_\-]{6,}|ghp_[A-Za-z0-9_]{6,}|Bearer\s+\S+)",
    re.IGNORECASE,
)


def _fmt_ts(ts: Any) -> str:
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, ValueError, OverflowError):
            return ""
    return ""


def _git_head(repo: Path) -> str:
    try:
        r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _git_last_commits(repo: Path, n: int = 6) -> list[dict[str, str]]:
    if not (repo / ".git").exists():
        return []
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "log", f"-n{n}", "--format=%ct\t%ci\t%s"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            return []
        rows = []
        for line in r.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                rows.append({"ts": parts[0], "iso": parts[1], "subject": _KEY_PATTERNS.sub("[REDACTED]", parts[2])[:80]})
        return rows
    except Exception:
        return []


def _read_config_switches(cfg_path: Path) -> dict[str, Any]:
    """Extract ONLY boolean/enum switches via lightweight regex/yaml (zero secrets!)."""
    if not cfg_path.is_file():
        return {"exists": False}
    text = cfg_path.read_text(encoding="utf-8", errors="replace")
    out: dict[str, Any] = {"exists": True, "utf8_mojibake_risk": ("\ufffd" in text or "锟斤拷" in text)}
    try:
        import yaml  # optional; available in project .venv

        data = yaml.safe_load(text) or {}
        if isinstance(data, dict):
            aw = data.get("async_worker") or {}
            mh = data.get("mod_host") or {}
            sd = data.get("session_digest") or {}
            pb = data.get("purify_backend") or {}
            mb = data.get("mod_backend") or {}
            out.update({
                "c7_enabled": bool(data.get("c7_enabled", False)),
                "c7e_enabled": bool(data.get("c7e_enabled", False)),
                "async_worker_enabled": bool(aw.get("enabled", False)),
                "async_worker_mod_jobs": bool(aw.get("mod_jobs_enabled", False)),
                "drain_interval_s": aw.get("drain_interval_seconds", 600),
                "git_commit_interval_s": aw.get("git_commit_interval_seconds", 3600),
                "session_digest_enabled": bool(sd.get("enabled", True)),
                "mod_host_enabled": bool(mh.get("enabled", False)),
                "mod_host_url_body": bool(mh.get("url_body_enabled", False)),
                "purify_backend_kind": str(pb.get("kind") or ""),
                "mod_backend_kind": str(mb.get("kind") or ""),
            })
    except Exception:
        out["yaml_parsed"] = False
    return out


def _read_mod_declarations(root: Path) -> dict[str, dict[str, Any]]:
    cfg_dir = root / "config" / "mods"
    if not cfg_dir.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        import yaml
    except Exception:
        yaml = None
    for p in sorted(cfg_dir.glob("*.yaml")):
        if p.name.endswith(".example.yaml"):
            continue
        name = p.stem
        entry: dict[str, Any] = {"exists": True}
        if yaml is not None:
            try:
                d = yaml.safe_load(p.read_text(encoding="utf-8", errors="replace")) or {}
                if isinstance(d, dict):
                    entry["enabled"] = bool(d.get("enabled", False))
                    entry["network"] = bool(d.get("network", False))
            except Exception:
                entry["parse_error"] = True
        out[name] = entry
    return out


def _read_sqlite_counts(db_path: Path) -> dict[str, Any]:
    if not db_path.is_file():
        return {"exists": False}
    conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        res: dict[str, Any] = {"exists": True, "size_bytes": db_path.stat().st_size}
        if "memories" in tables:
            res["memories_by_channel"] = dict(conn.execute("SELECT channel, COUNT(*) FROM memories GROUP BY channel").fetchall())
        if "hard_facts" in tables:
            res["hard_facts_by_status"] = dict(conn.execute("SELECT status, COUNT(*) FROM hard_facts GROUP BY status").fetchall())
        if "profile_queue" in tables:
            rows = conn.execute("SELECT acknowledged, COUNT(*) FROM profile_queue GROUP BY acknowledged").fetchall()
            res["profile_queue_by_ack"] = {str(k): int(v) for k, v in rows}
        if "system_state" in tables:
            keys = [r[0] for r in conn.execute("SELECT key FROM system_state ORDER BY key").fetchall()]
            res["system_state_keys"] = keys[:30]
        return res
    finally:
        conn.close()


def _read_raw_log_meta(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False}
    count = 0
    last_id = 0
    last_ts = 0
    last_role = ""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            count += 1
            try:
                obj = json.loads(line)
                last_id = int(obj.get("msg_id") or last_id)
                last_ts = int(obj.get("ts") or last_ts)
                last_role = str(obj.get("role") or "")
            except Exception:
                pass
    return {
        "exists": True,
        "lines": count,
        "last_msg_id": last_id,
        "last_ts": last_ts,
        "last_ts_iso": _fmt_ts(last_ts),
        "last_role": last_role,
    }


def _read_session_digest_meta(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False, "count": 0}
    count = 0
    last_ts = 0
    last_msg_id = 0
    last_model = ""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            count += 1
            try:
                obj = json.loads(line)
                last_ts = int(obj.get("ts") or last_ts)
                last_msg_id = int(obj.get("last_msg_id") or last_msg_id)
                last_model = str(obj.get("model") or "")
            except Exception:
                pass
    return {
        "exists": True,
        "count": count,
        "last_ts": last_ts,
        "last_ts_iso": _fmt_ts(last_ts),
        "last_msg_id": last_msg_id,
        "last_model": last_model,
    }


def _read_mod_json_scalars(path: Path, keys: tuple[str, ...]) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False}
    info: dict[str, Any] = {
        "exists": True,
        "mtime": int(path.stat().st_mtime),
        "mtime_iso": _fmt_ts(path.stat().st_mtime),
        "size_bytes": path.stat().st_size,
    }
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            scalars: dict[str, Any] = {}
            for k in keys:
                if k in data:
                    v = data[k]
                    if isinstance(v, (bool, int, float, type(None))):
                        scalars[k] = v
                    elif isinstance(v, str) and len(v) <= 48:
                        scalars[k] = v
                    elif isinstance(v, (list, dict)):
                        scalars[f"{k}_count"] = len(v)
            info["scalars"] = scalars
    except Exception:
        info["parse_error"] = True
    return info


def _count_yaml_items(path: Path, list_key: str | None = None) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False, "count": 0}
    info: dict[str, Any] = {"exists": True, "mtime_iso": _fmt_ts(path.stat().st_mtime)}
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
        if list_key and isinstance(data, dict) and isinstance(data.get(list_key), list):
            info["count"] = len(data[list_key])
        elif isinstance(data, list):
            info["count"] = len(data)
        elif isinstance(data, dict):
            info["count"] = len(data)
        else:
            info["count"] = 0
    except Exception:
        info["count"] = -1
    return info


def _scan_server_log(log_path: Path, max_lines: int = 2000) -> dict[str, Any]:
    if not log_path.is_file():
        return {"exists": False}
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    counters = {
        "error_lines": 0,
        "traceback_lines": 0,
        "warning_lines": 0,
        "redline_hits": 0,
        "purify_failures": 0,
        "night_digest_mentions": 0,
        "mood_eval_mentions": 0,
        "settle_mentions": 0,
    }
    for line in lines:
        if " ERROR " in line or line.startswith("ERROR"):
            counters["error_lines"] += 1
        if "Traceback (most recent call last):" in line:
            counters["traceback_lines"] += 1
        if " WARNING " in line or line.startswith("WARNING"):
            counters["warning_lines"] += 1
        if "redline" in line.lower() or "红线" in line:
            counters["redline_hits"] += 1
        if "purification attempt failed" in line:
            counters["purify_failures"] += 1
        if "night_digest" in line:
            counters["night_digest_mentions"] += 1
        if "mood_climate" in line:
            counters["mood_eval_mentions"] += 1
        if "settle" in line.lower():
            counters["settle_mentions"] += 1
    return {"exists": True, "scanned_tail_lines": len(lines), "size_bytes": log_path.stat().st_size, "counters": counters}


def collect_snapshot(root: Path, log_path: Path) -> dict[str, Any]:
    now_dt = datetime.now()
    mem = root / "memory"
    modsdata = root / "modsdata"
    user_md = mem / "USER.md"
    return {
        "ts": int(now_dt.timestamp()),
        "iso": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "hour": now_dt.hour,
        "repo_head": _git_head(root),
        "config": _read_config_switches(root / "config.yaml"),
        "mod_declarations": _read_mod_declarations(root),
        "sqlite": _read_sqlite_counts(root / "data" / "episodic.db"),
        "raw_log": _read_raw_log_meta(mem / "raw_logs.jsonl"),
        "session_digest": _read_session_digest_meta(mem / "session_summaries.jsonl"),
        "user_md": {
            "exists": user_md.is_file(),
            "bytes": user_md.stat().st_size if user_md.is_file() else 0,
            "mtime_iso": _fmt_ts(user_md.stat().st_mtime) if user_md.is_file() else "",
        },
        "memory_git_last6": _git_last_commits(mem, 6),
        "mods": {
            "sleep_rhythm": _read_mod_json_scalars(
                modsdata / "sleep_rhythm" / "state.json",
                ("state", "entered_at", "cycle_id", "late_offset_minutes", "makeup_minutes", "pending_count"),
            ),
            "mood_climate": _read_mod_json_scalars(
                modsdata / "mood_climate" / "state.json",
                ("mood", "clinginess", "cursor", "last_eval_at", "updated_at"),
            ),
            "mind_spark": _read_mod_json_scalars(
                modsdata / "mind_spark" / "state.json",
                ("awaiting_reply", "last_proactive_at", "last_replied", "outcome_settled", "last_user_msg_id", "notes", "open_loops"),
            ),
            "night_digest": _read_mod_json_scalars(
                modsdata / "night_digest" / "impressions.json",
                ("cursor", "last_digest_at", "last_start_id", "last_end_id", "last_slots", "last_dropped"),
            ),
            "life_calendar_events": _read_mod_json_scalars(
                modsdata / "life_calendar" / "auto_events.json",
                ("events",),
            ),
            "shared_shelf_items": _count_yaml_items(modsdata / "shared_shelf" / "shelf.yaml", "items"),
            "routine_keeper_reminders": _count_yaml_items(modsdata / "routine_keeper" / "reminders.yaml", "reminders"),
            "weather_cache": _read_mod_json_scalars(modsdata / "weather_sense" / "cache" / "forecast.json", ()),
        },
        "server_log": _scan_server_log(log_path),
    }


def render_summary(watch_file: Path) -> str:
    if not watch_file.is_file():
        return f"未找到监督记录文件：{watch_file}"
    snaps = [json.loads(l) for l in watch_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    if not snaps:
        return "监督记录为空。"
    first, last = snaps[0], snaps[-1]
    hours = round((last["ts"] - first["ts"]) / 3600.0, 2)

    lines = [
        f"# Companion-Core 长周期监督汇总报告（脱敏）",
        f"- **覆盖窗口**：`{first['iso']}` → `{last['iso']}`（共 **{len(snaps)}** 次打卡，跨度 **{hours} 小时**）",
        f"- **内核 Commit**：首帧 `{first.get('repo_head')}` → 末帧 `{last.get('repo_head')}`",
        "",
        "## 一、核心配置开关体检",
    ]
    cfg = last.get("config") or {}
    flags = [
        ("async_worker.enabled", cfg.get("async_worker_enabled")),
        ("c7_enabled", cfg.get("c7_enabled")),
        ("c7e_enabled", cfg.get("c7e_enabled")),
        ("session_digest.enabled", cfg.get("session_digest_enabled")),
        ("mod_host.url_body_enabled", cfg.get("mod_host_url_body")),
        ("UTF-8 乱码风险", cfg.get("utf8_mojibake_risk")),
    ]
    lines.append("- " + " ｜ ".join(f"`{k}={v}`" for k, v in flags))

    # Deltas
    def _d(path_fn):
        return path_fn(first), path_fn(last)

    sd0, sd1 = _d(lambda s: (s.get("session_digest") or {}).get("count", 0))
    mem0, mem1 = _d(lambda s: (s.get("sqlite") or {}).get("memories_by_channel") or {})
    hf0, hf1 = _d(lambda s: (s.get("sqlite") or {}).get("hard_facts_by_status") or {})
    pq0, pq1 = _d(lambda s: (s.get("sqlite") or {}).get("profile_queue_by_ack") or {})
    nd0, nd1 = _d(lambda s: ((s.get("mods") or {}).get("night_digest") or {}).get("scalars") or {})
    mc0, mc1 = _d(lambda s: ((s.get("mods") or {}).get("mood_climate") or {}).get("scalars") or {})
    cal0, cal1 = _d(lambda s: (((s.get("mods") or {}).get("life_calendar_events") or {}).get("scalars") or {}).get("events_count", 0))
    sh0, sh1 = _d(lambda s: ((s.get("mods") or {}).get("shared_shelf_items") or {}).get("count", 0))
    wc0, wc1 = _d(lambda s: ((s.get("mods") or {}).get("weather_cache") or {}).get("mtime_iso", ""))

    # Sleep rhythm anti-ping-pong check (07:00-12:00)
    sleep_seq = []
    morning_sleep_flags = []
    for s in snaps:
        st = ((s.get("mods") or {}).get("sleep_rhythm") or {}).get("scalars") or {}
        state_name = st.get("state", "?")
        sleep_seq.append(f"{s['iso'][5:16]}:{state_name}")
        if 7 <= int(s.get("hour", 0)) < 12 and state_name == "SLEEPING":
            morning_sleep_flags.append(s["iso"])

    # Auto git commits check
    git_commits = last.get("memory_git_last6") or []
    auto_commits = [c for c in git_commits if "auto-commit" in c.get("subject", "")]

    lines += [
        "",
        "## 二、长周期项逐项判定",
        "| 验收项 | 首帧 → 末帧变化 | 判定参考 |",
        "| :--- | :--- | :--- |",
        f"| **K-13 自动 Git** | 最近 6 条含 `{len(auto_commits)}` 条 `auto-commit` | {'✅ 有自动提交' if auto_commits else '⚠️ 未见 auto-commit'} |",
        f"| **K-15 空闲摘要** | `session_summaries`: `{sd0}` → `{sd1}`（Δ={sd1 - sd0}） | {'✅ 已自然产出' if sd1 > sd0 else '⏳ 尚无新增'} |",
        f"| **K-09/10 记忆与硬事实** | memories `{mem0}` → `{mem1}`；hard_facts `{hf0}` → `{hf1}` | 观察持续增长 |",
        f"| **K-11/12 画像日结** | profile_queue `{pq0}` → `{pq1}`；`USER.md` `{first.get('user_md',{}).get('bytes',0)}`B → `{last.get('user_md',{}).get('bytes',0)}`B | 看 pending(0)→acked(1) |",
        f"| **`night_digest`** | `{nd0}` → `{nd1}` | {'✅ 游标/时间推进' if nd1 != nd0 else '⏳ 未触发新反刍'} |",
        f"| **`life_calendar` B** | events 计数 `{cal0}` → `{cal1}` | {'✅ 新增事件' if cal1 > cal0 else '⏳ 无新增'} |",
        f"| **`shared_shelf`** | items 计数 `{sh0}` → `{sh1}` | {'✅ 新增词条' if sh1 > sh0 else '⏳ 无新增'} |",
        f"| **`mood_climate`** | `{mc0}` → `{mc1}` | {'✅ 评估推进' if mc1.get('last_eval_at') != mc0.get('last_eval_at') else '⏳ 评估时间未变'} |",
        f"| **`sleep_rhythm` 防乒乓** | 轨迹：`{' -> '.join(sleep_seq[-8:])}` | {'❌ 上午出现回睡: ' + ', '.join(morning_sleep_flags) if morning_sleep_flags else '✅ 07:00-12:00 无异常回睡'} |",
        f"| **`weather_sense` 缓存** | `forecast.json` mtime `{wc0}` → `{wc1}` | {'✅ 缓存已刷新' if wc1 and wc1 != wc0 else '⏳ 时间戳未变'} |",
        "",
        "## 三、服务端日志告警统计（脱敏）",
        f"- 末帧日志统计：`{json.dumps((last.get('server_log') or {}).get('counters') or {}, ensure_ascii=False)}`",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Companion-Core 只读长周期监督工具（绝不写生产数据、绝不打印敏感内容）")
    parser.add_argument("--root", default=str(REPO_ROOT), help="仓库根目录（默认当前仓库）")
    parser.add_argument("--log", default="data/qq_bot.log", help="服务端日志路径（相对 root 或绝对路径）")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--snapshot", action="store_true", help="输出单次只读 JSON 快照")
    group.add_argument("--append", metavar="FILE", help="追加一次只读快照到仓库外 JSONL 文件")
    group.add_argument("--summary", metavar="FILE", help="汇总 JSONL 多次打卡并输出 Markdown 验收报告")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    log_path = Path(args.log)
    if not log_path.is_absolute():
        log_path = root / log_path

    if args.summary:
        print(render_summary(Path(args.summary).resolve()))
        return 0

    snap = collect_snapshot(root, log_path)
    if args.snapshot:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return 0

    out_path = Path(args.append).resolve()
    for forbidden in (root / "memory", root / "data", root / "modsdata"):
        try:
            out_path.relative_to(forbidden.resolve())
            print(f"ERROR: 监督输出文件禁止放在生产目录内：{out_path}", file=sys.stderr)
            return 2
        except ValueError:
            pass
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(snap, ensure_ascii=False) + "\n")
    print(f"[OK] 已追加只读快照到 {out_path} ({snap['iso']}, head={snap['repo_head']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
