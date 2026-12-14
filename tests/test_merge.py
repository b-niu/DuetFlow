"""测试 duetflow.merge 模块的三路合并逻辑与冷启动逻辑"""

from duetflow import merge


def test_cold_start_merge():
    """冷启动模式（baseline 为空）：测试按文件存在情况与修改时间合并"""
    win_manifest = {
        "a.txt": {"mtime": 100, "hash": "h1"},
        "b.txt": {"mtime": 200, "hash": "h2_win"},
        "c.txt": {"mtime": 100, "hash": "h3_same"},
    }
    mac_manifest = {
        "b.txt": {"mtime": 150, "hash": "h2_mac"},
        "c.txt": {"mtime": 100, "hash": "h3_same"},
        "d.txt": {"mtime": 100, "hash": "h4"},
    }
    baseline = {}

    plan = merge.three_way_merge(win_manifest, mac_manifest, baseline)
    plan_dict = {item["path"]: item["action"] for item in plan}

    assert plan_dict["a.txt"] == "WIN_TO_MAC"
    assert plan_dict["d.txt"] == "MAC_TO_WIN"
    assert plan_dict["c.txt"] == "SKIP"
    # b.txt Win 端的 mtime (200) 大于 Mac 端 (150)，故保留 Win 端
    assert plan_dict["b.txt"] == "WIN_TO_MAC"


def test_three_way_merge_cases():
    """正常三路合并模式：测试全部判决分支"""
    baseline = {
        "unchanged.txt": {"hash": "h1", "sides": "wm"},
        "win_mod.txt": {"hash": "h2_base", "sides": "wm"},
        "mac_mod.txt": {"hash": "h3_base", "sides": "wm"},
        "conflict.txt": {"hash": "h4_base", "sides": "wm"},
        "win_del.txt": {"hash": "h5_base", "sides": "wm"},
        "mac_del.txt": {"hash": "h6_base", "sides": "wm"},
        "mod_del.txt": {"hash": "h7_base", "sides": "wm"},
    }

    win_manifest = {
        "unchanged.txt": {"hash": "h1"},
        "win_mod.txt": {"hash": "h2_new"},
        "mac_mod.txt": {"hash": "h3_base"},
        "conflict.txt": {"hash": "h4_win"},
        "mac_del.txt": {"hash": "h6_base"},
        "mod_del.txt": {"hash": "h7_win"},
    }

    mac_manifest = {
        "unchanged.txt": {"hash": "h1"},
        "win_mod.txt": {"hash": "h2_base"},
        "mac_mod.txt": {"hash": "h3_new"},
        "conflict.txt": {"hash": "h4_mac"},
        "win_del.txt": {"hash": "h5_base"},
    }

    plan = merge.three_way_merge(win_manifest, mac_manifest, baseline)
    plan_dict = {item["path"]: item for item in plan}

    assert plan_dict["unchanged.txt"]["action"] == "SKIP"
    assert plan_dict["win_mod.txt"]["action"] == "WIN_TO_MAC"
    assert plan_dict["mac_mod.txt"]["action"] == "MAC_TO_WIN"
    assert plan_dict["conflict.txt"]["action"] == "CONFLICT"
    assert plan_dict["win_del.txt"]["action"] == "QUARANTINE_MAC"
    assert plan_dict["mac_del.txt"]["action"] == "QUARANTINE_WIN"
    assert plan_dict["mod_del.txt"]["action"] == "CONFLICT"
    assert plan_dict["mod_del.txt"]["reason"] == "modified_vs_deleted"


