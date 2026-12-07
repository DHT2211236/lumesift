import threading
from pathlib import Path

from PIL import Image

from pic_selecter import watermark


def test_real_watermark_export_preserves_existing_output_and_same_stem(tmp_path):
    first, second = tmp_path / 'frame.jpg', tmp_path / 'frame.png'
    Image.new('RGB', (180, 120), 'red').save(first)
    Image.new('RGB', (180, 120), 'blue').save(second)
    originals = {path: path.read_bytes() for path in (first, second)}
    output = tmp_path / 'output'
    output.mkdir()
    (output / 'frame.jpg').write_bytes(b'previous export')

    result = watermark.batch_export([first, second], output, watermark.WatermarkConfig())

    assert result == {'ok': 2, 'failed': [], 'total': 2}
    assert (output / 'frame.jpg').read_bytes() == b'previous export'
    files = sorted(output.glob('frame-*.jpg'))
    assert len(files) == 2
    colors = []
    for path in files:
        with Image.open(path) as image:
            colors.append(max(range(3), key=lambda channel: image.getpixel((90, 60))[channel]))
    assert colors == [0, 2]
    assert {path: path.read_bytes() for path in (first, second)} == originals


def test_cancel_keeps_completed_outputs_and_reports_real_progress(tmp_path):
    first, second = tmp_path / 'one.jpg', tmp_path / 'two.jpg'
    for path in (first, second):
        Image.new('RGB', (120, 100), 'green').save(path)
    progress = []
    output = tmp_path / 'output'
    result = watermark.batch_export([first, second], output, watermark.WatermarkConfig(),
                                    progress_cb=lambda *record: progress.append(record),
                                    cancel_check=lambda: bool(progress))
    assert result == {'ok': 1, 'failed': [], 'total': 2}
    assert progress == [(1, 2, 'one.jpg')]
    assert [p.name for p in output.iterdir()] == ['one.jpg']


def test_http_reopens_current_export_rejects_duplicate_and_isolates_tasks(tmp_path, monkeypatch):
    import app as server

    source = tmp_path / 'photo.jpg'
    Image.new('RGB', (180, 120), 'yellow').save(source)
    state = server.SessionState(folder=str(tmp_path), engine='fast', job_id='first', dry_run=False,
                                groups=[server.GroupState(images=[str(source)], winner=str(source), finished=True, applied=True)])
    monkeypatch.setattr(server, 'ACTIVE_JOB', 'first')
    monkeypatch.setattr(server, 'SESSION', state)
    monkeypatch.setattr(server, 'JOBS', {key: server.JobState(folder=str(tmp_path), job_id=key, engine='fast', dry_run=False)
                                       for key in ('first', 'second')})
    monkeypatch.setattr(server, 'WATERMARK_JOB', None)
    root = tmp_path / 'watermarks'
    root.mkdir()
    monkeypatch.setattr(server, '_result_directory', lambda *_args: root)
    monkeypatch.setattr(server.time, 'strftime', lambda *_args: 'same-second')
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    real_export = watermark.batch_export
    real_run = server._run_watermark_job

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real_export(*args, **kwargs)

    def finish(*args):
        try:
            real_run(*args)
        finally:
            finished.set()

    monkeypatch.setattr(watermark, 'batch_export', hold)
    monkeypatch.setattr(server, '_run_watermark_job', finish)
    client = server.app.test_client()
    origin = {'Origin': 'http://localhost'}
    post = lambda action, owner: client.post(f'/api/watermark/{action}', json={},
                                             headers={**origin, 'X-Task-ID': owner})
    get = lambda owner: client.get('/api/watermark/status', query_string={'job_id': owner}).json
    first = post('start', 'first')
    assert first.status_code == 200, first.json
    try:
        assert entered.wait(5)
        assert get('first')['status'] == 'running'
        assert get('second')['status'] == 'idle'
        assert post('start', 'first').status_code == 409
        assert post('cancel', 'second').status_code == 409
    finally:
        release.set()
        assert finished.wait(5)
    assert get('first')['ok'] == 1
    finished.clear()
    second = post('start', 'first')
    assert second.status_code == 200 and second.json['out_dir'] != first.json['out_dir']
    assert finished.wait(5)
    assert all((Path(response.json['out_dir']) / 'photo.jpg').is_file() for response in (first, second))
