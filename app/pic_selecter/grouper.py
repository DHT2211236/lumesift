"""扫描文件夹，计算 pHash + 提取 EXIF 摘要，按视觉相似度分组。

分组原则：pHash 汉明距离为主，EXIF 时间为辅助约束（时间近 → 阈值更宽松）。
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from dataclasses import asdict, dataclass, field
from . import file_checks
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional

import imagehash
import numpy as np
from PIL import Image, ImageOps
from pic_selecter.quality import analyze_image
from . import image_io

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass

IMAGE_EXTS = image_io.IMAGE_EXTS
RAW_EXTS = image_io.RAW_EXTS
ALL_INPUT_EXTS = IMAGE_EXTS | RAW_EXTS

# ---------------- 文件类型筛选（前端「文件类型」多选）----------------
# jpg / hif / raw 三档对应绝大多数双拍工作流；PNG/WebP/TIFF 等其余格式
# 不在 UI 里暴露，始终参与处理（避免出现"勾了 JPG 结果 PNG 也没了"的困惑）。
JPG_EXTS = image_io.JPEG_EXTS
HIF_EXTS = {".hif", ".heic", ".heif"}          # 富士 HIF + 通用 HEIF / HEIC
OTHER_IMAGE_EXTS = IMAGE_EXTS - JPG_EXTS - HIF_EXTS
FILE_TYPE_GROUPS: dict[str, set[str]] = {
    "jpg": JPG_EXTS,
    "hif": HIF_EXTS,
    "raw": RAW_EXTS,
}
DEFAULT_FILE_TYPES = ("jpg", "hif", "raw")


def normalize_file_types(file_types) -> tuple[str, ...]:
    """把任意输入收敛成合法子集；空 / 全非法 → 退回默认全选。

    - None / [] → ("jpg", "hif", "raw")
    - "jpg,raw" / ["JPG","raw"] / "jpg raw" → ("jpg", "raw")
    - ["xxx"] → 默认全选（宁可多处理也不静默处理 0 张）
    """
    if not file_types:
        return DEFAULT_FILE_TYPES
    if isinstance(file_types, str):
        file_types = [t for t in re.split(r"[,\s]+", file_types.strip()) if t]
    wanted = {str(t).strip().lower() for t in file_types}
    picked = tuple(t for t in DEFAULT_FILE_TYPES if t in wanted)
    return picked or DEFAULT_FILE_TYPES


def allowed_exts_for(file_types=None) -> set[str]:
    """文件类型列表 → 实际放行的扩展名集合（其余图片格式恒包含）。"""
    exts: set[str] = set(OTHER_IMAGE_EXTS)
    for t in normalize_file_types(file_types):
        exts |= FILE_TYPE_GROUPS[t]
    return exts

# 分析尺寸：所有 AI 模型 / 质量算法吃的最大长边。
# 相机原图 5152×7728 = 40MP → 直接喂 pyiqa CLIP 会 MPS OOM（34 GiB buffer）。
# 2048 长边 ≈ 4.2MP 够所有模型用、对小脸保留检测可能：
#   - DINOv2/NIMA：输入 224×224，自带 resize
#   - InsightFace SCRFD：det_size=640；原图 100px 小脸缩到 2048 仍有 ~40px → 1024 内部 20px →
#     640 内部 ~12-13px；2048 是单脸正常拍摄场景的安全下限
#   - MUSIQ：训练在多尺度（384+），2048 已远超
#   - CLIP-IQA+：CLIP backbone 224×224；pyiqa 自身又会缩到 1024
#   - Laplacian/saliency：质量算法内部进一步降到 768
# 原图磁盘不动；winners/losers 物理搬运用原文件；浏览器显示直接读原图。
ANALYSIS_MAX_SIDE = 2048


def _resize_for_analysis(img: Image.Image) -> Image.Image:
    """统一压缩到 ANALYSIS_MAX_SIDE 长边——所有模型分析吃这个。

    返回 RGB 模式 PIL Image。已经够小 → 直接返回（仍转 RGB 保证下游一致）。
    """
    w, h = img.size
    if max(w, h) <= ANALYSIS_MAX_SIDE:
        return img if img.mode == "RGB" else img.convert("RGB")
    scale = ANALYSIS_MAX_SIDE / max(w, h)
    new_w = max(1, int(w * scale))
    new_h = max(1, int(h * scale))
    return img.convert("RGB").resize((new_w, new_h), Image.LANCZOS)


# 阈值：时间间隔近时（同一拍摄场景），允许更大的视觉差异
THRESHOLD_NEAR = 10   # 同场景内 (<= 5 分钟)
THRESHOLD_FAR = 6     # 跨场景 (> 5 分钟)
NEAR_SECONDS = 300    # 5 分钟


class CancelledError(Exception):
    """compute_infos 被外部取消时抛出。"""


def _memory_workers():
    try:
        import psutil
        available = psutil.virtual_memory().available
        # Budget ~512 MiB per simultaneous full-resolution decode, retaining 2 GiB for the UI/models.
        return max(1, min(8, int((available - 2 * 2**30) / (512 * 2**20))))
    except Exception:
        return 1


@dataclass
class ImageInfo:
    path: str                               # primary 文件路径（可能是 RAW 或普通图片）
    phash: str                              # 64 位 hex
    timestamp: Optional[float] = None       # unix 秒；naive datetime → ts，仅用于秒差比较
    size: int = 0
    mtime: float = 0.0
    exif_summary: Optional[dict] = None     # 展示用 EXIF 摘要
    quality: Optional[dict] = None          # 技术质量评分与初筛信号
    # 同 stem 同目录的伴随文件（与 primary 一起搬运，不单独参与分析）
    # 例如 primary = IMG_001.CR2，companions = ["IMG_001.JPG"]
    companions: list[str] = field(default_factory=list)
    file_check_mode: str = "content"
    companions_verified: bool = False       # RAW 与预览图已通过视觉指纹核验
    # ---- 视觉模型产物（专家模式 / vision.py 生成）----
    dinov2: Optional[Any] = None            # 384 维 float32 np.ndarray，L2 归一
    aesthetic_score: Optional[float] = None # 1-10 美学分（NIMA）
    musiq_score: Optional[float] = None     # 0-100 技术质量（pyiqa MUSIQ）
    clipiqa_score: Optional[float] = None   # 0-1 LAION 美学（pyiqa CLIP-IQA+）
    face_embeddings: Optional[list] = None  # [512 维 np.ndarray, ...]，InsightFace ArcFace
    # ---- 土豪模式（tycoon）专属 ----
    llm_verdict: Optional[str] = None       # "pass" | "reject"
    llm_reason: Optional[str] = None        # 一句中文短理由
    # ---- 极速模式签名（fast_clustering 消费）----
    dhash: Optional[str] = None             # 64 位 hex
    whash: Optional[str] = None             # 64 位 hex
    ahash: Optional[str] = None             # 64 位 hex
    color_hist: Optional[Any] = None        # 144 维 float32（HSV 3×3 块 × 16 bins）
    orb_descs: Optional[Any] = None         # (N, 32) uint8 ORB 描述子
    orb_kps: Optional[Any] = None           # (N, 2) float32 关键点坐标

    def __post_init__(self):
        # JSON caches store arrays as lists; OpenCV requires their original dtypes.
        for name, dtype in (("dinov2", np.float32), ("color_hist", np.float32),
                            ("orb_descs", np.uint8), ("orb_kps", np.float32)):
            value = getattr(self, name)
            if value is not None:
                setattr(self, name, np.asarray(value, dtype=dtype))
        if self.face_embeddings is not None:
            self.face_embeddings = [np.asarray(v, dtype=np.float32) for v in self.face_embeddings]


# ---------------- EXIF ----------------

def _parse_exif_datetime(dt_str: str, subsec: str = "0") -> Optional[datetime]:
    if not dt_str:
        return None
    try:
        dt = datetime.strptime(dt_str.strip(), "%Y:%m:%d %H:%M:%S")
    except (ValueError, AttributeError):
        return None
    try:
        frac = float("0." + str(subsec).strip())
    except ValueError:
        frac = 0.0
    return dt.replace(microsecond=int(frac * 1_000_000))


def _read_exif_datetime(img: Image.Image) -> Optional[datetime]:
    """优先 DateTimeOriginal + SubSecTimeOriginal。返回 naive datetime。"""
    try:
        exif = img.getexif()
        if not exif:
            return None
        ifd = exif.get_ifd(0x8769) if 0x8769 in exif else {}
        dt_str = ifd.get(0x9003) or exif.get(0x9003) or exif.get(306)
        subsec = ifd.get(0x9291) or exif.get(0x9291) or "0"
        return _parse_exif_datetime(str(dt_str) if dt_str else "", subsec)
    except Exception:
        return None


def _format_shutter(exposure: float) -> str:
    if exposure <= 0:
        return ""
    if exposure >= 1:
        return f"{exposure:g}s"
    denom = round(1.0 / exposure)
    return f"1/{denom}s"


def extract_exif_summary(img: Image.Image, file_size: int) -> dict:
    """提取展示用的 EXIF 摘要。所有字段缺失时返回最小集（width/height/file_size）。"""
    out: dict = {
        "width": img.info.get("source_size", img.size)[0],
        "height": img.info.get("source_size", img.size)[1],
        "file_size": file_size,
    }
    try:
        exif = img.getexif()
    except Exception:
        return out
    if not exif:
        return out

    ifd = exif.get_ifd(0x8769) if 0x8769 in exif else {}
    ifd = {**dict(exif), **ifd}

    def _to_float(val):
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    make = str(exif.get(0x010F) or "").strip()
    model = str(exif.get(0x0110) or "").strip()
    if model and make and model.lower().startswith(make.lower()):
        camera = model
    elif make and model:
        camera = f"{make} {model}"
    else:
        camera = make or model or None
    if camera:
        out["camera"] = camera

    lens = ifd.get(0xA434) or ifd.get(0xFDEA)
    if lens:
        s = str(lens).strip()
        if s:
            out["lens"] = s

    aperture = _to_float(ifd.get(0x829D))
    if aperture:
        out["aperture"] = f"f/{aperture:g}"

    exposure = _to_float(ifd.get(0x829A))
    if exposure:
        out["shutter"] = _format_shutter(exposure)

    iso = ifd.get(0x8827)
    if isinstance(iso, (list, tuple)):
        iso = iso[0] if iso else None
    if iso:
        out["iso"] = str(iso)

    fl = _to_float(ifd.get(0x920A))
    if fl:
        out["focal_length"] = f"{fl:g}mm"

    dt = _read_exif_datetime(img)
    if dt:
        out["datetime"] = dt.isoformat()

    return out


# ---------------- 极速模式辅助：HSV 直方图 + ORB ----------------
# cv2 是极速模式硬依赖；缺失就让本模块导入失败、整次任务挂掉（不静默降级）。
# 但极速模式跑的时候不强制 import cv2，专家模式不需要；只有 _compute_*
# 函数会用到时才会触发顶层 import。这里把 import 提到顶部，使能缺失
# 不会等到"每张图都失败"才暴露。

def _ensure_cv2():
    """fast 模式硬依赖检查；缺失抛 ImportError 让上游 _run_job 接住报错。"""
    import cv2  # noqa: F401
    return cv2


def _compute_color_hist(img_t: Image.Image) -> Optional[np.ndarray]:
    """HSV 3×3 分块直方图（每块 H/S/V 各 16 bins，拼成 144 维）。L2 归一。

    cv2 缺失 → ImportError 透传（启动期已 prewarm 过，正常情况不会到这里）。
    图过小或退化 → 返回 None（数据不足，由 fast_clustering 的 _color_sim 接住）。
    """
    cv2 = _ensure_cv2()
    rgb = np.asarray(img_t.convert("RGB"))
    h, w = rgb.shape[:2]
    if h < 16 or w < 16:
        return None
    if max(h, w) > 384:
        scale = 384.0 / max(h, w)
        rgb = cv2.resize(rgb, (max(1, int(w * scale)), max(1, int(h * scale))),
                         interpolation=cv2.INTER_AREA)
        h, w = rgb.shape[:2]
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    feats: list[np.ndarray] = []
    ys = [0, h // 3, 2 * h // 3, h]
    xs = [0, w // 3, 2 * w // 3, w]
    for i in range(3):
        for j in range(3):
            block = hsv[ys[i]:ys[i + 1], xs[j]:xs[j + 1]]
            hist_h = cv2.calcHist([block], [0], None, [16], [0, 180]).flatten()
            hist_s = cv2.calcHist([block], [1], None, [16], [0, 256]).flatten()
            hist_v = cv2.calcHist([block], [2], None, [16], [0, 256]).flatten()
            for arr in (hist_h, hist_s, hist_v):
                s = arr.sum()
                if s > 0:
                    arr /= s
            feats.extend([hist_h, hist_s, hist_v])
    vec = np.concatenate(feats).astype(np.float32)
    n = float(np.linalg.norm(vec))
    if n < 1e-8:
        return None
    return vec / n


def _compute_orb(img_t: Image.Image, nfeatures: int = 500):
    """提取 ORB 关键点 + 描述子。返回 (descs (N,32) uint8, kps (N,2) float32) 或 (None, None)。

    cv2 缺失 → ImportError 透传。图过小 / 找不到足够关键点 → 返回 (None, None)
    （数据不足）。
    """
    cv2 = _ensure_cv2()
    gray = np.asarray(img_t.convert("L"))
    h, w = gray.shape[:2]
    if h < 32 or w < 32:
        return None, None
    if max(h, w) > 800:
        scale = 800.0 / max(h, w)
        gray = cv2.resize(gray, (max(1, int(w * scale)), max(1, int(h * scale))),
                          interpolation=cv2.INTER_AREA)
    orb = cv2.ORB_create(nfeatures=nfeatures)
    kps, descs = orb.detectAndCompute(gray, None)
    if descs is None or len(descs) < 8:
        return None, None
    kps_arr = np.array([[k.pt[0], k.pt[1]] for k in kps], dtype=np.float32)
    return descs.astype(np.uint8), kps_arr


# ---------------- 单文件处理 ----------------

# IMAGE_EXTS 内的优先级：用作 RAW companion 时按这个顺序挑分析源
_COMPANION_PRIORITY = [".jpg", ".jpeg", ".hif", ".heic", ".heif",
                       ".tif", ".tiff", ".png", ".webp", ".bmp"]


def _same_photo_preview(raw_path: str, preview_path: str) -> bool:
    """用缩略图感知哈希确认同名 RAW 与预览图确实是同一张。"""
    try:
        names = sorted((str(raw_path), str(preview_path)))
        stats = [os.stat(p) for p in names]
        stamps = tuple((st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino) for st in stats)
        return _compare_preview(*names, stamps)
    except InterruptedError:
        raise
    except OSError:
        return False


@lru_cache(maxsize=1024)
def _compare_preview(raw_path, preview_path, stamps):
    try:
        with image_io.open_image(preview_path, max_side=384) as preview:
            preview_hash = imagehash.phash(ImageOps.exif_transpose(preview).convert("RGB"))
        with image_io.open_image(raw_path, max_side=384) as raw_img:
            raw_hash = imagehash.phash(ImageOps.exif_transpose(raw_img).convert("RGB"))
        return (preview_hash - raw_hash) <= 12
    except InterruptedError:
        # Cancellation is not evidence of a different photo, and must never enter the LRU.
        raise
    except Exception:
        return False


def _verified_companions(path: str, companions: list[str]) -> tuple[list[str], bool]:
    """只把通过视觉核验的 RAW+JPG/HIF 关系交给后续流程。"""
    if file_checks.mode() == "filename":
        return (companions, False) if file_checks.filename_pair([path, *companions]) else ([], False)
    if Path(path).suffix.lower() not in RAW_EXTS:
        return companions, False
    previews = [c for c in companions if Path(c).suffix.lower() in IMAGE_EXTS]
    if not previews:
        return companions, False
    verified = any(_same_photo_preview(path, c) for c in previews)
    return (companions if verified else [], verified)


def _load_image_for_analysis(path: str, companions: list[str], *, prefer_cache=True, file_check_mode=None) -> Image.Image:
    """优先使用有效缓存；统一解码已核验的成片、RAW预览或完整RAW。"""
    if prefer_cache:
        from . import photo_cache
        cached = photo_cache.image(path, companions, file_check_mode=file_check_mode)
        if cached is not None:
            return cached
    return image_io.open_image(path, max_side=ANALYSIS_MAX_SIDE, companions=companions, file_check_mode=file_check_mode)


def _process_one(path: str, strength: str = "standard",
                 face_aware: bool = True,
                 engine: str = "expert",
                 llm_model: Optional[str] = None,
                 companions: Optional[list[str]] = None,
                 file_check_mode: str = "content",
                 ) -> tuple[Optional[ImageInfo], Optional[str]]:
    """返回 (info, error_reason)。失败时 info=None。

    engine="expert"：DINOv2 + NIMA/MUSIQ/CLIP-IQA+ 美学 + InsightFace 人脸 + 本地拒片。
    engine="fast"：零模型路径，多 hash + HSV 直方图 + ORB + fast_quality。
    engine="tycoon"：DINOv2 + InsightFace（分组用）+ LLM 视觉判定（拒片用），
      llm_model 必须传入——从 list_models() 用户选定的 ID。

    path 是 primary 文件路径（RAW 或普通图片）。companions 是同 stem 同目录的
    其它文件（RAW 时优先用其中的 JPG 做分析；任何情况下搬运时一起搬）。
    """
    file_checks.bind(file_check_mode)
    companions = companions or []
    companions, companions_verified = _verified_companions(path, companions)
    if file_check_mode == "content" and Path(path).suffix.lower() in IMAGE_EXTS:
        raw_companions = [c for c in companions if Path(c).suffix.lower() in RAW_EXTS]
        if raw_companions:
            verified_preview = any(_same_photo_preview(raw, path) for raw in raw_companions)
            companions = companions if verified_preview else [c for c in companions if c not in raw_companions]
            companions_verified = verified_preview
    try:
        st = os.stat(path)
    except OSError as e:
        return None, f"stat 失败: {e}"
    img = None
    try:
        try:
            img = _load_image_for_analysis(path, companions, prefer_cache=engine == "tycoon")
        except Exception as e:
            return None, f"加载失败: {type(e).__name__}: {e}"
        # EXIF 必须从原图读（含 width/height）
        ts_dt = _read_exif_datetime(img)
        exif_sum = extract_exif_summary(img, st.st_size)
        if img.info.get('source_size'):
            exif_sum.update(zip(('width', 'height'), img.info['source_size']))
        if engine == "tycoon":
            from . import photo_cache
            if photo_cache.lookup(path, companions):
                metadata = photo_cache.source_metadata(path, companions)
                ts_dt = datetime.fromtimestamp(metadata["timestamp"]) if metadata["timestamp"] is not None else None
                exif_sum = metadata["exif_summary"]
        # 应用 EXIF 旋转，然后**一次性压到分析尺寸**，下游所有模型/算法共用：
        # 原图 5152×7728 直接喂 pyiqa/CLIP 会 MPS OOM；统一压一次最干净。
        img_t = _resize_for_analysis(ImageOps.exif_transpose(img))
        ph = imagehash.phash(img_t, hash_size=8)

        if engine == "fast":
            from pic_selecter.fast_quality import analyze_image_fast
            quality_info = analyze_image_fast(img_t, st.st_size, strength=strength)
            # 多 hash 签名 —— 四个 hash 都是必须的，任一失败让这张图归 skipped
            dh = str(imagehash.dhash(img_t, hash_size=8))
            wh = str(imagehash.whash(img_t, hash_size=8))
            ah = str(imagehash.average_hash(img_t, hash_size=8))
            # HSV 直方图 + ORB 描述子：cv2 在模块顶部已 import；图本身退化
            # （太小 / ORB 找不到关键点）会返回 None，由上层接住跳过该信号——
            # 这是"数据不足"，不是"能力降级"。
            color_hist = _compute_color_hist(img_t)
            orb_descs, orb_kps = _compute_orb(img_t)

            ts_unix = ts_dt.timestamp() if ts_dt else None
            return ImageInfo(
                file_check_mode=file_check_mode,
                path=path,
                companions=list(companions),
                companions_verified=companions_verified,
                phash=str(ph),
                timestamp=ts_unix,
                size=st.st_size,
                mtime=st.st_mtime,
                exif_summary=exif_sum,
                quality=quality_info.to_dict(),
                # 视觉模型字段在 fast 模式恒为 None（清晰区分模式）
                dhash=dh,
                whash=wh,
                ahash=ah,
                color_hist=color_hist,
                orb_descs=orb_descs,
                orb_kps=orb_kps,
            ), None

        if engine == "tycoon":
            # 土豪模式 v2：扫描阶段保持轻量——只算 phash + 基础技术指标，
            # 不再逐张跑 DINOv2/InsightFace/LLM（那是旧的逐张初筛流程）。
            # 新流程在扫描后由 tycoon_pipeline 统一做：
            #   ① 256px 小图 3×3 网格 → LLM 分组 + 组内选最佳
            #   ② 512px 逐张量化评分（胜者+独照）→ 0-4 星
            # 100 张照片的扫描不再被重模型/逐张 LLM 拖慢，LLM 调用集中可控。
            from pic_selecter.quality import analyze_basic
            quality_info = analyze_basic(img_t, st.st_size)
            ts_unix = ts_dt.timestamp() if ts_dt else None
            return ImageInfo(
                file_check_mode=file_check_mode,
                path=path,
                companions=list(companions),
                companions_verified=companions_verified,
                phash=str(ph),
                timestamp=ts_unix,
                size=st.st_size,
                mtime=st.st_mtime,
                exif_summary=exif_sum,
                quality=quality_info.to_dict(),
                # 视觉模型 / LLM 字段在扫描阶段恒为 None（pipeline 阶段才产出）
                llm_verdict=None,
                llm_reason=None,
            ), None

        # ---- expert 分支 ----
        import logging as _logging
        _log = _logging.getLogger("pic_selecter")
        from pic_selecter import vision
        dinov2_vec = vision.extract_dinov2(img_t)
        aesthetic = vision.extract_aesthetic_score(img_t)
        musiq = vision.extract_musiq_score(img_t)
        clipiqa = vision.extract_clipiqa_score(img_t)
        face_data = vision.extract_faces(img_t)
        face_embs = [f["embedding"] for f in face_data]

        quality_info = analyze_image(
            img_t, st.st_size, strength=strength,
            face_aware=face_aware, face_data=face_data,
            aesthetic_score=aesthetic,
            musiq_score=musiq,
            clipiqa_score=clipiqa,
        )

        _log.debug(
            f"[expert] {Path(path).name}: "
            f"dinov2={'OK' if dinov2_vec is not None else 'FAIL'} "
            f"nima={aesthetic:.2f} musiq={musiq:.1f} clipiqa={clipiqa:.3f} "
            f"faces={len(face_embs)} "
            f"quality={quality_info.quality_score:.1f} "
            f"reject={quality_info.auto_reject}({quality_info.reject_reason})"
        )

        ts_unix = ts_dt.timestamp() if ts_dt else None
        return ImageInfo(
                file_check_mode=file_check_mode,
            path=path,
            companions=list(companions),
            companions_verified=companions_verified,
            phash=str(ph),
            timestamp=ts_unix,
            size=st.st_size,
            mtime=st.st_mtime,
            exif_summary=exif_sum,
            quality=quality_info.to_dict(),
            dinov2=dinov2_vec,
            aesthetic_score=aesthetic,
            musiq_score=musiq,
            clipiqa_score=clipiqa,
            face_embeddings=face_embs,
        ), None
    except Exception as e:
        return None, f"解码失败: {type(e).__name__}: {e}"
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass


def _preview_pick(non_raws: list[str]) -> str:
    """在「RAW + JPG/HIF」同名组里挑上擂台的那张（JPEG 优先，其次 HEIF/HIF）。"""
    def rank(p: str) -> int:
        try:
            return _COMPANION_PRIORITY.index(Path(p).suffix.lower())
        except ValueError:
            return len(_COMPANION_PRIORITY)
    return min(sorted(non_raws), key=rank)


def scan_folder(folder: str, file_types=None,
                prefer_preview: bool = False,
                recursive: bool = True, *, errors=None, cancel_check=None, on_progress=None,
                verify_companions: bool = True, file_check_mode=None) -> list[tuple[str, list[str]]]:
    """递归扫描受支持的文件，按 (目录, stem) 配对。

    返回 [(primary_path, companions), ...]：
    - 同 stem 同目录的所有文件视为一组
    - RAW 与 HIF/HEIF 同名时始终只分析 HIF/HEIF，RAW 作为 companion
    - 其它配对默认把 RAW 当 primary（按 RAW_EXTS 字典序）
    - prefer_preview=True 且该组同时有 RAW 与 JPG/HIF 时：改用 JPG/HIF 当
      primary，RAW 降级为 companion。这样擂台上显示的是可直接渲染的成片
      （更快、所见即所得），而 RAW 仍作为伴随文件一起搬运 / 一起打星。
    - 没有 RAW 的组：按 IMAGE_EXTS 字典序取第一个作 primary
    - 单个文件的组：companions 为空

    file_types 为 ("jpg", "hif", "raw") 的子集；None / 空 → 全放行。
    recursive=False 时仅扫描根目录；默认递归扫描可见子目录。

    决策时只分析 primary 一个文件（RAW primary 会通过 _load_image_for_analysis
    用 companion JPG 或 RAW 内嵌预览来加载）。搬运时 primary 和所有 companions
    一起搬到相同目标目录、共享 stem。
    """
    policy = file_checks.current(file_check_mode)
    p = Path(folder)
    allowed = allowed_exts_for(file_types)
    # 按 (parent_dir, stem.lower()) 聚合候选文件
    groups: dict[tuple[str, str], list[str]] = {}
    def failed(exc):
        if errors is None:
            raise exc
        errors.append(dict(path=str(exc.filename or p), error=str(exc)))
    from . import archive_paths
    exclusions = archive_paths.excluded_roots(p)
    for root, dirs, names in os.walk(p, onerror=failed):
        if cancel_check and cancel_check():
            raise CancelledError()
        if not recursive and Path(root) != p:
            dirs[:] = []
            continue
        # 剪枝：隐藏目录（如 .Trashes / .Spotlight-V100 / .hidden_dir）不往下走，
        # 否则里面躺着的照片照样会被扫进来，跟隐藏文件过滤口径不一致。
        archive_paths.prune(dirs, root, exclusions)
        if any(Path(root).resolve().is_relative_to(ex) for ex in exclusions):
            dirs[:] = []
            continue
        for index, n in enumerate(names):
            if index % 256 == 0 and cancel_check and cancel_check():
                raise CancelledError()
            # 隐藏文件一律跳过——重点是 macOS 在外接卷上生成的 AppleDouble
            # 伴生文件 `._xxx.HIF`：Finder 看不见，但一被扫进来就"解码失败"。
            if n.startswith("."):
                continue
            suffix = Path(n).suffix.lower()
            if suffix not in allowed:
                continue
            full = str(Path(root) / n)
            key = (root, Path(n).stem.lower())
            groups.setdefault(key, []).append(full)

    result: list[tuple[str, list[str]]] = []
    for index, files in enumerate(groups.values()):
        if on_progress:
            on_progress(index, len(groups))
        if cancel_check and cancel_check():
            raise CancelledError()
        files.sort()  # 稳定顺序
        if policy == "filename" and not file_checks.filename_pair(files):
            result.extend((f, []) for f in files)
            continue
        raws = [f for f in files if Path(f).suffix.lower() in RAW_EXTS]
        non_raws = [f for f in files if Path(f).suffix.lower() in IMAGE_EXTS]
        hifs = [f for f in non_raws if Path(f).suffix.lower() in {".hif", ".heif", ".heic"}]
        if not raws:
            # 不可能两个都空（groups 至少有一个元素）
            result.extend((f, []) for f in non_raws)
            continue
        elif not non_raws:
            primary = raws[0]
            companions = raws[1:]
        elif hifs:
            primary = hifs[0]
            companions = [f for f in files if f != primary]
        elif prefer_preview:
            # RAW + JPG/HIF 双拍：让 JPG/HIF 上擂台，RAW 变伴随文件
            primary = _preview_pick(non_raws)
            companions = [f for f in files if f != primary]
        else:
            primary = raws[0]
            companions = raws[1:] + non_raws
        if verify_companions:
            result.extend(verify_pair(primary, companions, cancel_check=cancel_check, file_check_mode=policy))
        else:
            # Candidates only: these companions must not reach rating/archive before verification.
            result.append((primary, companions))
    if on_progress:
        on_progress(len(groups), len(groups))
    result.sort(key=lambda t: t[0])
    return result


def verify_pair(primary, companions, *, cancel_check=None, file_check_mode=None):
    """Verify one frozen candidate group without rescanning its directory."""
    if file_checks.current(file_check_mode) == "filename":
        paths = [primary, *companions]
        return [(primary, list(companions))] if file_checks.filename_pair(paths) else sorted((p, []) for p in paths)
    result, verified = [], []
    for companion in companions:
        if cancel_check and cancel_check():
            raise CancelledError()
        first, second = primary, companion
        if Path(companion).suffix.lower() in RAW_EXTS and Path(primary).suffix.lower() in IMAGE_EXTS:
            first, second = companion, primary
        try:
            same = image_io.with_cancellation(cancel_check, _same_photo_preview, first, second)
        except InterruptedError:
            if cancel_check and cancel_check():
                raise CancelledError() from None
            raise
        if cancel_check and cancel_check():
            raise CancelledError()
        if same:
            verified.append(companion)
        else:
            result.append((companion, []))
    result.append((primary, verified))
    return sorted(result, key=lambda item: item[0])


# ---------------- 计算入口 ----------------

def _default_expert_workers() -> int:
    """CUDA 环境下允许少量并发，让 CPU 前处理与 GPU 推理重叠。"""
    forced = os.getenv("PIC_SELECTER_EXPERT_WORKERS")
    if forced:
        try:
            return max(1, min(int(forced), 8))
        except ValueError:
            pass
    try:
        from pic_selecter import vision
        dev_type = vision._device_type()
    except Exception:
        dev_type = "cpu"
    # MPS / CPU 仍保持单线程，避免历史上的稳定性问题。
    if dev_type != "cuda":
        return 1
    return min(4, max(2, os.cpu_count() or 2))


INFOS_CACHE_SCHEMA = 3  # 旧扫描缓存可能把预览JPEG的空EXIF当作原片元数据。


def _load_infos_cache(path: Optional[str], engine: str, strength: str,
                      face_aware: bool) -> dict:
    """读取本地分析缓存；参数或 schema 不匹配时整体忽略。"""
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if (data.get("schema") != INFOS_CACHE_SCHEMA
                or data.get("engine") != engine
                or data.get("strength") != strength
                or bool(data.get("face_aware")) != bool(face_aware)):
            return {}
        files = data.get("files")
        return files if isinstance(files, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_infos_cache(path: Optional[str], engine: str, strength: str,
                      face_aware: bool, infos: list["ImageInfo"]) -> None:
    """把 tycoon 扫描结果按 path 落盘，供下次启动跳过重复分析。"""
    if not path:
        return
    try:
        files = {}
        for info in infos:
            try:
                stat = os.stat(info.path)
            except OSError:
                from . import photo_cache
                cached = photo_cache.lookup(info.path, info.companions)
                if not cached:
                    continue
                stat = photo_cache.stat(info.path)
            files[info.path] = {
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "companions": [dict(path=p, size=os.stat(p).st_size, mtime_ns=os.stat(p).st_mtime_ns)
                               for p in info.companions if os.path.isfile(p)],
                "info": asdict(info),
            }
        payload = {
            "schema": INFOS_CACHE_SCHEMA,
            "engine": engine,
            "strength": strength,
            "face_aware": bool(face_aware),
            "updated_at": datetime.now().timestamp(),
            "files": files,
        }
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        with open(temp, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"), default=lambda v:v.tolist())
        os.replace(temp, target)
    except (OSError, TypeError, ValueError):
        pass


def compute_infos(
    folder: str,
    workers: Optional[int] = None,
    progress: Optional[Callable[[int, int, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    strength: str = "standard",
    face_aware: bool = True,
    event_cb: Optional[Callable[[str, str, Optional["ImageInfo"], Optional[str]], None]] = None,
    engine: str = "expert",
    llm_model: Optional[str] = None,
    file_types=None,
    prefer_preview: bool = False,
    recursive: bool = True,
    cache_path: Optional[str] = None,
    file_pairs: Optional[list] = None,
    saved_infos: Optional[dict] = None,
    file_check_mode=None,
) -> tuple[list[ImageInfo], list[tuple[str, str]]]:
    """读取每张图片的 pHash + 时间戳 + EXIF 摘要，加上 engine 对应的额外签名。

    engine="fast"：算 dHash/wHash/aHash + HSV 直方图 + ORB 描述子 + fast_quality
    engine="expert"：算 DINOv2 + NIMA/MUSIQ/CLIP-IQA+ 美学 + InsightFace 人脸 + quality
    engine="tycoon"：算 DINOv2 + InsightFace（分组用）+ LLM 视觉判定（拒片用）。
      llm_model 必填，由前端通过 list_models() 取并由用户选定。

    file_types：("jpg","hif","raw") 的子集，决定扫描放行哪些格式；None → 全放行。
    prefer_preview：RAW+JPG/HIF 同名组里用 JPG/HIF 当 primary（RAW 仍为伴随文件）。

    返回 (info_list, skipped_list)，skipped_list 元素为 (path, reason)。
    """
    import logging
    log = logging.getLogger("pic_selecter")
    policy = file_checks.current(file_check_mode)
    picked_types = normalize_file_types(file_types)
    pairs = file_pairs if file_pairs is not None else scan_folder(folder, file_types=picked_types,
                        prefer_preview=prefer_preview,
                        recursive=recursive, file_check_mode=policy)
    companions_by_primary: dict[str, list[str]] = {p: c for p, c in pairs}
    files = [p for p, _ in pairs]
    raw_count = sum(1 for p in files if Path(p).suffix.lower() in RAW_EXTS)
    companion_count = sum(len(c) for c in companions_by_primary.values())
    log.info(
        f"[{engine}] scan_folder: 发现 {len(files)} 张 primary"
        f"（其中 RAW {raw_count} 张；伴随文件 {companion_count} 个）"
        f"｜筛选: {'+'.join(picked_types) if picked_types else '无'}"
        f"{'｜RAW+JPG/HIF 取成片' if prefer_preview else ''}"
    )

    # ---- 启动期能力级检查：RAW 没 companion 必须能 import rawpy ----
    # 不静默降级：rawpy 缺失时让整任务挂，而不是把每张 RAW 默默 skip——
    # 后者会让用户对着"50 张照片只剩 10 张能处理"困惑半天。
    raw_without_jpg_companion = [
        p for p, comps in pairs
        if Path(p).suffix.lower() in RAW_EXTS
        and not any(Path(c).suffix.lower() in IMAGE_EXTS for c in comps)
    ]
    if raw_without_jpg_companion:
        try:
            import rawpy  # noqa: F401
        except ImportError as e:
            raise RuntimeError(
                f"发现 {len(raw_without_jpg_companion)} 个 RAW 文件没有同名 JPG，"
                f"必须安装 rawpy 才能处理：pip install 'rawpy>=0.18'。"
                f"（例：{Path(raw_without_jpg_companion[0]).name}）"
            ) from e
    needed: list[str] = []
    fresh: dict[str, ImageInfo] = {}
    skipped: list[tuple[str, str]] = []
    cache = _load_infos_cache(cache_path, engine, strength, face_aware)
    if saved_infos:
        cache = {**saved_infos, **cache}
    cache = {p: record for p, record in cache.items()
             if (record.get("info") or {}).get("file_check_mode", "content") == policy}
    cached_count = 0
    for f in files:
        try:
            stat = os.stat(f)
        except OSError as e:
            from . import photo_cache
            preview = photo_cache.lookup(f, companions_by_primary.get(f, []), file_check_mode=policy)
            record = (cache.get(f) or {}) if cache else {}
            saved_info = (preview or {}).get("info") or record.get("info")
            if preview and isinstance(saved_info, dict):
                try:
                    fresh[f] = ImageInfo(**saved_info)
                    cached_count += 1
                    continue
                except (TypeError, ValueError):
                    pass
            skipped.append((f, str(e)))
            continue
        record = cache.get(f) if cache else None
        companions_valid = False
        if record:
            try:
                signatures = [dict(path=p, size=os.stat(p).st_size, mtime_ns=os.stat(p).st_mtime_ns)
                              for p in companions_by_primary.get(f, []) if os.path.isfile(p)]
                companions_valid = record.get("companions", []) == signatures
            except OSError:
                pass
        if (record and record.get("size") == stat.st_size
                and record.get("mtime_ns") == stat.st_mtime_ns and companions_valid):
            try:
                info = ImageInfo(**record["info"])
                info.path = f
                info.size = stat.st_size
                info.mtime = stat.st_mtime
                info.companions = list(companions_by_primary.get(f, []))
                fresh[f] = info
                cached_count += 1
                continue
            except (TypeError, KeyError, ValueError):
                pass
        needed.append(f)

    total = len(files)
    done = cached_count
    if cached_count and progress:
        progress(cached_count, total, f"已复用 {cached_count} 张本地分析")

    def _check_cancel():
        if cancel_check and cancel_check():
            raise CancelledError()

    if needed:
        # 工作线程数：
        # - expert：CUDA 下给少量并发把 GPU 喂起来；MPS / CPU 仍保守单线程
        # - tycoon：用 ARK_MAX_WORKERS（默认 20）作为 ThreadPool 上限；
        #          实际并发由 llm_judge._LIMITER 自适应控制（起 10、触发限流减半）
        # - fast：纯 CPU + numpy/cv2，开 8 线程没问题
        if workers is None:
            if engine == "expert":
                workers = _default_expert_workers()
            elif engine == "tycoon":
                from pic_selecter.llm_runtime import worker_ceiling
                workers = worker_ceiling()
            else:
                workers = min(8, max(2, (os.cpu_count() or 4)))
        # 大批量任务限制同时在内存中的 future 数量，避免低配机一次排队数千张。
        workers = max(1, min(workers, _memory_workers()))
        max_in_flight = max(1, min(len(needed), workers * 2))
        ex = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = {}
            submit_iter = iter(needed)
            for _ in range(max_in_flight):
                try:
                    f = next(submit_iter)
                except StopIteration:
                    break
                futures[ex.submit(
                    image_io.with_cancellation, cancel_check, _process_one, f, strength, face_aware, engine, llm_model,
                    companions_by_primary.get(f, []), policy,
                )] = f
            # A6 修复：区分"能力级异常"（让整任务挂）和"图级异常"（这张 skip）
            # 能力级 = LLM 不可用 / vision 模型崩 / torch OOM / cv2 contrib 缺 ——
            # 这些通常意味着所有后续图都会同样失败，500 张图静默 skip 是最糟的体验。
            from concurrent.futures import CancelledError as _FutCancelled
            _capability_excs: tuple = ()
            try:
                from pic_selecter import llm_judge
                _capability_excs += (llm_judge.LLMJudgeError,)
            except Exception:
                pass
            try:
                from pic_selecter import vision as _vision_mod
                _capability_excs += (_vision_mod.VisionUnavailable,)
            except Exception:
                pass
            # torch OOM 名称随版本不同，按字符串识别更稳
            def _is_fatal_capability(exc: BaseException) -> bool:
                if _capability_excs and isinstance(exc, _capability_excs):
                    return True
                name = type(exc).__name__
                if name in {"OutOfMemoryError", "CUDAError"}:
                    return True
                msg = str(exc).lower()
                # ONNX/MPS 崩溃的特征字符串
                return any(k in msg for k in (
                    "out of memory", "cuda error", "mps backend out of memory",
                    "onnxruntime", "could not load library",
                ))

            while futures:
                _check_cancel()
                completed, _ = wait(tuple(futures), timeout=.2, return_when=FIRST_COMPLETED)
                for fut in completed:
                    _check_cancel()
                    f = futures.pop(fut)
                    info = None
                    reason: Optional[str] = None
                    try:
                        result = fut.result()
                        if isinstance(result, tuple):
                            info, reason = result
                        else:
                            info = result
                    except _FutCancelled:
                        raise CancelledError()
                    except Exception as e:
                        if _is_fatal_capability(e):
                            log.error(
                                f"[{engine}] worker 遇到能力级异常，整任务终止："
                                f"{type(e).__name__}: {e}"
                            )
                            raise
                        reason = f"worker error: {type(e).__name__}: {e}"
                    done += 1
                    if info:
                        fresh[info.path] = info
                    else:
                        skipped.append((f, reason or "未知原因"))
                    if progress:
                        progress(done, total, Path(f).name)
                    if event_cb:
                        try:
                            event_cb(Path(f).name, f, info, reason)
                        except Exception:
                            pass
                    try:
                        next_file = next(submit_iter)
                    except StopIteration:
                        continue
                    futures[ex.submit(
                        image_io.with_cancellation, cancel_check, _process_one, next_file, strength, face_aware, engine, llm_model,
                        companions_by_primary.get(next_file, []), policy,
                    )] = next_file
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
            _save_infos_cache(cache_path, engine, strength, face_aware,
                              [fresh[f] for f in files if f in fresh])

    result_list = [fresh[f] for f in files if f in fresh]
    _save_infos_cache(cache_path, engine, strength, face_aware, result_list)

    # ---- 总结日志：让用户在 log.txt 里直接看见各信号实际成功率 ----
    if result_list:
        if engine == "fast":
            n_color = sum(1 for i in result_list if i.color_hist is not None)
            n_orb = sum(1 for i in result_list if i.orb_descs is not None)
            n_whash = sum(1 for i in result_list if i.whash is not None)
            log.info(
                f"[fast] compute_infos 完成：成功 {len(result_list)} / 跳过 {len(skipped)}；"
                f"HSV {n_color} ({n_color * 100 // max(1, len(result_list))}%) · "
                f"ORB {n_orb} ({n_orb * 100 // max(1, len(result_list))}%) · "
                f"wHash {n_whash} ({n_whash * 100 // max(1, len(result_list))}%)"
            )
        else:
            n_dino = sum(1 for i in result_list if i.dinov2 is not None)
            n_aes = sum(1 for i in result_list if i.aesthetic_score is not None)
            n_face = sum(1 for i in result_list if i.face_embeddings)
            total = max(1, len(result_list))
            log.info(
                f"[expert] compute_infos 完成：成功 {len(result_list)} / 跳过 {len(skipped)}；"
                f"DINOv2 {n_dino} ({n_dino * 100 // total}%) · "
                f"NIMA {n_aes} ({n_aes * 100 // total}%) · "
                f"有脸 {n_face} ({n_face * 100 // total}%)"
            )
    return result_list, skipped


# ---------------- 分组分发 ----------------

def group_infos(
    infos: list[ImageInfo],
    threshold_near: int = THRESHOLD_NEAR,
    threshold_far: int = THRESHOLD_FAR,
    near_seconds: int = NEAR_SECONDS,
    engine: str = "expert",
    strictness=None,
    selection_config=None,
    cancel_check=None,
    progress=None,
) -> list[list[ImageInfo]]:
    """分组分发器。失败直接抛——不再静默回退。

    engine="fast"：fast_clustering.cluster（4 hash + HSV + ORB 几何验证 + 时间硬切段）
    engine="expert" / "tycoon"：clustering.cluster（DINOv2 + 多信号融合）。
      tycoon 在分组维度上和 expert 等价（都靠 DINOv2 + InsightFace），
      区别只在初筛走 LLM 而非本地拒片。
    """
    import logging
    log = logging.getLogger("pic_selecter")
    if not infos:
        return []
    if len(infos) == 1:
        log.info(f"[{engine}] group_infos: 单图直接成组")
        return [[infos[0]]]
    log.info(f"[{engine}] group_infos: 开始聚类 {len(infos)} 张")
    from . import grouping_v23
    if grouping_v23.active(selection_config):
        return grouping_v23.group(infos, strictness or "standard", cancel_check, progress)
    if engine == "fast":
        from pic_selecter import fast_clustering
        idx_groups = fast_clustering.cluster(infos, **({"strictness": strictness} if strictness else {}))
    elif engine in ("expert", "tycoon"):
        from pic_selecter import clustering
        idx_groups = clustering.cluster(infos, **({"strictness": strictness} if strictness else {}))
    else:
        raise ValueError(f"未知 engine: {engine!r}（仅支持 'fast' / 'expert' / 'tycoon'）")
    sizes = sorted((len(g) for g in idx_groups), reverse=True)
    multi = sum(1 for g in idx_groups if len(g) > 1)
    log.info(
        f"[{engine}] group_infos: 输出 {len(idx_groups)} 组（多图组 {multi}，"
        f"前 5 大={sizes[:5]}）"
    )
    return [[infos[i] for i in g] for g in idx_groups]


def progress_printer(done: int, total: int, label: str) -> None:
    bar_len = 30
    frac = done / total if total else 1
    filled = int(bar_len * frac)
    bar = "#" * filled + "-" * (bar_len - filled)
    print(f"\r[{bar}] {done}/{total}  {label[:40]:<40}", end="", flush=True)
    if done == total:
        print()


def build_groups(
    folder: str,
    progress: Callable = progress_printer,
    cancel_check: Optional[Callable[[], bool]] = None,
    threshold_near: int = THRESHOLD_NEAR,
    threshold_far: int = THRESHOLD_FAR,
    near_seconds: int = NEAR_SECONDS,
) -> tuple[list[list[ImageInfo]], list[tuple[str, str]]]:
    infos, skipped = compute_infos(folder, progress=progress, cancel_check=cancel_check)
    groups = group_infos(
        infos,
        threshold_near=threshold_near,
        threshold_far=threshold_far,
        near_seconds=near_seconds,
    )
    return groups, skipped


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法: python grouper.py <folder>")
        sys.exit(1)
    target = sys.argv[1]
    print(f"扫描中: {target}")
    groups, skipped = build_groups(target)
    if skipped:
        print(f"\n跳过 {len(skipped)} 个文件：")
        for p, r in skipped[:10]:
            print(f"  {Path(p).name}: {r}")
        if len(skipped) > 10:
            print(f"  ... 还有 {len(skipped) - 10} 个")
    print(f"\n共 {sum(len(g) for g in groups)} 张照片，分为 {len(groups)} 组")
    multi = [g for g in groups if len(g) > 1]
    print(f"其中有相似关系的组: {len(multi)} 个，单图组: {len(groups) - len(multi)} 个")
    for i, g in enumerate(multi[:10], 1):
        print(f"  组 {i}: {len(g)} 张")
        for info in g[:5]:
            t = datetime.fromtimestamp(info.timestamp).isoformat() if info.timestamp else "无时间"
            print(f"    {Path(info.path).name}  {info.phash}  {t}")
        if len(g) > 5:
            print(f"    ... 还有 {len(g) - 5} 张")
