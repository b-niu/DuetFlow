"""DuetFlow 主控 CLI 入口。在 Windows 端运行，统揽三路合并与 SFTP 传输。

用法:
    uv run python -m duetflow.cli          # 正常同步（需已有 baseline）
    uv run python -m duetflow.cli --init   # 首次冷启动初始化
"""

import gzip
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path, PurePosixPath

from rich import print as rprint
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from duetflow import config, merge, scanner, sftp, trash

console = Console()

ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = ROOT / "baseline.json.gz"


# ─── Baseline 读写 ──────────────────────────────────────────────────────────


def load_baseline():
    if not BASELINE_PATH.exists():
        return {}
    with gzip.open(BASELINE_PATH, "rt", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("files", {})


def project_for_side(baseline, side):
    """把基线投影成「单一端侧」的 prev_manifest，供该侧扫描复用 hash 缓存。

    side 取 "win" / "mac"。只有基线里确实记录了该侧的 size/mtime 时才产出条目：
    缺记录一律不给缓存（宁可重算），否则会拿对端的 mtime 去比对，
    把对端的 hash 错记成这一侧的内容 —— 那是静默漏同步，比慢严重得多。
    """
    proj = {}
    for path, entry in (baseline or {}).items():
        if not entry or entry.get("status") or "hash" not in entry:
            continue
        mtime = entry.get(f"{side}_mtime")
        size = entry.get(f"{side}_size")
        if mtime is None or size is None:
            continue
        proj[path] = {
            "size": size,
            "mtime": mtime,
            "hash": entry["hash"],
            **({"is_text": entry["is_text"]} if "is_text" in entry else {}),
        }
    return proj


def format_ts(mtime):
    """把 mtime 格式化成便于人工比对的两端时间（本地时区）。"""
    if not mtime:
        return "-"
    try:
        return datetime.fromtimestamp(float(mtime)).strftime("%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return "-"


def _side_flags(win_manifest, mac_manifest, executed_plan=None):
    """计算每条路径在同步完成后的「端侧存在情况」：{"w","m","wm"}。

    sides 是后续判断「删除是否可信」的唯一依据：
    只有当基线证明文件曾在两端同时存在，一端消失才能解释为真正的删除。
    单向传输类动作执行后文件必然两端都有，按 wm 记账。
    """
    present = {}
    for path, entry in (win_manifest or {}).items():
        if entry and not entry.get("status"):
            present[path] = "w"
    for path, entry in (mac_manifest or {}).items():
        if entry and not entry.get("status"):
            present[path] = "wm" if path in present else "m"

    both_after = ("WIN_TO_MAC", "MAC_TO_WIN")
    for item in executed_plan or []:
        path = item.get("path")
        action = item.get("action")
        if not path:
            continue
        if action in both_after:
            present[path] = "wm"
        elif action == "CONFLICT" and item.get("reason") != "modified_vs_deleted":
            # 双端都保留（改名+拉取），两端确实都有
            present[path] = "wm"
        # 注意：modified_vs_deleted 冲突只能保留实际存在的那一侧，
        # 若误记成 wm，下次运行会把唯一存活的副本判成「对端已删除」而隔离掉。
    return present


def save_baseline(win_manifest, mac_manifest, executed_plan=None):
    """合并双端清单为新基线（以同步成功后的状态为准）"""
    win_manifest = win_manifest or {}
    mac_manifest = mac_manifest or {}
    merged = {}

    for path, entry in win_manifest.items():
        if not entry.get("status"):
            merged[path] = entry
    for path, entry in mac_manifest.items():
        if not entry.get("status") and path not in merged:
            merged[path] = entry

    sides = _side_flags(win_manifest, mac_manifest, executed_plan)

    if executed_plan:
        for item in executed_plan:
            action = item.get("action")
            path = item.get("path")
            if not path:
                continue

            if action in ("QUARANTINE_WIN", "QUARANTINE_MAC"):
                # 已移入隔离区，基线中彻底剔除
                merged.pop(path, None)
                sides.pop(path, None)
            elif action == "WIN_TO_MAC":
                if path in win_manifest and not win_manifest[path].get("status"):
                    merged[path] = win_manifest[path]
            elif action == "MAC_TO_WIN":
                if path in mac_manifest and not mac_manifest[path].get("status"):
                    merged[path] = mac_manifest[path]
            elif action == "SKIP":
                reason = item.get("reason", "")
                if reason in ("both_deleted", "user_skipped_quarantine"):
                    # 已双端删除或用户主动跳过隔离，从基线中剔除
                    merged.pop(path, None)
                    sides.pop(path, None)
                elif reason == "both_same_content":
                    # 两端已一致：以 Win 端记录为准刷新基线 hash
                    if path in win_manifest and not win_manifest[path].get("status"):
                        merged[path] = win_manifest[path]
                    elif path in mac_manifest and not mac_manifest[path].get("status"):
                        merged[path] = mac_manifest[path]
                    sides[path] = "wm"

    for path, entry in merged.items():
        entry = dict(entry)  # 不就地污染调用方的 manifest
        entry["sides"] = sides.get(path, "w")
        w = win_manifest.get(path)
        m = mac_manifest.get(path)
        base_hash = entry.get("hash")
        # 只有该侧内容与基线 hash 一致时，该侧的 size/mtime 才可作为下次扫描的
        # hash 缓存凭据（见 project_for_side）；否则宁可不记，让它下次重算。
        if w and not w.get("status") and w.get("hash") == base_hash:
            entry["win_mtime"] = w.get("mtime")
            entry["win_size"] = w.get("size")
        if m and not m.get("status") and m.get("hash") == base_hash:
            entry["mac_mtime"] = m.get("mtime")
            entry["mac_size"] = m.get("size")
        merged[path] = entry

    data = {
        "version": "2.0",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "files": merged,
    }
    tmp = BASELINE_PATH.with_suffix(".json.gz.tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    tmp.replace(BASELINE_PATH)


def reset_baseline_with_local(local_manifest):
    """在救援模式下，备份原 baseline 并以当前 Windows 本地清单为准全新重建 baseline。

    返回备份文件路径（若原 baseline 存在）或 None。
    """
    backup_path = None
    if BASELINE_PATH.exists():
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = BASELINE_PATH.with_name(f"baseline.rescue_backup_{ts}.json.gz")
        shutil.copy2(str(BASELINE_PATH), str(backup_path))

    merged = {}
    for path, entry in (local_manifest or {}).items():
        if not entry.get("status"):
            entry["sides"] = "w"  # 单端重建：无法证明曾在 Mac 存在，禁止据此传播删除
            merged[path] = entry

    data = {
        "version": "2.0",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "files": merged,
    }
    tmp = BASELINE_PATH.with_suffix(".json.gz.tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    tmp.replace(BASELINE_PATH)
    return backup_path



# ─── Rich 打印工具 ──────────────────────────────────────────────────────────

ACTION_STYLE = {
    "WIN_TO_MAC": ("[bold cyan]▲ WIN→MAC[/]", "cyan"),
    "MAC_TO_WIN": ("[bold green]▼ MAC→WIN[/]", "green"),
    "QUARANTINE_WIN": ("[bold yellow]🗑 隔离(Win)[/]", "yellow"),
    "QUARANTINE_MAC": ("[bold yellow]🗑 隔离(Mac)[/]", "yellow"),
    "CONFLICT": ("[bold red]⚡ 冲突[/]", "red"),
    "SKIP": ("[dim]— 跳过[/]", "dim"),
}


def describe_remark(item):
    """为动作生成一句人类可读的备注（冲突优先展示两端改动时间，便于取舍）。"""
    action = item.get("action")
    if action == "CONFLICT":
        if item.get("reason") == "modified_vs_deleted":
            if item.get("win_mtime"):
                return "改/删冲突（Win 已改、Mac 已删）→ 需手动确认"
            return "改/删冲突（Mac 已改、Win 已删）→ 需手动确认"
        return (
            f"Win {format_ts(item.get('win_mtime'))}  /  "
            f"Mac {format_ts(item.get('mac_mtime'))}"
        )
    if item.get("reason") == "delete_unverified":
        return "基线无法证明曾双端存在，未传播删除"
    return item.get("reason", "") or item.get("conflict_name", "")


def print_dry_run(plan, win_manifest, mac_manifest):
    counts = {}
    for item in plan:
        counts[item["action"]] = counts.get(item["action"], 0) + 1

    table = Table(title="[bold]DuetFlow · Dry-Run 预检报告[/]", border_style="blue", show_lines=False)
    table.add_column("动作", style="bold", min_width=14)
    table.add_column("文件路径", overflow="fold")
    table.add_column("备注", style="dim")

    for item in plan:
        if item["action"] == "SKIP":
            continue
        label, _ = ACTION_STYLE.get(item["action"], (item["action"], "white"))
        remark = describe_remark(item)
        table.add_row(label, item["path"], remark)

    console.print()
    console.print(table)

    summary_parts = []
    for action, label_color in [
        ("WIN_TO_MAC", "[cyan]▲ Win→Mac[/]"),
        ("MAC_TO_WIN", "[green]▼ Mac→Win[/]"),
        ("QUARANTINE_WIN", "[yellow]🗑 隔离Win[/]"),
        ("QUARANTINE_MAC", "[yellow]🗑 隔离Mac[/]"),
        ("CONFLICT", "[red]⚡ 冲突[/]"),
        ("SKIP", "[dim]— 跳过[/]"),
    ]:
        n = counts.get(action, 0)
        if n:
            summary_parts.append(f"{label_color} {n} 个")

    console.print(Panel(
        "  ".join(summary_parts) or "无变动",
        title="[bold blue]同步摘要[/]",
        border_style="blue",
    ))


# ─── 执行阶段 ───────────────────────────────────────────────────────────────


def execute(plan, cfg, ssh, sftp_client, win_root, mac_root):
    quarantine_days = cfg.get("safety", {}).get("quarantine_days", 30)

    for item in trash.transfers_first(plan):
        action = item["action"]
        path = item["path"]
        local_full = Path(win_root) / path
        remote_full = str(PurePosixPath(mac_root) / path)

        if action == "WIN_TO_MAC":
            console.print(f"  [cyan]▲[/] {path}")
            sftp.upload(sftp_client, local_full, remote_full)

        elif action == "MAC_TO_WIN":
            console.print(f"  [green]▼[/] {path}")
            sftp.download(sftp_client, remote_full, local_full)

        elif action == "QUARANTINE_WIN":
            console.print(f"  [yellow]🗑 Win[/] {path}")
            trash.quarantine_local(path, win_root, quarantine_days)

        elif action == "QUARANTINE_MAC":
            console.print(f"  [yellow]🗑 Mac[/] {path}")
            mac_trash = str(PurePosixPath(mac_root).parent / ".sync_trash")
            sftp.remote_quarantine(ssh, remote_full, mac_trash)

        elif action == "CONFLICT":
            reason = item.get("reason", "")
            if reason == "modified_vs_deleted":
                # 修改 vs 删除：两端文件已经一端不存在，只报告不动
                console.print(f"  [red]⚡[/] 冲突(改/删) {path} — 跳过，请手动处理")
            else:
                # 双端均修改：Win 改名追加 _conflict_ts，Mac 端也做同样命名
                conflict_name = item["conflict_name"]
                local_conflict = local_full.parent / Path(conflict_name).name
                remote_conflict = str(PurePosixPath(remote_full).parent / Path(conflict_name).name)
                console.print(f"  [red]⚡[/] 冲突 {path} → 双端保留 {conflict_name}")
                # Win 端重命名
                if local_full.exists():
                    shutil.copy2(str(local_full), str(local_conflict))
                # 将 Mac 端冲突版本拉到 Win 端
                sftp.download(sftp_client, remote_full, local_conflict.parent / f"_mac_{Path(conflict_name).name}")

        # SKIP: do nothing


# ─── 主流程 ─────────────────────────────────────────────────────────────────


def main():
    init_mode = "--init" in sys.argv

    console.print(Panel(
        "[bold]🎶 DuetFlow[/]  双端文件同步引擎\n[dim]Windows (主控) ↔ macOS (从节点)[/]",
        border_style="blue",
        padding=(0, 2),
    ))

    cfg = config.load()
    resolved = cfg["_resolved"]

    # ── 注入 SSH 连接信息（config.load 只产出路径/IP，连接参数存在 connections.json）
    connections, last_idx = config.load_connections()
    if not connections:
        console.print(Panel(
            "[red]未找到任何连接记录，请先在 GUI 中配置并保存连接，或手动编辑 connections.json。[/]",
            border_style="red",
        ))
        sys.exit(1)
    conn = connections[last_idx] if last_idx < len(connections) else connections[0]
    # 密钥为空时自动探测
    key_path = conn.get("key_path", "")
    if not key_path:
        from pathlib import Path as _Path
        for _name in ("id_rsa", "id_ed25519", "id_ecdsa"):
            _p = _Path.home() / ".ssh" / _name
            if _p.exists():
                key_path = str(_p)
                break
    resolved.update({
        "host": conn.get("host", ""),
        "port": conn.get("port", 22),
        "user": conn.get("user", ""),
        "key_path": key_path,
    })

    win_root = cfg["sync_paths"]["windows_root"]
    mac_root = cfg["sync_paths"]["mac_root"]
    exclude = cfg.get("exclude", [])
    text_ext = cfg.get("text_extensions", [])
    safety = cfg.get("safety", {})
    cb = safety.get("circuit_breaker", {})
    cb_ratio = cb.get("max_ratio", 0.20)

    # 1. 提前加载 baseline —— 用作 mtime/size 缓存，避免重复 hash 计算
    baseline_for_cache = load_baseline()  # {path: {size,mtime,hash,...}}

    # 2. 扫描本地（分侧投影：只用本侧记录过的 mtime 才做缓存凭据）
    console.print("\n[bold blue]● 扫描本地文件...[/]")
    win_manifest = scanner.scan(
        win_root, exclude, text_ext,
        prev_manifest=project_for_side(baseline_for_cache, "win"),
    )
    console.print(f"  Win 端: {len(win_manifest)} 个文件")

    # 2. 连接 Mac 并扫描远端
    console.print(f"\n[bold blue]● 连接 {resolved['host']}...[/]")
    try:
        ssh, sftp_client = sftp.connect(resolved)
    except Exception as e:
        console.print(f"[red]连接失败: {e}[/]")
        sys.exit(1)
    console.print("  连接成功")

    console.print("\n[bold blue]● 扫描 Mac 端文件...[/]")
    mac_app_dir = resolved.get("mac_app_dir", "/Users/bing/MyGithub/DuetFlow")
    mac_manifest = sftp.remote_scan(
        ssh, mac_root, exclude, text_ext,
        prev_manifest=project_for_side(baseline_for_cache, "mac"),
        mac_app_dir=mac_app_dir,
    )
    console.print(f"  Mac 端: {len(mac_manifest)} 个文件")

    # 3. 加载 baseline（用于三路合并；已在步骤 1 提前加载过，直接复用）
    baseline = baseline_for_cache
    if not baseline and not init_mode:
        console.print(Panel(
            "[yellow]未找到 baseline.json.gz，检测到首次运行。\n自动切换到初始化模式 (--init)。[/]",
            border_style="yellow",
        ))
        init_mode = True

    if init_mode:
        baseline = {}  # 冷启动：以空 baseline 触发并集合并

    # 4. 三路合并
    console.print("\n[bold blue]● 三路合并计算...[/]")
    plan = merge.three_way_merge(win_manifest, mac_manifest, baseline)

    # 5. 熔断检查
    print_dry_run(plan, win_manifest, mac_manifest)
    warning, blocked = trash.review_summary(plan, win_manifest, mac_manifest, cb_ratio)
    if warning:
        console.print(warning, style="bold red", markup=False)
    if blocked:
        console.print("禁止整端清空，请检查同步目录。")
        ssh.close()
        sys.exit(1)

    active = [a for a in plan if a["action"] != "SKIP"]
    if not active:
        console.print("\n[green]✓ 双端已是最新状态，无需同步。[/]")
        ssh.close()
        return

    # 7. 用户确认
    count = sum(i["action"] in ("QUARANTINE_WIN", "QUARANTINE_MAC") for i in active)
    prompt = "输入待隔离总数确认执行，其他输入取消" if warning else "回车确认执行，输入 q 取消"
    console.print(f"\n[bold]{prompt}：[/] ", end="")
    try:
        ans = input()
    except (KeyboardInterrupt, EOFError):
        ans = "q"

    if ans.strip() != (str(count) if warning else ""):
        console.print("[yellow]已取消。[/]")
        ssh.close()
        return

    # 8. 执行
    console.print("\n[bold blue]● 执行中...[/]")
    execute(plan, cfg, ssh, sftp_client, win_root, mac_root)

    # 9. 保存 baseline
    save_baseline(win_manifest, mac_manifest, plan)
    console.print(f"\n[green bold]✓ 同步完成！Baseline 已更新。[/]")

    # 10. 清理过期隔离文件
    trash.purge_expired(win_root, safety.get("quarantine_days", 30))

    ssh.close()


if __name__ == "__main__":
    main()
