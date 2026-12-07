"""CP8 · C90：清理失败按类别汇总（V4 结果文字依据），重试成功后失败类别清空。"""
import os
from pathlib import Path

from pic_selecter import cache_cleanup


def _entry(path, label):
    st = path.stat()
    return dict(path=str(path), root=str(path.parent), anchor=str(path.parent), size=st.st_size, device=st.st_dev,
                inode=st.st_ino, mtime_ns=st.st_mtime_ns, label=label)


def test_failed_categories_group_by_label_and_clear_on_retry(tmp_path):
    thumbs = tmp_path / "thumbs"; thumbs.mkdir()
    a, b, c = thumbs / "a.jpg", thumbs / "b.jpg", tmp_path / "log.txt"
    for p, n in ((a, 100), (b, 50), (c, 10)):
        p.write_bytes(b"x" * n)
    plan = dict(entries=[_entry(a, "照片缩略图"), _entry(b, "照片缩略图"), _entry(c, "调试日志")], errors=[])
    plan["entries"][0]["mtime_ns"] += 1  # 模拟清理期间文件变化：保留并记为失败
    plan["entries"][1]["mtime_ns"] += 1
    result = cache_cleanup.clear(plan)
    assert result["failed_categories"] == [dict(label="照片缩略图", count=2, bytes=150, busy=False)]
    assert not c.exists() and a.exists() and b.exists()
    retry = dict(entries=[_entry(a, "照片缩略图"), _entry(b, "照片缩略图")], errors=[])
    again = cache_cleanup.clear(retry)
    assert again["failed_categories"] == [] and again["removed_files"] == 2
