"""YOLO 目标检测服务（Ultralytics YOLOv8）。

GPU 推理（torch CUDA 可用则用 GPU，否则回退 CPU）。模型首次加载自动下载通用 yolov8n.pt，
可通过环境变量 YOLO_MODEL 换成专属模型文件名。检测坐标基于传入截图（与截图同方向坐标系）。
"""
import logging
import os
import threading

import cv2
import numpy as np

logger = logging.getLogger(__name__)

_model = None
_model_device = None
_lock = threading.Lock()

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DEFAULT_MODEL = os.path.join(_BACKEND_DIR, "models", "yolo", "yolov8n.pt")
MODEL_NAME = os.environ.get("YOLO_MODEL", _DEFAULT_MODEL)
CONF_THRESHOLD = float(os.environ.get("YOLO_CONF", "0.25"))


def _get_model():
    global _model, _model_device
    if _model is not None:
        return _model
    with _lock:
        if _model is not None:
            return _model
        from ultralytics import YOLO
        import torch

        device = "cuda:0" if torch.cuda.is_available() else "cpu"
        model = YOLO(MODEL_NAME)
        try:
            model.to(device)
        except Exception as e:  # noqa: BLE001
            logger.warning("YOLO move to %s failed (%s), keep default device", device, e)
        _model = model
        _model_device = device
        logger.info("YOLO model '%s' loaded on %s", MODEL_NAME, device)
        return _model


def detect(screenshot: bytes, orientation: str = "portrait") -> list[dict]:
    """对截图做 YOLO 目标检测，返回 [{label,x,y,w,h,kind,confidence}]（中心坐标，图像像素系）。"""
    model = _get_model()
    arr = np.frombuffer(screenshot, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        logger.warning("YOLO: decode failed")
        return []
    results = model.predict(img, verbose=False, conf=CONF_THRESHOLD)
    out: list[dict] = []
    for r in results:
        names = getattr(r, "names", {}) or {}
        boxes = getattr(r, "boxes", None)
        if boxes is None:
            continue
        for b in boxes:
            x1, y1, x2, y2 = [float(v) for v in b.xyxy[0]]
            conf = float(b.conf[0])
            cls = int(b.cls[0])
            out.append({
                "label": names.get(cls, str(cls)),
                "x": round((x1 + x2) / 2, 1),
                "y": round((y1 + y2) / 2, 1),
                "w": round(x2 - x1, 1),
                "h": round(y2 - y1, 1),
                "kind": "yolo",
                "confidence": round(conf, 3),
            })
    logger.info("YOLO detect: %d objects (device=%s)", len(out), _model_device)
    return out


def warmup() -> None:
    try:
        model = _get_model()
        # 预热一次小图预测，初始化 GPU/cuDNN，消除首次真实检测的首帧开销
        dummy = np.zeros((640, 640, 3), dtype=np.uint8)
        model.predict(dummy, verbose=False)
        logger.info("YOLO warm-up predict done")
    except Exception as e:  # noqa: BLE001
        logger.warning("YOLO warmup skipped: %s", e)