import os
import sys
import pytest
@pytest.fixture(autouse=True)
def isolated_statistics(monkeypatch, tmp_path):
    from pic_selecter import task_statistics
    monkeypatch.setattr(task_statistics, "DATABASE", tmp_path / "statistics.sqlite3")
    task_statistics.PHOTO_CACHE.clear()
    task_statistics.ERROR = ""

from pathlib import Path

os.environ.setdefault("PIC_SELECTER_NO_REGISTRY", "1")
os.environ.setdefault("SHIGUANG_DATA_DIR", str(Path(__file__).resolve().parents[2] / "work" / "test-runtime-data"))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def isolated_scheduler_history(monkeypatch, tmp_path):
    from pic_selecter import file_transfers
    monkeypatch.setattr(file_transfers, "ROOT", tmp_path / "transfer-journal")
    monkeypatch.setenv("SHIGUANG_SCHEDULER_HISTORY", str(tmp_path / "scheduler.json"))
    monkeypatch.setenv("PIC_SELECTER_CONCURRENCY_HISTORY", str(tmp_path / "concurrency.json"))
    from pic_selecter import scheduler_v2
    scheduler_v2._SCOPES.clear()
    scheduler_v2._FLIGHTS.clear()
