"""Embedding compatibility checks and offline rebuild: python -m app.reembed --config config.yaml."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config, ConfigError
from app.core import CoreError
from app.embedder import Embedder
from app.store import Store, StoreError

Progress = Callable[[int, int], None]


def embedding_model(cfg: Config, embedder: Embedder | None = None) -> str:
    """Use the selected model, falling back to configuration for embed-only implementations."""
    model = getattr(embedder, "model", None)
    if model:
        return model
    backend = cfg.embedding_backend
    return backend.model.strip() if backend.kind == "openai_api" else cfg.models.embedding


def _save_lock(store: Store, model: str, dim: int) -> None:
    store.set_state("embedding_model", model)
    store.set_state("embedding_dim", str(dim))


def ensure_embedding_lock(
    store: Store, model: str, dim: int, *, config_path: str | Path | None = None,
) -> None:
    """Adopt a legacy database only if *all* vectors, including archived ones, fit."""
    old_model = store.get_state("embedding_model")
    old_dim = store.get_state("embedding_dim")
    if dim <= 0:
        raise CoreError("Embedding 返回的向量维度必须为正数")
    if store.get_state("embedding_rebuilding") == "1":
        reason = "上次向量重建未完成"
    elif old_model is None and old_dim is None:
        dimensions = {memory.embedding.size for memory in store.all_memories()}
        if not dimensions or dimensions == {dim}:
            _save_lock(store, model, dim)
            return
        reason = f"旧库向量维度为 {sorted(dimensions)}"
    elif (old_model, old_dim) == (model, str(dim)):
        return
    elif store.count() == 0:
        _save_lock(store, model, dim)
        return
    else:
        reason = f"库内模型为 {old_model}，维度为 {old_dim}"

    command = "python -m app.reembed"
    if config_path is not None:
        command += f' --config "{config_path}"'
    raise CoreError(
        f"Embedding 模型或维度不匹配：{reason}；当前模型为 {model}，维度为 {dim}。"
        f"请停止使用该库的进程后执行 Re-embed：{command}"
    )


def reembed(
    store: Store, embedder: Embedder, model: str, *, dry_run: bool = False,
    progress: Progress | None = None,
) -> int:
    """Rebuild all memories offline. Return the number of rows planned or rewritten."""
    if dry_run:
        return store.count()

    memories = store.all_memories()
    total = len(memories)
    # Each backend handles its own batching. Finish inference before changing any row.
    # An empty database still needs an actual output dimension for its new lock.
    texts = [memory.fact_text for memory in memories] or ["embedding dimension"]
    rows = embedder.embed(texts)
    if rows.ndim != 2 or rows.shape[0] != len(texts) or rows.shape[1] <= 0:
        raise CoreError(f"Re-embed 返回的向量矩阵形状异常：{rows.shape}")

    # Store.update_fact commits each row. Until both lock values are saved, a failed
    # or interrupted rebuild must prevent startup even with the previous model.
    store.set_state("embedding_rebuilding", "1")
    for done, memory in enumerate(memories, start=1):
        store.update_fact(memory.id, memory.fact_text, rows[done - 1])
        if progress is not None:
            progress(done, total)
    _save_lock(store, model, rows.shape[1])
    store.set_state("embedding_rebuilding", "0")
    return total


def reembed_from_config(
    config_path: str | Path | None = None, *, embedder: Embedder | None = None,
    dry_run: bool = False, progress: Progress | None = None,
) -> int:
    """Use the production embedding factory without assembling a locked core."""
    from app.cli_chat import build_embedder, load_config

    cfg = load_config(config_path)
    if dry_run and not Path(cfg.paths.db_path).exists():
        return 0
    if embedder is None:
        embedder = build_embedder(cfg)
    with Store(cfg.paths.db_path, categories=cfg.pager.categories) as store:
        return reembed(store, embedder, embedding_model(cfg, embedder), dry_run=dry_run, progress=progress)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线重建全部记忆向量（含归档），请先停止使用该库的进程。")
    parser.add_argument("--config", type=Path, help="配置文件路径（默认使用项目 config.yaml）")
    parser.add_argument("--dry-run", action="store_true", help="仅统计记忆数，不调用模型或更新向量和锁")
    args = parser.parse_args(argv)

    def report(done: int, total: int) -> None:
        if done % 100 == 0 or done == total:
            sys.stdout.write(f"Re-embed：{done}/{total}\n")
            sys.stdout.flush()

    try:
        count = reembed_from_config(args.config, dry_run=args.dry_run, progress=report)
    except (ConfigError, CoreError, StoreError, OSError, RuntimeError, ValueError) as exc:
        sys.stderr.write(f"Re-embed 失败：{exc}\n")
        return 1
    sys.stdout.write(f"Re-embed {'预览（dry-run）' if args.dry_run else '完成'}：{count} 条记忆\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
