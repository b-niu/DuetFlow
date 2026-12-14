"""测试 GUI 线程生命周期与安全防护"""

import pytest
from PySide6.QtWidgets import QApplication, QHeaderView
from duetflow.gui import SyncThread, MainWindow, DeletionReviewDialog

@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app

def test_syncthread_instantiation_and_stop(qapp):
    cfg = {"_resolved": {"local_root": ".", "remote_root": "/tmp", "is_win": True, "host": "127.0.0.1", "port": 22, "user": "test"}}
    thread = SyncThread(cfg)
    assert not thread.isRunning()
    assert not thread._is_cancelled()
    thread.stop()
    assert thread._is_cancelled()

def test_mainwindow_table_fixed_headers(qapp):
    win = MainWindow()
    # 验证主计划表格的 verticalHeader 是否为 Fixed 且行高固定
    assert win._table.verticalHeader().sectionResizeMode(0) == QHeaderView.Fixed
    assert win._table.verticalHeader().defaultSectionSize() == 28

def test_deletion_dialog_fixed_headers(qapp):
    items = [{"path": f"f_{i}.txt", "action": "QUARANTINE_MAC"} for i in range(5)]
    dlg = DeletionReviewDialog(items)
    assert dlg._table.verticalHeader().sectionResizeMode(0) == QHeaderView.Fixed
    assert dlg._table.verticalHeader().defaultSectionSize() == 32


def test_large_review_choices(qapp):
    items = [{"path": str(i), "action": "QUARANTINE_MAC"} for i in range(5836)]
    dialog = DeletionReviewDialog(items)
    dialog._set_all_choices(2)
    dialog._set_choice(0, 1)
    dialog._set_choice(5835, 0)
    dialog._on_confirm()
    updates = dialog.resolved_plan_updates
    assert updates["0"]["action"] == "MAC_TO_WIN"
    assert updates["5835"]["action"] == "QUARANTINE_MAC"
    assert sum(i["action"] == "SKIP" for i in updates.values()) == 5834


@pytest.mark.parametrize("answer,ok,empty", [("6", False, False), ("5", True, False), ("6", True, True)])
def test_review_does_not_start_unconfirmed_sync(qapp, monkeypatch, answer, ok, empty):
    from unittest.mock import Mock
    from duetflow import gui

    win = MainWindow()
    win._cfg = {}
    win._plan = [{"path": str(i), "action": "QUARANTINE_MAC"} for i in range(6)]
    win._last_win_manifest = {}
    win._last_mac_manifest = {str(i): {"size": 2, "hash": "x"} for i in range(6 if empty else 7)}
    def accept(dialog):
        dialog._on_confirm()
        return gui.QDialog.Accepted

    prompt = Mock(return_value=(answer, ok))
    blocked = Mock()
    start = Mock()
    monkeypatch.setattr(DeletionReviewDialog, "exec", accept)
    monkeypatch.setattr(gui.QInputDialog, "getText", prompt)
    monkeypatch.setattr(gui.QMessageBox, "critical", blocked)
    monkeypatch.setattr(SyncThread, "start", start)
    win._start_execute_inner()
    assert blocked.called == empty
    assert prompt.called != empty
    start.assert_not_called()
