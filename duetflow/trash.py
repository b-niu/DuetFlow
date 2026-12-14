"""隔离区管理：本地隔离、熔断检查、过期清理。"""

import os
import shutil
from tempfile import mkdtemp
from datetime import datetime, timedelta
from pathlib import Path


def quarantine_local(file_path, win_root, quarantine_days=30):
    """将 Windows 端文件移入本地隔离区 .sync_trash/<YYYYMMDD>/"""
    root = Path(win_root)
    trash_root = root.parent / ".sync_trash"
    date_dir = trash_root / datetime.now().strftime("%Y%m%d")
    date_dir.mkdir(parents=True, exist_ok=True)
    src = root / file_path
    dest = date_dir / Path(file_path).name
    if not src.is_file() or src.is_symlink():
        raise OSError(f"隔离源已变化或不是普通文件: {src}")
    # 保留第一个原名，碰撞时使用独立目录，避免长文件名超限。
    if dest.exists() or dest.is_symlink():
        dest = Path(mkdtemp(dir=date_dir)) / src.name
    shutil.move(str(src), str(dest))


def circuit_breaker_check(action_plan, total_files, max_ratio=0.20, max_count=None):
    """返回是否中止、总隔离数、最高单端隔离比例。兼容旧调用的总数和 max_count 参数。"""
    counts = {"QUARANTINE_WIN": 0, "QUARANTINE_MAC": 0}
    for item in action_plan:
        action = item["action"]
        if action in counts:
            counts[action] += 1
    total = sum(counts.values())
    if isinstance(total_files, int):
        sides = [(total, total_files)]
    else:
        sides = zip(counts.values(), total_files, strict=True)
    peak = 0.0
    triggered = False
    for count, size in sides:
        if not count:
            continue
        ratio = count / size if size else 1.0
        peak = max(peak, ratio)
        if count >= size or (count > 5 and ratio > max_ratio):
            triggered = True
    return triggered, total, peak


def purge_expired(win_root, quarantine_days=30):
    """清理隔离区中超过 quarantine_days 天的文件（物理删除）"""
    trash_root = Path(win_root).parent / ".sync_trash"
    if not trash_root.exists():
        return
    cutoff = datetime.now() - timedelta(days=quarantine_days)
    for date_dir in trash_root.iterdir():
        if not date_dir.is_dir():
            continue
        try:
            dir_date = datetime.strptime(date_dir.name, "%Y%m%d")
        except ValueError:
            continue
        if dir_date < cutoff:
            shutil.rmtree(str(date_dir), ignore_errors=True)
