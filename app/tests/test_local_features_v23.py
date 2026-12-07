from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from pic_selecter import local_models_v23 as local


@pytest.mark.parametrize("size,color", [((64, 64), 0), ((48, 96), 128), ((96, 48), 255)])
def test_sift_empty_detections_keep_batch_shapes(size, color):
    torch = local._dependencies()
    from lightglue import SIFT
    from lightglue.sift import run_opencv_sift
    import cv2

    pixels = np.full(size, color, dtype=np.uint8)
    points, scores, scales, angles, descriptors = run_opencv_sift(cv2.SIFT_create(), pixels)
    assert points.shape == (0, 2)
    assert descriptors.shape == (0, 128)
    assert scores.shape == scales.shape == angles.shape == (0,)
    features = SIFT(backend="opencv").eval().extract(torch.from_numpy(pixels).float()[None] / 255, resize=None)
    assert features["keypoints"].shape == (1, 0, 2)
    assert features["descriptors"].shape == (1, 0, 128)
    assert torch.isfinite(features["descriptors"]).all()


def test_no_points_are_cached_and_return_no_matches_without_calling_lightglue(monkeypatch, tmp_path):
    torch = local._dependencies()
    monkeypatch.setattr(local, "DATA", tmp_path)
    monkeypatch.setattr(local, "_models", {})
    monkeypatch.setattr(local, "_rgb", lambda info: Image.new("RGB", (96, 64), "white"))
    monkeypatch.setattr(local, "_matcher", lambda algorithm: (torch, lambda *a: pytest.fail("No keypoints to match")))
    a, b = SimpleNamespace(path="a"), SimpleNamespace(path="b")
    expected = dict(points0=[], points1=[], size0=[96, 64], size1=[96, 64])
    assert local.match(a, b, ["a", "b"]) == expected
    with np.load(local.feature_file("a"), allow_pickle=False) as saved:
        assert saved["keypoints"].shape == (1, 0, 2)
        assert saved["descriptors"].shape == (1, 0, 128)
    monkeypatch.setattr(local, "_rgb", lambda *a: pytest.fail("Reuse the saved empty features"))
    assert local.match(a, b, ["a", "b"]) == expected
