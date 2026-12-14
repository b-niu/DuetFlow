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
