"""Read-only snapshot export and publication to a separate Git repository."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import yaml  # Already used by the app's configuration loader.

logger = logging.getLogger(__name__)

_MAX_BYTES = 20 * 1024 * 1024
_TEXT_SUFFIXES = {".md", ".txt", ".json", ".jsonl", ".yaml", ".yml"}
_ALLOWED_SUFFIXES = _TEXT_SUFFIXES | {".sqlite"}
_SECRET = re.compile(
    r"sk-[A-Za-z0-9]|AIza[0-9A-Za-z_-]|Bearer |ghp_[A-Za-z0-9]|github_pat_|base64,"
    # Bare long hex is an id/sha256 (UUID inserted_id, media sha256); only flag it behind a credential-looking key.
    r"|(?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[0-9A-Za-z_\-]{24,}",
    re.IGNORECASE,
)
_SNAPSHOT_ID = re.compile(r"[0-9]{8}-[0-9]{6}")
_CONFIG_INVALID = "未配置：data/snapshot.json 格式无效"
_CONFIG_MISSING = "未配置：缺少 data/snapshot.json"
_TOKEN_MISSING = "未配置：缺少 data/snapshot_token.txt"
_RUNNING = "快照正在进行中，请稍候"
_ACK = "快照生成中…"
_ASKPASS = '''#!/bin/sh
case "$1" in
  Username*) echo "x-access-token" ;;
  Password*) printf '%s' "$SNAPSHOT_TOKEN" ;;
esac
'''


class SnapshotError(Exception):
    """A safe, user-facing error; never construct one from subprocess output."""

    def __init__(self, message: str, *, category: str | None = None) -> None:
        super().__init__(message)
        self.category = category or message.split("：", 1)[0]


@dataclass(frozen=True)
class SnapshotConfig:
    repo: str
    branch: str
    keep_text: int = 10
    keep_db: int = 5
    token_path: Path = Path("snapshot_token.txt")


@dataclass(frozen=True)
class SnapshotMetadata:
    timezone: str | None = None
    models: dict | None = None
    window: dict | None = None
    purify_instruction_sha: str | None = None
    active_cursor_id: int | None = None
    retrieval: dict | None = None
    qq_enabled: bool | None = None


def _validate_destination(repo: str, branch: str) -> None:
    if (
        not repo or repo != repo.strip() or any(ord(char) < 32 for char in repo)
        or _SECRET.search(repo) or "::" in repo or repo.startswith("-")
        or not branch or branch.startswith("-") or _SECRET.search(branch)
        or not re.fullmatch(r"[A-Za-z0-9_./-]+", branch)
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))
        or ".." in branch or branch.endswith(".") or branch == "HEAD"
    ):
        raise SnapshotError(_CONFIG_INVALID)
    if "://" in repo:
        parsed = urlsplit(repo)
        if (
            parsed.scheme not in {"https", "ssh", "file"}
            or parsed.password is not None or parsed.query or parsed.fragment
            or (parsed.username is not None and (parsed.scheme != "ssh" or parsed.username != "git"))
        ):
            raise SnapshotError(_CONFIG_INVALID)
    elif not Path(repo).is_absolute() and "@" in repo and not repo.startswith("git@"):
        raise SnapshotError(_CONFIG_INVALID)


def load_snapshot_config(path: str | Path) -> SnapshotConfig | None:
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or set(payload) - {"repo", "branch", "keep_text", "keep_db", "token_path"}:
            raise ValueError
        repo, branch, token_path = (payload[key] for key in ("repo", "branch", "token_path"))
        keep_text, keep_db = payload.get("keep_text", 10), payload.get("keep_db", 5)
        if (
            any(not isinstance(x, str) or not x.strip() or "\0" in x for x in (repo, branch, token_path))
            or any(type(x) is not int or x < 1 for x in (keep_text, keep_db))
        ):
            raise ValueError
        _validate_destination(repo, branch)
        return SnapshotConfig(repo, branch, keep_text, keep_db, path.absolute().parent / token_path)
    except FileNotFoundError:
        return None
    except (OSError, KeyError, ValueError):
        raise SnapshotError(_CONFIG_INVALID) from None


def _linked(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _path_label(path: str) -> str:
    # A crafted file name must not turn an error into a credential disclosure.
    return "（路径已隐去）" if _SECRET.search(path) or any(ord(c) < 32 for c in path) else path


def _check_path(path: str) -> None:
    if _path_label(path) != path:
        raise SnapshotError("密钥扫描命中：文件路径已隐去")


def _numeric_metadata(data: dict | None, keys: tuple[str, ...]) -> dict | None:
    if data is None:
        return None
    return {key: val for key in keys if type(val := data.get(key)) is int or (type(val) is float and math.isfinite(val))}


def _check_size(size: int, rel: str) -> None:
    if size > _MAX_BYTES:
        raise SnapshotError(f"体积超限：{_path_label(rel)}")


def _read_file(path: Path, rel: str) -> bytes:
    _check_path(rel)
    _check_size(path.stat().st_size, rel)
    with path.open("rb") as handle:
        data = handle.read(_MAX_BYTES + 1)
    _check_size(len(data), rel)
    return data


def _scan_text(data: bytes, rel: str) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SnapshotError(f"无法按 UTF-8 读取：{rel}", category="扩展名不允许") from None
    if _SECRET.search(text):
        raise SnapshotError(f"密钥扫描命中：{rel}")
    return text


def _file_digest(path: Path) -> tuple[int, str]:
    sha = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(128 * 1024), b""):
            size += len(chunk)
            sha.update(chunk)
    return size, sha.hexdigest()


def _verify_file(path: Path, rel: str, expected: tuple[int, str]) -> dict:
    if _file_digest(path) != expected:
        raise SnapshotError(f"快照生成失败：导出文件校验失败：{rel}", category="导出失败")
    return {"path": rel, "bytes": expected[0], "sha256": expected[1]}


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _write_json(path: Path, payload: object) -> bytes:
    data = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    _check_size(len(data), path.name)
    _atomic_write(path, data)
    return data


def _relative_path(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or PureWindowsPath(value).drive or ".." in path.parts or not path.parts:
        raise ValueError
    return path.as_posix()


def _regular(path: Path, rel: str) -> None:
    if _linked(path) or not path.is_file():
        raise SnapshotError(f"快照生成失败：不是普通文件：{_path_label(rel)}", category="导出失败")


def _tree_files(root: Path, rel: str) -> Iterator[Path]:
    if _linked(root) or not root.is_dir():
        raise SnapshotError(f"快照生成失败：不是普通目录：{_path_label(rel)}", category="导出失败")
    for item in sorted(root.iterdir()):
        child = f"{rel}/{item.name}"
        if _linked(item):
            raise SnapshotError(f"快照生成失败：不采集链接：{_path_label(child)}", category="导出失败")
        if item.is_dir():
            yield from _tree_files(item, child)
        else:
            _regular(item, child)
            yield item


def _raw_log_stats(data: bytes) -> tuple[dict, dict[str, list[dict]]]:
    lines = data.splitlines()
    refs: dict[str, list[dict]] = defaultdict(list)
    first = last = None
    try:
        for line in lines:
            record = json.loads(line)
            msg_id, ts = record["msg_id"], record["ts"]
            if type(msg_id) is not int or type(ts) is not int:
                raise ValueError
            if first is None:
                first = msg_id
            last = msg_id
            for ref in record.get("media_refs", []):
                value = ref.get("path") if isinstance(ref, dict) else ref
                try:
                    path = _relative_path(value)
                except ValueError:
                    continue
                if path.startswith("media/"):
                    path = "memory/" + path
                if path.startswith("memory/media/"):
                    backlink = {"msg_id": msg_id, "ts": ts}
                    if not refs[path] or refs[path][-1] != backlink:
                        refs[path].append(backlink)
    except (KeyError, TypeError, ValueError):
        raise SnapshotError("快照生成失败：logs/raw_logs.jsonl 格式无效", category="导出失败") from None
    return {
        "lines": len(lines), "first_msg_id": first, "last_msg_id": last,
        "sha256": hashlib.sha256(data).hexdigest(),
    }, refs


def _export_db(source: Path, destination: Path) -> tuple[dict, dict]:
    rel = "db/episodic.sqlite"
    _regular(source, "data/episodic.db")
    _check_size(source.stat().st_size, rel)
    # A read-only WAL connection may create missing sidecars in a writable
    # directory. The live Store holds them open; do not create them ourselves.
    with source.open("rb") as handle:
        wal_mode = handle.read(20)[18:20] == b"\x02\x02"
    if wal_mode and any(not Path(f"{source}{suffix}").is_file() for suffix in ("-wal", "-shm")):
        raise SnapshotError("快照生成失败：请在记忆数据库运行时导出 WAL 快照", category="导出失败")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".sqlite", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(temporary)) as dst:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
                if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise SnapshotError("快照生成失败：数据库完整性校验失败", category="导出失败")
                channels = dict(dst.execute("SELECT category, count(*) FROM memories GROUP BY category ORDER BY category"))
        _check_size(temporary.stat().st_size, rel)
        expected = _file_digest(temporary)
        os.replace(temporary, destination)
        return _verify_file(destination, rel, expected), {"count": sum(channels.values()), "channels": channels}
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{temporary}{suffix}").unlink(missing_ok=True)


def _git_failure(stderr: str, returncode: int) -> SnapshotError:
    text = stderr.lower()
    if re.search(r"authentication failed|\b40[13]\b|invalid credentials|could not read username|permission denied \(publickey\)", text):
        return SnapshotError("凭据被拒：请检查快照仓库凭据")
    if re.search(r"repository(?: '[^']*')? not found|does not appear to be a git repository|does not exist", text):
        return SnapshotError("仓库不存在：请检查快照仓库配置")
    if re.search(r"protected branch|rejected|gh006|pre-receive hook declined|non-fast-forward|fetch first", text):
        return SnapshotError("分支保护：快照仓库拒绝更新分支")
    if re.search(r"could not resolve|connection refused|connection timed out|failed to connect|network is unreachable|unable to access", text):
        return SnapshotError("网络不可达：无法连接快照仓库")
    return SnapshotError(f"快照推送失败（git 退出码 {returncode}）", category="推送失败")


def _warn_safe(message: str, exc: Exception) -> None:
    # Third-party exceptions may contain credentials in their text or causes.
    safe = exc if isinstance(exc, SnapshotError) else SnapshotError(message)
    safe = SnapshotError(str(safe))  # Discard the exception chain, not the traceback.
    logger.warning("snapshot: %s", safe, exc_info=(SnapshotError, safe, exc.__traceback__))


class SnapshotService:
    def __init__(
        self, repo_root: str | Path, *, config: SnapshotConfig | None,
        git_executable: str = "git", clock: Callable[[], datetime] | None = None,
        subprocess_runner: Callable | None = None, metadata: SnapshotMetadata | Callable[[], SnapshotMetadata] | None = None,
        config_error: SnapshotError | None = None,
    ) -> None:
        self._root = Path(repo_root).resolve()
        self._work = self._root / "data" / "snapshot-repo"
        self._config = config
        self._config_error = config_error
        self._metadata = metadata or SnapshotMetadata()
        self._git_executable = git_executable
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._runner = subprocess_runner if subprocess_runner is not None else subprocess.run
        self._running = threading.Lock()
        self._snapshot_running = False

    @property
    def is_configured(self) -> bool:
        return self._config is not None

    def run(self, dry: bool, on_done: Callable[[str], None] | None = None) -> str:
        if self._config is None:
            return str(self._config_error or _CONFIG_MISSING)
        with self._running:
            if self._snapshot_running:
                return _RUNNING
            self._snapshot_running = True

        def work() -> None:
            try:
                text = self.run_sync(dry)
            except Exception as exc:
                text = "快照生成失败，请查看日志"
                _warn_safe(text, exc)
            finally:
                with self._running:
                    self._snapshot_running = False
            if on_done is not None:
                try:
                    on_done(text)
                except Exception as exc:
                    _warn_safe("快照结果发送失败", exc)

        try:
            threading.Thread(target=work, name="snapshot", daemon=True).start()
        except Exception as exc:
            with self._running:
                self._snapshot_running = False
            _warn_safe("快照线程启动失败", exc)
            return "快照生成失败，请查看日志"
        return _ACK

    def run_sync(self, dry: bool) -> str:
        if self._config is None:
            return str(self._config_error or _CONFIG_MISSING)
        try:
            snapshot, summary = self._export()
            if dry:
                return f"dry-run 完成：{snapshot.name}（{summary}；未提交未推送）"
            sha = self._publish(snapshot)
            return f"已推送 {sha}（{summary}）"
        except SnapshotError as exc:
            _warn_safe("快照生成失败", exc)
            return str(exc)
        except Exception as exc:
            _warn_safe("快照生成失败，请查看日志", exc)
            return "快照生成失败，请查看日志"

    def _export(self) -> tuple[Path, str]:
        assert self._config is not None
        token_path = self._token_location(self._config)
        if token_path == self._root / "data" / "episodic.db" or any(
            token_path.is_relative_to(self._root / name) for name in ("memory", "config", "modsdata")
        ):
            # Validate the configured location lexically; dry runs never inspect
            # the token file even if it was placed in a collected directory.
            raise SnapshotError(_CONFIG_INVALID)
        meta = self._metadata() if callable(self._metadata) else self._metadata
        now = self._clock()
        if meta.timezone:
            zone = ZoneInfo(meta.timezone)
            now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
        elif now.tzinfo is None:
            now = now.astimezone()
        snapshot_id = now.strftime("%Y%m%d-%H%M%S")
        snapshots = self._work / "snapshots"
        for directory in (self._work.parent, self._work, snapshots, self._root / "memory"):
            if _linked(directory):
                raise SnapshotError("快照生成失败：快照或源目录是链接", category="导出失败")
        snapshot = snapshots / snapshot_id
        try:
            snapshot.mkdir(parents=True)
        except FileExistsError:
            raise SnapshotError("快照生成失败：该时间已有快照，请稍候重试", category="导出失败") from None
        files: list[dict] = []
        excluded: list[dict] = []
        scanned = 0

        def collect(source: Path, rel: str, *, mod: bool = False) -> bytes:
            nonlocal scanned
            _regular(source, rel)
            suffix = source.suffix.lower()
            if mod and suffix not in _ALLOWED_SUFFIXES:
                _check_size(source.stat().st_size, rel)
                raise SnapshotError(f"扩展名不允许：{rel}")
            data = _read_file(source, rel)
            if suffix in _TEXT_SUFFIXES:
                _scan_text(data, rel)
                scanned += 1
            path = snapshot / rel
            _atomic_write(path, data)
            files.append(_verify_file(path, rel, (len(data), hashlib.sha256(data).hexdigest())))
            return data

        memory = self._root / "memory"
        for profile in ("SOUL.md", "USER.md"):
            collect(memory / profile, f"persona/{profile}")
        raw, refs = _raw_log_stats(collect(memory / "raw_logs.jsonl", "logs/raw_logs.jsonl"))
        sessions = memory / "session_summaries.jsonl"
        if sessions.exists() or _linked(sessions):
            collect(sessions, "logs/session_summaries.jsonl")
        archive = memory / "archive"
        if archive.exists() or _linked(archive):
            if _linked(archive) or not archive.is_dir():
                raise SnapshotError("快照生成失败：archive 不是普通目录", category="导出失败")
            for path in sorted(archive.glob("*.json")):
                collect(path, f"archive/{path.name}")
        db, memories = _export_db(self._root / "data" / "episodic.db", snapshot / "db" / "episodic.sqlite")
        files.append(db)

        for name, prefixes in self._mod_prefixes().items():
            root = self._root / name
            if not root.exists() and not _linked(root):
                continue
            for path in _tree_files(root, name):
                relative = path.relative_to(root).as_posix()
                rel = f"{name}/{relative}"
                _check_path(rel)
                if any(relative == prefix or relative.startswith(prefix + "/") for prefix in prefixes):
                    excluded.append({"path": rel, "reason": "snapshot_exclude"})
                else:
                    collect(path, rel, mod=True)

        media_items = self._media_manifest(refs)
        media_path = snapshot / "media-manifest.json"
        media_data = _write_json(media_path, media_items)
        files.append(_verify_file(media_path, media_path.name, (len(media_data), hashlib.sha256(media_data).hexdigest())))
        model_names = ("main_chat", "fast_worker_a", "fast_worker_b", "embedding")
        models = {}
        for key in model_names:
            model = (meta.models or {}).get(key)
            if isinstance(model, str):
                if _SECRET.search(model) or "://" in model:
                    raise SnapshotError("密钥扫描命中：模型元数据无效")
                models[key] = model
        # Only explicit metadata keys may cross the boundary (never serialize Config).
        manifest = {
            "snapshot_id": snapshot_id, "created_at": now.isoformat(),
            "timezone": meta.timezone or str(now.tzinfo),
            "code_commit": self._code_commit(), "code_dirty": self._code_status(),
            "models": models,
            "window": _numeric_metadata(meta.window, ("hard_limit_tokens", "evict_target_tokens")),
            "purify_instruction_sha": meta.purify_instruction_sha,
            "active_cursor_id": meta.active_cursor_id,
            "retrieval": _numeric_metadata(meta.retrieval, (
                "sim_threshold", "top_k_recent", "top_k_far", "anchor_threshold",
                "recall_anchor_sim_threshold", "recall_anchor_top_k",
            )),
            "qq": {"enabled": meta.qq_enabled is True}, "raw_logs": raw, "memories": memories,
            "files": sorted(files, key=lambda item: item["path"]),
            "media": {"count": len(media_items), "includes_original": False, "refs": [item["path"] for item in media_items]},
            "excluded": excluded, "secrets_scan": {"clean": True, "patterns": scanned},
        }
        manifest_data = _write_json(snapshot / "manifest.json", manifest)
        total = (sum(item["bytes"] for item in files) + len(manifest_data)) / 1024
        sha = hashlib.sha256(manifest_data).hexdigest()[:8]
        return snapshot, f"{len(files) + 1} 个文件，{total:.1f} KB，sha256 前 8 位 {sha}，密钥扫描 clean"

    def _mod_prefixes(self) -> dict[str, set[str]]:
        prefixes: dict[str, set[str]] = {"config": set(), "modsdata": set()}
        config = self._root / "config"
        declarations = config / "mods"
        if _linked(config) or _linked(declarations):
            raise SnapshotError("快照生成失败：mod 配置目录是链接", category="导出失败")
        for path in sorted(declarations.glob("*.yaml")):
            rel = path.relative_to(self._root).as_posix()
            _regular(path, rel)
            try:
                # These files are also collected and scanned as normal below.
                parsed = yaml.safe_load(_scan_text(_read_file(path, rel), rel))
                items = parsed.get("snapshot_exclude", []) if isinstance(parsed, dict) else []
                if not isinstance(items, list):
                    raise ValueError
                for item in items:
                    prefix = _relative_path(item)
                    root, _, child = prefix.partition("/")
                    if root in prefixes and child:
                        prefixes[root].add(child)
                    else:
                        for values in prefixes.values():
                            values.add(prefix)
            except (yaml.YAMLError, ValueError):
                raise SnapshotError(f"快照生成失败：mod 配置格式无效：{rel}", category="导出失败") from None
        return prefixes

    def _media_manifest(self, refs: dict[str, list[dict]]) -> list[dict]:
        root = self._root / "memory" / "media"
        items = []
        if root.exists() or _linked(root):
            for path in _tree_files(root, "memory/media"):
                rel = path.relative_to(self._root).as_posix()
                _check_path(rel)
                size, sha = _file_digest(path)
                backlinks = refs.get(rel, [])
                first = backlinks[0] if backlinks else {"msg_id": None, "ts": None}
                items.append({"path": rel, "bytes": size, "sha256": sha, **first, "references": backlinks})
        return items

    @staticmethod
    def _git_env() -> dict[str, str]:
        # The snapshot checkout must not inherit an index or worktree override.
        return {
            **{k: v for k, v in os.environ.items() if not k.startswith(("GIT_TRACE", "GIT_CONFIG_")) and k not in {
                "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_ASKPASS", "GIT_CONFIG",
                "SSH_ASKPASS", "SNAPSHOT_TOKEN", "GIT_CURL_VERBOSE",
            }},
            "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
        }

    def _git(self, *args: str, cwd: Path, env: dict | None = None, optional: bool = False) -> str | None:
        environment = self._git_env() if env is None else env
        if cwd == self._work and args[0] != "clone":
            # Never let a missing or damaged snapshot .git fall back to the
            # enclosing application's Git repository.
            environment = {**environment, "GIT_DIR": str(self._work / ".git"), "GIT_WORK_TREE": str(self._work),
                           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.autocrlf", "GIT_CONFIG_VALUE_0": "false"}
        argv = [self._git_executable, "-c", "credential.helper=", *args]
        try:
            result = self._runner(argv, cwd=cwd, env=environment, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=120)
        except (OSError, subprocess.SubprocessError):
            if optional:
                return None
            raise SnapshotError("网络不可达：Git 无法执行或超时") from None
        if result.returncode == 0:
            return result.stdout or ""
        if optional:
            return None
        failure = _git_failure(result.stderr or "", result.returncode)
        if failure.category == "推送失败":
            # Never attach raw stderr to a user-facing error or traceback.
            stderr = result.stderr or ""
            token = environment.get("SNAPSHOT_TOKEN")
            if token:
                stderr = stderr.replace(token, "***")
            stderr = "\n".join("***" if _SECRET.search(line) else line for line in stderr.splitlines())
            logger.warning("snapshot: git %s failed (%s): %s", args[0], result.returncode, stderr[:1000])
        raise failure

    def _code_commit(self) -> str | None:
        sha = (self._git("rev-parse", "HEAD", cwd=self._root, optional=True) or "").strip()
        return sha if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) else None

    def _code_status(self) -> bool | None:
        status = self._git("status", "--porcelain", cwd=self._root, optional=True)
        return bool(status.strip()) if status is not None else None

    def _token_location(self, config: SnapshotConfig) -> Path:
        return Path(os.path.abspath(self._root / "data" / config.token_path))

    @contextmanager
    def _askpass(self, config: SnapshotConfig) -> Iterator[dict[str, str]]:
        try:
            token = self._token_location(config).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise SnapshotError(_TOKEN_MISSING) from None
        if not token or any(char.isspace() or ord(char) < 32 for char in token):
            raise SnapshotError("未配置：data/snapshot_token.txt 格式无效")
        with tempfile.TemporaryDirectory(prefix=".snapshot-auth-", dir=self._work) as directory:
            script = Path(directory) / ".askpass.sh"
            script.write_text(_ASKPASS, encoding="utf-8", newline="\n")
            script.chmod(0o700)
            yield {**self._git_env(), "GIT_ASKPASS": str(script), "SNAPSHOT_TOKEN": token}

    def _publish(self, snapshot: Path) -> str:
        config = self._config
        assert config is not None
        _validate_destination(config.repo, config.branch)
        if any(type(value) is not int or value < 1 for value in (config.keep_text, config.keep_db)):
            raise SnapshotError(_CONFIG_INVALID)
        git_dir = self._work / ".git"
        ref = f"refs/remotes/origin/{config.branch}"
        branch = f"refs/heads/{config.branch}"
        rel = snapshot.relative_to(self._work).as_posix()
        with self._askpass(config) as env:
            def git(*args: str, remote: bool = False) -> str:
                return self._git(*args, cwd=self._work, env=env if remote else None) or ""

            if _linked(git_dir) or (git_dir.exists() and not git_dir.is_dir()):
                raise SnapshotError("仓库不存在：快照工作副本的 .git 无效")
            if not git_dir.exists():
                # Clone without a checkout: dry runs and failed exports can already
                # occupy the worktree, and must neither be deleted nor published.
                with tempfile.TemporaryDirectory(prefix=".snapshot-clone-", dir=self._work) as directory:
                    clone = Path(directory) / "checkout"
                    git("clone", "--no-checkout", "--no-tags", "-b", config.branch, "--", config.repo, str(clone), remote=True)
                    os.replace(clone / ".git", git_dir)
            else:
                git("fetch", "--no-tags", "--", config.repo, f"+{branch}:{ref}", remote=True)
            if git("ls-tree", "-r", ref, "--", rel):
                raise SnapshotError("分支保护：远端已存在同名快照")
            tree = git("ls-tree", ref, "--", "snapshots")
            if tree and not tree.startswith("040000 tree "):
                raise SnapshotError("分支保护：远端 snapshots 不是目录")
            git("reset", "--hard", ref)
            try:
                # Scope add -A to exactly this scanned export; never stage an old
                # dry run, failed export, or askpass script sitting in the worktree.
                git("add", "-A", "--force", "--", rel)
                self._commit(f"snapshot: {snapshot.name}")
                sha = git("rev-parse", "--short", "HEAD").strip()
                if not re.fullmatch(r"[0-9a-f]{4,64}", sha):
                    raise SnapshotError("快照推送失败：无法确认本地提交", category="推送失败")
                git("push", "--no-follow-tags", "--", config.repo, f"HEAD:{branch}", remote=True)
            except Exception:
                self._git("reset", "--mixed", ref, cwd=self._work, optional=True)
                raise
            try:
                tracked = git("ls-tree", "-z", "--name-only", "HEAD:snapshots")
                if self._prune(tracked, config):
                    self._commit("chore: prune old snapshots")
                    git("push", "--no-follow-tags", "--", config.repo, f"HEAD:{branch}", remote=True)
            except Exception as exc:
                self._git("reset", "--hard", sha, cwd=self._work, optional=True)
                detail = str(exc) if isinstance(exc, SnapshotError) else "请查看日志"
                raise SnapshotError(f"已推送 {sha}；滚动保留失败：{detail}", category="推送失败") from None
        return sha

    def _commit(self, message: str) -> None:
        self._git("commit", "--no-gpg-sign", "--author=Companion Snapshot <snapshot@localhost>",
                  "-m", message, cwd=self._work,
                  env={**self._git_env(), "GIT_COMMITTER_NAME": "Companion Snapshot", "GIT_COMMITTER_EMAIL": "snapshot@localhost"})

    def _prune(self, tracked: str, config: SnapshotConfig) -> bool:
        snapshots = self._work / "snapshots"
        names = sorted(name for name in tracked.split("\0") if _SNAPSHOT_ID.fullmatch(name) and (snapshots / name).is_dir())
        outdated = names[:-config.keep_text]
        dbs = [name for name in names if (snapshots / name / "db" / "episodic.sqlite").is_file()]
        removals = [f"snapshots/{name}" for name in outdated]
        removals += [f"snapshots/{name}/db" for name in dbs[:-config.keep_db] if name not in outdated]
        if not removals:
            return False
        self._git("rm", "-r", "--", *removals, cwd=self._work)
        return True
