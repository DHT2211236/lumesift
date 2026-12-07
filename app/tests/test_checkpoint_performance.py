"""Generated files only: checkpoint costs stay linear without weaker identities."""
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import app as server
from pic_selecter import file_checks, scoring_ordinal as ordinal, selection


def test_filename_checkpoint_reuses_one_inventory_and_input_snapshot(tmp_path, monkeypatch):
    folder = tmp_path / "photos"
    folder.mkdir()
    infos = []
    for n in range(100):
        photo, raw = folder / f"P{n:04d}.HIF", folder / f"P{n:04d}.ARW"
        photo.write_bytes(b"generated-hif")
        raw.write_bytes(b"generated-raw")
        infos.append(SimpleNamespace(path=str(photo), companions=[str(raw)], phash="fingerprint"))
    config = {"engine": "tycoon", "selection_config": {"file_check_mode": "filename"}}
    monkeypatch.setattr(server, "_work_dir_for", lambda _: tmp_path / "state")
    original_iterdir, original_record = Path.iterdir, server._input_record
    enumerations, record_paths = [], []

    def iterdir(path):
        if path == folder:
            enumerations.append(path)
        return original_iterdir(path)

    def record(path, *args, **kwargs):
        record_paths.append(path)
        return original_record(path, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(server, "_input_record", record)
    server.save_ai_checkpoint(str(folder), config, infos, {"v42_stages": {}}, job_id="performance")
    assert len(enumerations) == 1
    assert len(record_paths) == 200  # each primary and RAW exactly once
    payload = json.loads(server.job_checkpoint_path(str(folder), "performance").read_text())
    by_path = {record["path"]: record for record in payload["inputs"]}
    inputs = [[i.path, by_path[i.path]["size"], by_path[i.path]["mtime_ns"], i.phash,
               by_path[i.path]["weak_identity"]] for i in sorted(infos, key=lambda i: i.path)]
    assert payload["input_hash"] == hashlib.sha256(json.dumps(
        inputs, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()

    # No directory inventory may survive the save and hide a newly added companion.
    (folder / "P0000.NEF").write_bytes(b"new-companion")
    enumerations.clear()
    _, changed_hash = server._checkpoint_fingerprint(config, infos)
    assert len(enumerations) == 1
    assert changed_hash != payload["input_hash"]
    assert file_checks._INVENTORIES.get() is None


def test_part_plan_build_and_validation_use_scoped_inventory(tmp_path, monkeypatch):
    folder = tmp_path / "photos"
    folder.mkdir()
    pairs = []
    for n in range(100):
        photo, raw = folder / f"P{n:04d}.HIF", folder / f"P{n:04d}.ARW"
        photo.write_bytes(b"generated-hif")
        raw.write_bytes(b"generated-raw")
        pairs.append((str(photo), [str(raw)]))
    monkeypatch.setattr(server, "DATA", tmp_path / "state")
    monkeypatch.setattr(server, "JOBS", {})
    monkeypatch.setattr(server.grouper, "scan_folder", lambda *args, **kwargs: pairs)
    monkeypatch.setattr(server, "_part_previews", lambda *args: [])
    original = Path.iterdir
    enumerations = []

    def iterdir(path):
        if path == folder:
            enumerations.append(path)
        return original(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    plan = server._build_part_plan(str(folder), 100, ["hif", "raw"], False, True,
                                   defer_preparation=True, file_check_mode="filename")
    assert len(enumerations) == 1
    data = {"part_plan_id": plan["plan_id"], "selection_config": {"file_check_mode": "filename"}}
    enumerations.clear()
    server._validated_part_plan(data, str(folder), ["hif", "raw"], False, True)
    assert len(enumerations) == 1
    Path(pairs[0][1][0]).write_bytes(b"changed-raw")
    with pytest.raises(ValueError, match="照片已改变"):
        server._validated_part_plan(data, str(folder), ["hif", "raw"], False, True)
    assert file_checks._INVENTORIES.get() is None


def test_slow_checkpoint_logs_stage_timings_without_config_secrets(tmp_path, monkeypatch, caplog):
    photo = tmp_path / "generated.jpg"
    photo.write_bytes(b"generated")
    ticks = iter([0., .4, 1.2])
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: 1., monotonic=lambda: next(ticks)))
    monkeypatch.setattr(server, "_work_dir_for", lambda _: tmp_path / "state")
    with caplog.at_level("INFO", logger="pic_selecter"):
        server.save_ai_checkpoint(str(tmp_path), {"api_key": "must-not-log"},
                                  [SimpleNamespace(path=str(photo), phash="0")], {},
                                  job_id="timing-test", stage="v42_stages")
    assert "manifest_ms=400 total_ms=1200" in caplog.text
    assert "job=timing-test stage=v42_stages inputs=1" in caplog.text
    assert "must-not-log" not in caplog.text


@pytest.mark.parametrize("experiment,confidence,expected_commits", [
    ("baseline", .8, 3), ("review", .4, 4),
])
def test_ordinal_checkpoints_each_final_result_once_but_keeps_review_round(
        tmp_path, monkeypatch, experiment, confidence, expected_commits):
    photo = tmp_path / "generated.jpg"
    photo.write_bytes(b"not-decoded-by-mock")
    info = SimpleNamespace(path=str(photo), companions=[], phash="0")
    monkeypatch.setattr(ordinal.wire, "fingerprint", lambda _: "generated-proof")
    from pic_selecter import rating_decisions_v2
    monkeypatch.setattr(rating_decisions_v2, "original_ratings", lambda *args: {str(photo): 0})
    calls = []

    def request(infos, model, *args, **kwargs):
        calls.append(1)
        return {ordinal.scoring_v42.photo_id(str(photo)): {
            "reason": "Visible evidence", "prediction": 1, "confidence": confidence,
        }}, {"model": model}

    monkeypatch.setattr(ordinal, "request", request)
    snapshots = []
    saved = {}

    def save(key, value):
        saved[key] = copy.deepcopy(value)

    def batch(values):
        saved.update(copy.deepcopy(values))
        snapshots.append(copy.deepcopy(values))

    save.batch = batch
    config = selection.normalize({"scoring_protocol": ordinal.PROTOCOL, "experiment_id": experiment})
    result = ordinal.score_paths([info], [str(photo)], "mock", config=config, checkpoint_cb=save, workers=1)
    assert len(snapshots) == expected_commits
    # Initial checkpoint and final pipeline flush remain; one final-result commit per photo.
    result_snapshots = [s for s in snapshots[1:-1] if "result" in s["v42_stages"][str(photo)]]
    assert len(result_snapshots) == 1
    assert len(calls) == (2 if experiment == "review" else 1)
    assert saved["v42_stages"][str(photo)]["result"] == result[str(photo)]
    if experiment == "review":
        partial = snapshots[1]["v42_stages"][str(photo)]
        assert len(partial["rounds"]) == 1 and "result" not in partial
    before = len(calls)
    resumed = ordinal.score_paths([info], [str(photo)], "mock", config=config, checkpoint=saved, workers=1)
    assert len(calls) == before
    assert resumed == result
