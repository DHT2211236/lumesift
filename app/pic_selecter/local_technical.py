"""高分辨率技术线索。纹理指标不等于主体识别或准确合焦结论。"""
from __future__ import annotations

import numpy as np
from PIL import ImageOps

VERSION = "highres-proxy-v2"


def analyze(image):
    import cv2
    image = ImageOps.exif_transpose(image).convert("RGB")
    source_size = list(image.size)
    image.thumbnail((2048, 2048))
    gray = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    h, w = gray.shape
    box = [w // 4, h // 4, max(w // 4 + 1, 3 * w // 4), max(h // 4 + 1, 3 * h // 4)]
    method, confidence = "中心区域代理（未可靠定位主体）", 0.2
    try:
        detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        faces = detector.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=6, minSize=(48, 48))
        if len(faces):
            x, y, fw, fh = max(faces, key=lambda f: f[2] * f[3])
            box = [int(x), int(y), int(x + fw), int(y + fh)]
            method, confidence = "正脸候选区域（不保证是主要主体）", 0.65 if len(faces) == 1 else 0.45
    except (AttributeError, cv2.error):
        pass
    x1, y1, x2, y2 = box
    roi = gray[y1:y2, x1:x2]
    gx = cv2.Sobel(roi, cv2.CV_64F, 1, 0)
    gy = cv2.Sobel(roi, cv2.CV_64F, 0, 1)
    ex, ey = float(np.mean(gx * gx)), float(np.mean(gy * gy))
    laplacian_variance = round(float(cv2.Laplacian(roi, cv2.CV_64F).var()), 3)
    # 主体置信度只说明“主体定位”的可靠程度，不代表对焦清晰；复核标记应看清晰度指标。
    # Laplacian 方差 < 100 是经典模糊判定阈值；低纹理（如天空、纯色）也会被保守地标为需复核。
    needs_review = laplacian_variance < 100.0
    return {"version": VERSION, "source_size": source_size, "analysis_size": [w, h],
            "candidate_box": box, "subject_method": method, "subject_confidence": confidence,
            "laplacian_variance": laplacian_variance,
            "gradient_anisotropy": round(abs(ex - ey) / max(ex + ey, 1e-9), 4),
            "highlight_clip_fraction": round(float(np.mean(gray >= 250)), 4),
            "shadow_clip_fraction": round(float(np.mean(gray <= 5)), 4),
            "noise_residual_mad": round(float(np.median(np.abs(gray.astype(np.float32) - cv2.medianBlur(gray, 3).astype(np.float32)))), 3),
            "accurate_focus_confirmed": False, "needs_review": needs_review,
            "limitation": "局部纹理与方向性仅提供清晰度/抖动线索，不能区分低纹理、景深、失焦与运动模糊，不能声称准确合焦。"}
