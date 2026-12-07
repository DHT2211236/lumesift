"""Heavy 2.3 models, imported only inside the task-scoped vision process."""
import hashlib
import math
import os
from pathlib import Path
import sys

import numpy as np

from .edition import ROOT, DATA, LOCAL_MODEL_DIR, VENDOR_DIR

MODELS = LOCAL_MODEL_DIR
FEATURE_VERSION = "rootsift-1024px-1024kp-v1"
MATCH_VERSION = "lightglue-sift-v0.1-v1"
PICK_VERSION = "fgaesq-difftoken-b41a539-v1"
_models = {}
WEIGHT_HASHES = {
    "FGAesQ.pt": "7249cd7066aae7067258cc28d13fef1a369693e557c2fd9ac172edfaebd1af65",
    "sift_lightglue.pth": "5b52b8d9982d43532dc042606b346bb9594c9f5a4bd6f64362c63866287b4ac0",
    "aliked-n16.pth": "5be8704840ed662d9d8c561bf7279c222092674e7eb05fd0feab94899e9d82f2",
    "aliked_lightglue.pth": "d975e965b105311a6143194852297dff4f02aea5cc2e10cecfed966ca0e22503",
}


def _weight(name):
    path = MODELS / name
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise RuntimeError("2.3本地模型缺失：" + name) from exc
    if digest.hexdigest() != WEIGHT_HASHES[name]:
        raise RuntimeError("2.3本地模型校验失败：" + name)
    return path


def _dependencies():
    vendor = str(VENDOR_DIR)
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    import torch
    torch.set_num_threads(min(4, os.cpu_count() or 1))
    return torch


def _rgb(info):
    from PIL import ImageOps
    from .grouper import _load_image_for_analysis
    with _load_image_for_analysis(info.path, info.companions, prefer_cache=True, file_check_mode=info.file_check_mode) as raw:
        oriented = ImageOps.exif_transpose(raw)
        image = oriented.convert("RGB")
        image.thumbnail((2048, 2048))
        if oriented is not raw:
            oriented.close()
        return image


def feature_file(key):
    return DATA / "local_features" / (key + ".npz")


def sift(info, key, algorithm="sift"):
    path = feature_file(key if algorithm == "sift" else key + "-aliked")
    if path.is_file():
        try:
            with np.load(path, allow_pickle=False) as data:
                if all(k in data for k in ("keypoints", "descriptors", "image_size")):
                    return str(path)
        except (ValueError, OSError):
            pass
    torch = _dependencies()
    from lightglue import SIFT, ALIKED
    if algorithm not in _models:
        if algorithm == "sift":
            _models[algorithm] = SIFT(max_num_keypoints=1024, backend="opencv").eval()
        else:
            class LocalALIKED(ALIKED):
                checkpoint_url = MODELS.resolve().as_uri() + "/{}.pth"
            _weight("aliked-n16.pth")
            previous = torch.hub.get_dir()
            try:
                torch.hub.set_dir(str(DATA / "model_runtime" / "torch"))
                _models[algorithm] = LocalALIKED(max_num_keypoints=1024).eval()
            finally:
                torch.hub.set_dir(previous)
    with _rgb(info) as image:
        image.thumbnail((1024, 1024))
        tensor = torch.from_numpy(np.asarray(image).copy()).permute(2, 0, 1).float() / 255
        with torch.inference_mode():
            features = _models[algorithm].extract(tensor, resize=None)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp.npz")
    np.savez_compressed(temporary, **{k: v.cpu().numpy() for k, v in features.items() if hasattr(v, "numpy")})
    temporary.replace(path)
    return str(path)


def _matcher(algorithm="sift"):
    torch = _dependencies()
    from lightglue import LightGlue
    model_key = "lightglue-" + algorithm
    if model_key not in _models:
        checkpoint = torch.load(_weight(algorithm + "_lightglue.pth"), map_location="cpu", weights_only=True)
        model = LightGlue(features=None, input_dim=128, add_scale_ori=algorithm == "sift")
        for i in range(model.conf.n_layers):
            for old, new in ((f"self_attn.{i}", f"transformers.{i}.self_attn"),
                             (f"cross_attn.{i}", f"transformers.{i}.cross_attn")):
                checkpoint = {k.replace(old, new): v for k, v in checkpoint.items()}
        incompatible = model.load_state_dict(checkpoint, strict=False)
        if set(incompatible.missing_keys) - {"confidence_thresholds"} or incompatible.unexpected_keys:
            raise RuntimeError("LightGlue checkpoint does not match SIFT architecture: " + str(incompatible))
        _models[model_key] = model.eval()  # CPU: predictable memory on 16GB Macs.
    return torch, _models[model_key]


def match(a, b, keys, algorithm="sift"):
    if algorithm not in {"sift", "aliked"}:
        raise ValueError("Unsupported local features")
    torch, model = _matcher(algorithm)
    features = []
    for info, key in zip((a, b), keys):
        with np.load(sift(info, key, algorithm), allow_pickle=False) as saved:
            features.append({k: torch.from_numpy(saved[k].copy()) for k in saved.files})
    if any(f["keypoints"].shape[1] < 4 for f in features):
        return dict(points0=[], points1=[], size0=features[0]["image_size"][0].tolist(),
                    size1=features[1]["image_size"][0].tolist())
    with torch.inference_mode():
        output = model(dict(image0=features[0], image1=features[1]))
    pairs = output["matches"][0].cpu().numpy()
    return dict(points0=features[0]["keypoints"][0][pairs[:, 0]].tolist(),
                points1=features[1]["keypoints"][0][pairs[:, 1]].tolist(),
                size0=features[0]["image_size"][0].tolist(), size1=features[1]["image_size"][0].tolist())


def _fgaesq():
    if "fgaesq" not in _models:
        torch = _dependencies()
        from clip.model import build_model
        from .vendor.fgaesq.model import FGAesQ
        from .vendor.fgaesq.diff_token import DiffToken
        checkpoint = torch.load(_weight("FGAesQ.pt"), map_location="cpu", weights_only=True)
        clip = build_model({k.removeprefix("clip_model."): v for k, v in checkpoint.items()
                            if k.startswith("clip_model.")}).float()
        model = FGAesQ(clip_model=clip)
        model.load_state_dict(checkpoint, strict=True)
        device = "mps" if torch.backends.mps.is_available() else "cpu"
        model = model.to(device).eval()
        processor = DiffToken(clip_model=model.clip_model, patch_selection="similarity")
        _models["fgaesq"] = model, processor, device
    return _models["fgaesq"]


def pick(a, b, pair_id):
    torch = _dependencies()
    model, processor, device = _fgaesq()
    with _rgb(a) as image0, _rgb(b) as image1:
        values = processor.process_similarity_pair(image0, image1, is_train=False, pair_id=pair_id)
    scores = []
    with torch.inference_mode():
        for offset in (0, 3):
            args = [v.unsqueeze(0).to(device) for v in values[offset:offset + 3]]
            scores.append(float(model(*args).item()))
    if len(scores) != 2 or not all(math.isfinite(s) and 1 <= s <= 10 for s in scores):
        raise RuntimeError("FGAesQ returned invalid scores")
    return dict(scores=scores, device=device, protocol=PICK_VERSION)


def execute(operation, payload):
    if operation == "sift_match":
        return match(**payload)
    if operation == "fgaesq_pair":
        return pick(**payload)
    raise ValueError("Unknown local model operation: " + str(operation))
