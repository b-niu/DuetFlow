from pathlib import Path
from unittest.mock import Mock

import pytest

from duetflow import scanner, sftp, trash


@pytest.mark.parametrize("count,size,blocked", [
    (1000, 10000, False), (20, 100, False), (21, 100, True),
    (1, 1, True), (5, 6, False), (6, 10, True),
])
def test_side_guard(count, size, blocked):
    plan = [{"action": "QUARANTINE_MAC"}] * count
    assert trash.circuit_breaker_check(plan, (100000, size)) == (blocked, count, count / size)


def test_missing_root(tmp_path):
    with pytest.raises(OSError):
        scanner.scan(tmp_path / "missing", [], [])


def test_duplicate_names(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    for i in range(4):
        (root / "x").write_text(str(i))
        trash.quarantine_local("x", root)
    assert sorted(p.read_text() for p in tmp_path.rglob("x")) == list("0123")


def test_short_download(tmp_path):
    target = tmp_path / "file"
    target.write_bytes(b"original")
    client = Mock()
    client.get.side_effect = lambda _, path: Path(path).write_bytes(b"x")
    client.stat.return_value.st_size = 10
    with pytest.raises(OSError):
        sftp.download(client, "/file", target)
    assert target.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [target]


def test_short_upload(tmp_path):
    source = tmp_path / "file"
    source.write_bytes(b"original")
    client = Mock()
    client.stat.return_value.st_size = 1
    with pytest.raises(OSError):
        sftp.upload(client, source, "/file")
    client.posix_rename.assert_not_called()
    temp = client.put.call_args.args[1]
    assert temp != "/file"
    client.remove.assert_called_once_with(temp)


def test_review_pairs_once_and_keeps_hard_stop():
    entry = {"size": 42, "hash": "abc"}
    mac = {str(i): entry for i in range(6)}
    plan = [{"action": "QUARANTINE_MAC", "path": p} for p in mac]
    plan.append({"action": "WIN_TO_MAC", "path": "new"})
    warning, blocked = trash.review_summary(plan, {"new": entry}, mac)
    assert blocked and "疑似移动 1，未配对 5" in warning
    mac["kept"] = entry
    warning, blocked = trash.review_summary(plan, {"new": entry}, mac)
    assert warning and not blocked
    assert trash.transfers_first(plan)[0]["path"] == "new"
    assert trash.review_summary(plan[1:], {"new": entry}, mac) == ("", False)


def test_alias_is_never_quarantined_after_transfer():
    with pytest.raises(ValueError):
        trash.transfers_first([
            {"action": "QUARANTINE_MAC", "path": "Old"},
            {"action": "WIN_TO_MAC", "path": "old"},
        ])