def test_find_mac_only_new_files():
    """测试在 Windows 大幅重整场景下，精准识别 Mac 端独有新增文件"""
    baseline = {
        "old_folder/file1.txt": {"hash": "h1"},
        "old_folder/file2.txt": {"hash": "h2"},
        "common.txt": {"hash": "h_comm"},
    }

    # Windows 端重整后：old_folder 整体被改名为 new_folder
    # 并且删除了某个文件，新增了本地文件
    win_manifest = {
        "new_folder/file1.txt": {"hash": "h1"},
        "new_folder/file2.txt": {"hash": "h2"},
        "common.txt": {"hash": "h_comm"},
        "win_local_new.txt": {"hash": "h_win_new"},
    }

    # Mac 端在 Win 重整期间：
    # 1. 依然保留旧结构 old_folder/file1.txt (来自 baseline) -> 不应被算作 Mac 新文件
    # 2. common.txt (来自 baseline) -> 不应被算作 Mac 新文件
    # 3. 产生了一个全新的文档 mac_note.md (不在 baseline，也不在 Win) -> 应被识别为 Mac 独有新文件！
    # 4. 产生了一个子目录文档 project/idea.docx (不在 baseline，也不在 Win) -> 应被识别为 Mac 独有新文件！
    # 5. 一个锁定的临时文件 (status=SKIPPED_LOCKED) -> 应被跳过
    mac_manifest = {
        "old_folder/file1.txt": {"hash": "h1"},
        "old_folder/file2.txt": {"hash": "h2"},
        "common.txt": {"hash": "h_comm"},
        "mac_note.md": {"size": 1024, "mtime": 1700000000, "hash": "h_mac_new"},
        "project/idea.docx": {"size": 2048, "mtime": 1700000010, "hash": "h_idea"},
        "locked_temp.tmp": {"status": "SKIPPED_LOCKED"},
    }

    found = merge.find_mac_only_new_files(win_manifest, mac_manifest, baseline)
    found_paths = [f["path"] for f in found]

    # 验证只有真正的 Mac 独有新文件被抓取出来
    assert found_paths == ["mac_note.md", "project/idea.docx"]
    assert found[0]["size"] == 1024
    assert found[0]["hash"] == "h_mac_new"



def test_no_false_conflict_when_both_sides_identical():
    """双端内容一致但基线陈旧（如被 rsync 同步过）时不应报冲突"""
    baseline = {"same.md": {"hash": "h_old"}}
    win_manifest = {"same.md": {"hash": "h_new", "mtime": 100}}
    mac_manifest = {"same.md": {"hash": "h_new", "mtime": 100}}

    plan = merge.three_way_merge(win_manifest, mac_manifest, baseline)
    item = {p["path"]: p for p in plan}["same.md"]
    assert item["action"] == "SKIP"
    assert item["reason"] == "both_same_content"


def test_real_conflict_still_detected():
    """两端各自改成不同内容，仍应判为 CONFLICT"""
    baseline = {"c.md": {"hash": "h_base"}}
    win_manifest = {"c.md": {"hash": "h_win"}}
    mac_manifest = {"c.md": {"hash": "h_mac"}}

    plan = merge.three_way_merge(win_manifest, mac_manifest, baseline)
    assert {p["path"]: p["action"] for p in plan}["c.md"] == "CONFLICT"


def test_delete_propagation_requires_both_sides_evidence():
    """基线无法证明文件曾在两端同时存在时，不得把本地唯一副本隔离掉"""
    # 旧基线（无 sides 字段）：Mac 端从未有该文件
    legacy = {"only_win.xlsx": {"hash": "h1"}}
    plan = merge.three_way_merge({"only_win.xlsx": {"hash": "h1"}}, {}, legacy)
    item = {p["path"]: p for p in plan}["only_win.xlsx"]
    assert item["action"] == "SKIP"
    assert item["reason"] == "delete_unverified"

    # 单端重建的基线：明确只见过 Windows 侧
    win_only = {"only_win.xlsx": {"hash": "h1", "sides": "w"}}
    plan = merge.three_way_merge({"only_win.xlsx": {"hash": "h1"}}, {}, win_only)
    assert {p["path"]: p["action"] for p in plan}["only_win.xlsx"] == "SKIP"

    # 基线证明曾在两端：真实删除，照旧隔离 Windows 侧
    both = {"once_both.docx": {"hash": "h2", "sides": "wm"}}
    plan = merge.three_way_merge({"once_both.docx": {"hash": "h2"}}, {}, both)
    assert {p["path"]: p["action"] for p in plan}["once_both.docx"] == "QUARANTINE_WIN"
