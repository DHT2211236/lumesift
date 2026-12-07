def test_process_performance_does_not_scan_task_or_photo_state(monkeypatch):
    import app
    from pic_selecter import image_work

    monkeypatch.setattr(image_work, 'snapshot', lambda: dict(scope='process', active=0, capacity=2, stages={}))
    monkeypatch.setattr(app.file_transfers, 'metrics_snapshot', lambda: dict(active=0, limit=4, copied_bytes=10))
    monkeypatch.setattr(app, 'save_state', lambda *_: (_ for _ in ()).throw(AssertionError('read-only endpoint')))
    with app.app.test_client() as client:
        response = client.get('/api/performance')
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.json == dict(scope='process', images=dict(scope='process', active=0, capacity=2, stages={}),
                                 transfers=dict(active=0, limit=4, copied_bytes=10))


def test_processing_placeholder_can_retry_same_url_when_cache_appears(tmp_path, monkeypatch):
    import app
    from types import SimpleNamespace
    from PIL import Image

    monkeypatch.setattr(app, 'DATA', tmp_path)
    monkeypatch.setattr(app.photo_cache, 'ROOT', tmp_path / 'cache')
    thumb = tmp_path / 'work/thumb.jpg'
    source = '/synthetic-offline/photo.jpg'
    job = SimpleNamespace(photo_items=[dict(path=source, thumb=str(thumb))],
                          file_check_mode='filename', job_id='isolated')
    with app.app.test_request_context('/api/image'):
        missing = app._saved_processing_image(job, source)
        assert missing.status_code == 503
        assert missing.headers['Cache-Control'] == 'no-store'
        assert missing.headers['X-Image-Status'] == 'failed'
        thumb.parent.mkdir()
        with Image.new('RGB', (20, 20)) as image:
            image.save(thumb)
        ready = app._saved_processing_image(job, source)
        assert ready.status_code == 200
        assert ready.mimetype == 'image/jpeg'
        ready.close()
