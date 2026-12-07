from types import SimpleNamespace as NS

import numpy as np
import pytest

from pic_selecter import clustering, fast_clustering


def pair(similarity=.98, gap=3):
    common=dict(exif_summary={"camera":"same"},face_embeddings=[np.array([1.,0.])],
        orb_descs=np.zeros((100,32),np.uint8),orb_kps=np.zeros((100,2),np.float32))
    a=NS(path="scene0001.jpg",timestamp=1000,dinov2=np.array([1.,0.]),**common)
    b=NS(path="scene0002.jpg",timestamp=1000+gap,dinov2=np.array([similarity,(1-similarity**2)**.5]),
         **{**common,"face_embeddings":[np.array([0.,1.])]})
    return a,b


def test_strong_nearby_scene_geometry_overrides_unmatched_faces(monkeypatch):
    monkeypatch.setattr(fast_clustering,"_orb_inliers",lambda *a:100)
    a,b=pair()
    assert clustering._pair_similarity(a,b,a.exif_summary,b.exif_summary)>=.95


@pytest.mark.parametrize("similarity,gap,inliers",[(.98,3,4),(.98,45,100),(.7,3,100)])
def test_override_requires_all_three_independent_signals(monkeypatch,similarity,gap,inliers):
    monkeypatch.setattr(fast_clustering,"_orb_inliers",lambda *a:inliers)
    a,b=pair(similarity,gap)
    assert clustering._pair_similarity(a,b,a.exif_summary,b.exif_summary)<.95


def test_metadata_cannot_merge_distant_weakly_matching_scenes(monkeypatch):
    monkeypatch.setattr(fast_clustering,"_orb_inliers",lambda *a:7)
    a,b=pair(.77,60)
    b.face_embeddings=[]
    assert clustering._pair_similarity(a,b,a.exif_summary,b.exif_summary)<=.5
