"""测试 baseline 的分侧记录（sides / win_mtime / mac_mtime）与分侧缓存投影"""

import gzip
import json

import pytest

from duetflow import cli


@pytest.fixture
def patched_baseline(tmp_path, monkeypatch):
    path = tmp_path / "baseline.json.gz"
    monkeypatch.setattr(cli, "BASELINE_PATH", path)
    return path


def _read(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)["files"]


def test_save_baseline_records_both_sides_when_identical(patched_baseline):
    """两端内容一致时，两侧的 mtime/size 都应记录，供下次各自缓存"""
    win = {"a.md": {"size": 10, "mtime": 100.5, "hash": "h1", "is_text": True}}
    mac = {"a.md": {"size": 10, "mtime": 100.0, "hash": "h1", "is_text": True}}

    cli.save_baseline(win, mac)
    entry = _read(patched_baseline)["a.md"]

    assert entry["sides"] == "wm"
    assert entry["win_mtime"] == 100.5
    assert entry["mac_mtime"] == 100.0


def test_save_baseline_never_records_other_side_hash_as_own(patched_baseline):
    """两端 hash 不同时，目标侧绝不能借源端的 hash 记上自己的 mtime"""
    win = {"b.md": {"size": 10, "mtime": 200.0, "hash": "h_win", "is_text": True}}
    mac = {"b.md": {"size": 12, "mtime": 300.0, "hash": "h_mac", "is_text": True}}

    cli.save_baseline(win, mac, [{"action": "WIN_TO_MAC", "path": "b.md"}])
    entry = _read(patched_baseline)["b.md"]

    assert entry["hash"] == "h_win"
    assert entry["win_mtime"] == 200.0
    # 传输后 Mac 端内容变了、mtime 也变了 → 不能给缓存，必须下次重算
    assert "mac_mtime" not in entry


def test_save_baseline_marks_single_side(tmp_path, monkeypatch):
    """只在 Windows 上存在的文件，sides 只能是 w（用于阻断删除传播误判）"""
    monkeypatch.setattr(cli, "BASELINE_PATH", tmp_path / "b.json.gz")
    cli.save_baseline({"only_win.xlsx": {"size": 1, "mtime": 1.0, "hash": "h"}}, {})
    assert _read(tmp_path / "b.json.gz")["only_win.xlsx"]["sides"] == "w"


def test_project_for_side_skips_entries_without_own_record():
    """投影只输出该侧确实记录过的条目，避免拿对端 mtime 冒充"""
    baseline = {
        "both.md": {"hash": "h1", "win_mtime": 100.5, "win_size": 10,
                    "mac_mtime": 100.0, "mac_size": 10, "sides": "wm"},
        "win_only.md": {"hash": "h2", "win_mtime": 50.0, "win_size": 5, "sides": "w"},
        "legacy.md": {"hash": "h3", "mtime": 70.0, "size": 7},  # 旧基线，无分侧记录
    }

    win_proj = cli.project_for_side(baseline, "win")
    mac_proj = cli.project_for_side(baseline, "mac")

    assert set(win_proj) == {"both.md", "win_only.md"}
    assert set(mac_proj) == {"both.md"}
    assert win_proj["both.md"]["mtime"] == 100.5
    assert mac_proj["both.md"]["mtime"] == 100.0
    assert "legacy.md" not in win_proj and "legacy.md" not in mac_proj


def test_scan_hits_cache_via_side_projection(tmp_path):
    """用分侧投影作为 prev_manifest 时，未变文件应命中缓存不再读盘"""
    from duetflow import scanner

    root = tmp_path / "ws"
    root.mkdir()
    (root / "data.md").write_text("hello", encoding="utf-8")
    mf = scanner.scan(str(root), [], [".md"])

    baseline = {
        "data.md": {
            "hash": mf["data.md"]["hash"],
            "win_mtime": mf["data.md"]["mtime"],
            "win_size": mf["data.md"]["size"],
            "mac_mtime": 1.0,             # 对端时刻，绝不能用来比对本机文件
            "mac_size": 999,
            "sides": "wm",
        }
    }

    proj = cli.project_for_side(baseline, "win")
    # 篡改投影中的 hash 值以便确认「确实复用了缓存」
    proj["data.md"]["hash"] = "CACHED"
    again = scanner.scan(str(root), [], [".md"], prev_manifest=proj)
    assert again["data.md"]["hash"] == "CACHED"

    # 用 mac 侧投影则不应命中（size/mtime 都对不上）
    mac_proj = cli.project_for_side(baseline, "mac")
    mac_proj["data.md"]["hash"] = "CACHED_MAC"
    again2 = scanner.scan(str(root), [], [".md"], prev_manifest=mac_proj)
    assert again2["data.md"]["hash"] != "CACHED_MAC"


def test_modified_vs_deleted_conflict_not_marked_both_sides(patched_baseline):
    """改/删冲突只有一端还有文件，不能记成「双端都有」，否则下次会删掉唯一副本"""
    win = {"x.docx": {"size": 5, "mtime": 10.0, "hash": "h_win", "is_text": False}}
    mac = {}
    plan = [{"action": "CONFLICT", "path": "x.docx", "reason": "modified_vs_deleted"}]

    cli.save_baseline(win, mac, plan)
    entry = _read(patched_baseline)["x.docx"]
    assert entry["sides"] == "w"

    # 下一次运行不得把它判成「Mac 已删除」
    from duetflow import merge
    next_plan = merge.three_way_merge(win, mac, {p: e for p, e in
                                                 _read(patched_baseline).items()})
    item = {p["path"]: p for p in next_plan}["x.docx"]
    assert item["action"] == "SKIP"


def test_saved_baseline_is_stable_for_unchanged_pair(patched_baseline):
    """两端内容一致时，用新基线复跑合并必须全是 SKIP（不该冒出删除动作）"""
    win = {
        "a.md": {"size": 3, "mtime": 10.0, "hash": "h1", "is_text": True},
        "b.md": {"size": 4, "mtime": 11.0, "hash": "h2", "is_text": True},
    }
    mac = {k: dict(v) for k, v in win.items()}

    cli.save_baseline(win, mac, [])
    new = _read(patched_baseline)

    from duetflow import merge
    plan = merge.three_way_merge(win, mac, new)
    assert all(p["action"] == "SKIP" for p in plan), plan
