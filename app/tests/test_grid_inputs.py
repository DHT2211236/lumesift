"""验证实际编码的输入、图格身份及部分成功，而非只检查界面设置。"""
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from pic_selecter import scoring_pipeline_v42 as pipeline, scoring_v42 as scoring
from pic_selecter.scoring_contracts_v42 import ContractError
from test_v42 import observation, PROFILE


@pytest.mark.parametrize('side', [256, 384, 512])
@pytest.mark.parametrize('layout,count,cols', [('single',1,0), ('grid_2x2',4,2), ('grid_3x3',9,3)])
def test_encoded_size_and_grid_identity(monkeypatch, tmp_path, side, layout, count, cols):
    infos = []
    for index in range(count):
        path = tmp_path / f'{index}.jpg'
        Image.new('RGB', (1600, 900) if index % 2 == 0 else (900,1600), (20+index*20,30,50)).save(path)
        infos.append(SimpleNamespace(path=str(path), companions=[]))
    monkeypatch.setattr(pipeline, 'DATA', tmp_path/'audit')
    monkeypatch.setattr(pipeline.judge, '_client', lambda: object())
    captured = []
    def transport(client, model, messages, **kwargs):
        captured.append(messages)
        value = {'results': [observation(scoring.photo_id(i.path), PROFILE['profile_id'], dimension='D4') for i in reversed(infos)]}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)), finish_reason='stop')])
    monkeypatch.setattr(pipeline.judge, '_chat_once_request', transport)
    values, meta = pipeline.request_batch(infos, 'mock', 'observe', [PROFILE]*count,
        side=side, dimension='D4', granularity=layout)
    images = [v['image_url']['url'] for v in captured[0][1]['content'] if v['type']=='image_url']
    assert len(images) == 1
    with Image.open(io.BytesIO(base64.b64decode(images[0].split(',',1)[1]))) as encoded:
        if cols:
            gap = pipeline.judge.GRID_GAP
            assert encoded.size == (cols*side+(cols+1)*gap, cols*(side+max(32,side//10))+(cols+1)*gap)
            assert list(encoded.size) == meta['image_size']
        else:
            assert max(encoded.size) == side
    manifest = json.loads(Path(meta['contract_audit_path']).read_text())['manifest']
    for index, (info, item) in enumerate(zip(infos, manifest), 1):
        assert item['photo_id'] == scoring.photo_id(info.path)
        assert values[item['photo_id']]['photo_id'] == item['photo_id']
        assert item['rubric_id'] == PROFILE['profile_id']
        assert item['view_refs'][0]['image_ref'] == item['image_ref']
        if cols:
            assert item['grid_index'] == item['view_refs'][0]['grid_index'] == index
            assert (item['row'], item['column']) == ((index-1)//cols+1, (index-1)%cols+1)
    assert meta['image_side'] == side and meta['image_layout'] == layout


def test_missing_photo_preserves_other_grid_results(monkeypatch, tmp_path):
    infos = []
    for index in range(4):
        path = tmp_path / f'{index}.jpg'; Image.new('RGB',(500,700)).save(path)
        infos.append(SimpleNamespace(path=str(path), companions=[]))
    monkeypatch.setattr(pipeline, 'DATA', tmp_path/'audit')
    monkeypatch.setattr(pipeline.judge, '_client', lambda: object())
    value = {'results': [observation(scoring.photo_id(i.path), PROFILE['profile_id'], dimension='D4') for i in infos[:3]]}
    monkeypatch.setattr(pipeline.judge, '_chat_once_request', lambda *a,**kw: SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=json.dumps(value)), finish_reason='stop')]))
    values, _ = pipeline.request_batch(infos,'mock','observe',[PROFILE]*4,side=384,granularity='grid_2x2',dimension='D4')
    assert all(isinstance(values[scoring.photo_id(i.path)], dict) for i in infos[:3])
    assert isinstance(values[scoring.photo_id(infos[3].path)], ContractError)
