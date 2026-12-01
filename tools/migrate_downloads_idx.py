"""一次性迁移：按新版 canonical() 补齐 runs/_downloads.json 缓存键，并清理 B 站 _cache/ 中转旧条目。

行为说明：
1. 先筛出「键含 bilibili.com 且文件路径在 _cache/ 下」的历史中转缓存条目并删除（避免旧版丢失 ?p= 造成的跨分集串播）；
   runs/<run_id>/videos/ 下的正常检索下载记录完全保留。
2. 对剩余每条 `old_url|height -> rel_path`，按新版 canonical(old_url) 计算新键；
   若新键与旧键不同且尚不存在，则追加新键（不覆盖已有新键，并保留旧键以便回滚）。
3. 正式写入前自动备份 `_downloads.json` 为 `_downloads.json.bak.<时间戳>`；支持 `--dry-run` 预览。
4. 注意：脚本与运行中的服务不共享进程内锁，请在**服务停止时**执行（`./stop.sh` 或 `docker compose stop`），
   避免迁移期间丢失服务新写入的缓存条目；若部署机启用 `VIDEO_STORAGE=edge`，`_cache/` 在内存盘且不进本索引，
   清理条数为 0 属正常现象。

运行方式：
  python tools/migrate_downloads_idx.py --dry-run
  python tools/migrate_downloads_idx.py [--runs-dir /path/to/runs]
"""
import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from refsearch import config  # noqa: E402
from refsearch.searchers import canonical  # noqa: E402


def _is_bili_relay(key: str, rel_path: str) -> bool:
    """判断是否为 B 站在 _cache/ 下的服务器中转缓存条目。"""
    url_part = key.rsplit("|", 1)[0].lower()
    norm_path = str(rel_path or "").replace("\\", "/").lstrip("/")
    return "bilibili.com" in url_part and norm_path.startswith("_cache/")


def _backup_path(idx_path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for i in range(100):
        suffix = stamp if i == 0 else f"{stamp}-{i}"
        cand = idx_path.with_name(f"{idx_path.name}.bak.{suffix}")
        if not cand.exists():
            return cand
    raise RuntimeError("无法生成备份文件名")


def migrate(idx_path: Path, dry_run: bool = False) -> dict:
    """迁移指定 _downloads.json 文件并返回汇总统计。"""
    if not idx_path.is_file():
        return {"exists": False, "pruned": [], "added": [], "skipped_existing": [], "kept": 0, "backup": None}

    old_idx: dict[str, str] = json.loads(idx_path.read_text(encoding="utf-8"))
    new_idx: dict[str, str] = {}
    pruned: list[tuple[str, str]] = []

    # 1. 精准清理 B 站在 _cache/ 下的历史中转缓存条目
    for k, rel in old_idx.items():
        if _is_bili_relay(k, rel):
            pruned.append((k, rel))
        else:
            new_idx[k] = rel

    # 2. 按新版 canonical() 为旧键补齐新键（不覆盖已有新键，保留旧键以便回滚）
    added: list[tuple[str, str, str]] = []
    skipped_existing: list[tuple[str, str]] = []
    for k, rel in list(new_idx.items()):
        if "|" not in k:
            continue
        raw_url, height = k.rsplit("|", 1)
        nk = f"{canonical(raw_url)}|{height}"
        if nk == k:
            continue
        if nk in new_idx:
            skipped_existing.append((k, nk))
        else:
            new_idx[nk] = rel
            added.append((k, nk, rel))

    backup: Path | None = None
    if not dry_run and (pruned or added):
        backup = _backup_path(idx_path)
        shutil.copy2(idx_path, backup)
        # 使用独立临时文件名，避免与 downloader._remember() 的 _downloads.tmp 冲突
        tmp = idx_path.with_name(f"{idx_path.name}.migrate.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(new_idx, ensure_ascii=False), encoding="utf-8")
        tmp.replace(idx_path)

    return {
        "exists": True,
        "pruned": pruned,
        "added": added,
        "skipped_existing": skipped_existing,
        "kept": len(new_idx),
        "backup": str(backup) if backup else None,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="迁移 runs/_downloads.json 缓存键并清理 B 站 _cache/ 旧中转条目")
    ap.add_argument("--runs-dir", type=Path, default=None, help="结果目录（默认读取 RUNS_DIR）")
    ap.add_argument("--dry-run", action="store_true", help="仅预览变更，不写文件也不生成备份")
    a = ap.parse_args(argv)

    runs_dir = a.runs_dir or config.RUNS_DIR
    idx_path = runs_dir / "_downloads.json"
    res = migrate(idx_path, dry_run=a.dry_run)
    if not res["exists"]:
        print(f"未找到缓存索引：{idx_path}（无需迁移）")
        return 0

    mode = "[DRY-RUN] " if a.dry_run else ""
    print(f"{mode}文件：{idx_path}")
    print(f"{mode}清理 B 站 _cache/ 条目：{len(res['pruned'])} 条")
    print(f"{mode}新增规范化新键：{len(res['added'])} 条（旧键保留；跳过已存在新键 {len(res['skipped_existing'])} 条）")
    print(f"{mode}迁移后总键数：{res['kept']} 条")
    if res["backup"]:
        print(f"已备份原索引到：{res['backup']}")
    for old_k, new_k, _ in res["added"][:10]:
        print(f"  + {old_k}\n    -> {new_k}")
    for k, rel in res["pruned"][:10]:
        print(f"  - {k} ({rel})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
