"""PaddleOCR-based text recognition service.

Singleton: model loaded once, reused for all requests.
Uses PP-OCRv6_medium models stored in project directory (offline, portable).
Thread-safe: separate locks for init and inference.
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

# --- Set model cache to project directory BEFORE importing paddleocr ---
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent  # phone-test/backend/
_MODELS_DIR = _BACKEND_DIR / "models"
os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(_MODELS_DIR))
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
# Disable connectivity check to avoid network delay on startup
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
# i5-12450H: 4P+2E cores. Use 4 threads (P-cores only) to avoid E-core spin-wait.
os.environ.setdefault("PADDLE_PDX_CPU_NUM_THREADS", "4")
os.environ.setdefault("OMP_NUM_THREADS", "4")
os.environ.setdefault("MKL_NUM_THREADS", "4")

# 主模型 PP-OCRv6_small(速度快，适合22并发)；兜底 PP-OCRv6_medium(准确)
_DET_MODEL_DIR = _MODELS_DIR / "official_models" / "PP-OCRv6_small_det"
_REC_MODEL_DIR = _MODELS_DIR / "official_models" / "PP-OCRv6_small_rec"
_MEDIUM_DET_MODEL_DIR = _MODELS_DIR / "official_models" / "PP-OCRv6_medium_det"
_MEDIUM_REC_MODEL_DIR = _MODELS_DIR / "official_models" / "PP-OCRv6_medium_rec"
# small 无结果时是否用 medium 兜底(默认开启；显存不足会自动降级为仅 small)
_OCR_FALLBACK_MEDIUM = os.environ.get("OCR_FALLBACK_MEDIUM", "1") not in ("0", "false", "False")

try:
    import cv2
    import numpy as np
    _CV2_AVAILABLE = True
except ImportError:
    cv2 = None  # type: ignore
    np = None   # type: ignore
    _CV2_AVAILABLE = False

logger = logging.getLogger(__name__)


@dataclass
class TextResult:
    """Single OCR detection result."""
    text: str
    x: float       # center x
    y: float       # center y
    w: float       # bounding box width
    h: float       # bounding box height
    confidence: float


class OCRService:
    """Thread-safe PaddleOCR wrapper with local PP-OCRv6_medium models.

    - Init lock: protects singleton initialization.
    - Inference lock: serializes PaddleOCR inference calls (NOT thread-safe).
    - Warm-up: dummy image run after load to eliminate first-frame latency.
    """

    _instance: OCRService | None = None
    _init_lock = threading.Lock()

    def __new__(cls) -> OCRService:
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
                    cls._instance._infer_lock = threading.Lock()
                    cls._instance._ocr_medium = None
                    cls._instance._medium_failed = False
        return cls._instance

    @staticmethod
    def _detect_device() -> tuple[str, dict]:
        """Detect best available compute device.

        Returns (device, extra_kwargs):
          - GPU: ("gpu", {})
          - CPU: ("cpu", {"enable_mkldnn": True, "cpu_threads": 4})
        """
        try:
            import paddle
            if paddle.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0:
                return "gpu", {}
            logger.info("CUDA not available, falling back to CPU")
        except Exception as e:
            logger.warning("GPU detection failed, using CPU: %s", e)
        return "cpu", {"enable_mkldnn": True, "cpu_threads": 4}

    def _ensure_loaded(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            try:
                self._ocr = self._build_ocr(
                    "PP-OCRv6_small_det", _DET_MODEL_DIR,
                    "PP-OCRv6_small_rec", _REC_MODEL_DIR,
                )
                self._use_predict_api = hasattr(self._ocr, "predict") and callable(
                    getattr(self._ocr, "predict", None)
                )
                self._initialized = True
                logger.info(
                    "PaddleOCR loaded (主=PP-OCRv6_small, API=%s)",
                    "3.x (.predict())" if self._use_predict_api else "2.x (.ocr())",
                )
            except ImportError:
                logger.error("PaddleOCR not installed. Run: pip install paddlepaddle paddleocr")
                raise
            except Exception as e:
                logger.error("Failed to initialize PaddleOCR: %s", e)
                raise

    def _build_ocr(self, det_name, det_dir, rec_name, rec_dir):
        """Build a PaddleOCR instance for a specific model (name must match dir)."""
        from paddleocr import PaddleOCR
        device, device_kwargs = self._detect_device()
        kwargs: dict = dict(
            lang="ch",
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            device=device,
            text_det_limit_side_len=640,
            **device_kwargs,
        )
        if det_dir and Path(det_dir).exists():
            kwargs["text_detection_model_name"] = det_name
            kwargs["text_detection_model_dir"] = str(det_dir)
        if rec_dir and Path(rec_dir).exists():
            kwargs["text_recognition_model_name"] = rec_name
            kwargs["text_recognition_model_dir"] = str(rec_dir)
        return PaddleOCR(**kwargs)

    def _get_medium(self):
        """Lazy-load medium as fallback. Returns None if disabled or load failed."""
        if not _OCR_FALLBACK_MEDIUM or self._medium_failed:
            return None
        if self._ocr_medium is not None:
            return self._ocr_medium
        with self._init_lock:
            if self._ocr_medium is not None:
                return self._ocr_medium
            if self._medium_failed:
                return None
            try:
                self._ocr_medium = self._build_ocr(
                    "PP-OCRv6_medium_det", _MEDIUM_DET_MODEL_DIR,
                    "PP-OCRv6_medium_rec", _MEDIUM_REC_MODEL_DIR,
                )
                logger.info("PaddleOCR medium(兜底) loaded")
                return self._ocr_medium
            except Exception as e:  # noqa: BLE001
                self._medium_failed = True
                logger.warning("medium 兜底加载失败(显存不足?)，降级仅 small: %s", e)
                return None

    def _warmup(self) -> None:
        """Run a dummy image through OCR to warm up the model."""
        if not _CV2_AVAILABLE:
            return
        try:
            dummy = np.ones((100, 100, 3), dtype=np.uint8) * 255
            dummy_rgb = cv2.cvtColor(dummy, cv2.COLOR_BGR2RGB)
            with self._infer_lock:
                if self._use_predict_api:
                    for _ in self._ocr.predict(dummy_rgb):
                        break
                else:
                    self._ocr.ocr(dummy_rgb, cls=True)
            logger.info("PaddleOCR warm-up complete")
        except Exception as e:
            logger.warning("PaddleOCR warm-up failed (non-critical): %s", e)

    def read_text(
        self,
        screenshot: bytes,
        region: tuple[int, int, int, int] | None = None,
    ) -> list[TextResult]:
        """Run OCR on screenshot bytes.

        Args:
            screenshot: JPEG/PNG image bytes.
            region: Optional (x1, y1, x2, y2) to crop before OCR.

        Returns:
            List of TextResult with text, position, and confidence.
        """
        self._ensure_loaded()

        arr = np.frombuffer(screenshot, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            logger.warning("OCR: failed to decode image")
            return []

        # Optional region crop
        if region:
            x1, y1, x2, y2 = region
            h, w = img.shape[:2]
            x1 = max(0, min(x1, w))
            y1 = max(0, min(y1, h))
            x2 = max(x1 + 1, min(x2, w))
            y2 = max(y1 + 1, min(y2, h))
            img = img[y1:y2, x1:x2]

        # Downscale large images to speed up OCR inference
        h, w = img.shape[:2]
        OCR_MAX_WIDTH = 960
        scale = 1.0
        if w > OCR_MAX_WIDTH:
            scale = OCR_MAX_WIDTH / w
            new_w = OCR_MAX_WIDTH
            new_h = int(h * scale)
            img = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)
            logger.debug("OCR: downscaled %dx%d -> %dx%d (scale=%.2f)", w, h, new_w, new_h, scale)

        # Convert BGR to RGB for PaddleOCR
        img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)

        results = self._infer(img_rgb, scale, region, self._ocr)
        if not results:
            medium = self._get_medium()
            if medium is not None and medium is not self._ocr:
                logger.info("OCR: small 无结果, 用 medium 兜底重识别")
                try:
                    results = self._infer(img_rgb, scale, region, medium)
                except Exception as e:  # noqa: BLE001
                    logger.warning("medium 兜底推理失败, 保留 small 结果: %s", e)
        return results

    def _infer(self, img_rgb, scale, region, ocr) -> list[TextResult]:
        """Run OCR inference with a specific PaddleOCR instance and parse boxes."""
        try:
            with self._infer_lock:
                if self._use_predict_api:
                    raw_results = []
                    for result in ocr.predict(img_rgb):
                        raw_results.append(result)
                        break
                else:
                    raw_results = ocr.ocr(img_rgb, cls=True)

            text_results: list[TextResult] = []
            if self._use_predict_api:
                for result in raw_results:
                    rec_texts = result.get("rec_texts", [])
                    rec_scores = result.get("rec_scores", [])
                    rec_polys = result.get("rec_polys", [])
                    for i, text in enumerate(rec_texts):
                        if not text or not text.strip():
                            continue
                        conf = rec_scores[i] if i < len(rec_scores) else 0.0
                        if i < len(rec_polys):
                            pts = np.array(rec_polys[i], dtype=np.float32)
                            bx1 = float(pts[:, 0].min())
                            by1 = float(pts[:, 1].min())
                            bx2 = float(pts[:, 0].max())
                            by2 = float(pts[:, 1].max())
                        else:
                            bx1 = by1 = bx2 = by2 = 0.0
                        cx = (bx1 + bx2) / 2.0
                        cy = (by1 + by2) / 2.0
                        bw = bx2 - bx1
                        bh = by2 - by1
                        if scale < 1.0:
                            inv = 1.0 / scale
                            cx *= inv; cy *= inv; bw *= inv; bh *= inv
                        if region:
                            cx += region[0]; cy += region[1]
                        text_results.append(TextResult(
                            text=text.strip(), x=cx, y=cy, w=bw, h=bh,
                            confidence=float(conf),
                        ))
            else:
                if raw_results and raw_results[0]:
                    for line in raw_results[0]:
                        box, (text, conf) = line
                        if not text or not text.strip():
                            continue
                        pts = np.array(box, dtype=np.float32)
                        bx1 = float(pts[:, 0].min())
                        by1 = float(pts[:, 1].min())
                        bx2 = float(pts[:, 0].max())
                        by2 = float(pts[:, 1].max())
                        cx = (bx1 + bx2) / 2.0
                        cy = (by1 + by2) / 2.0
                        bw = bx2 - bx1
                        bh = by2 - by1
                        if scale < 1.0:
                            inv = 1.0 / scale
                            cx *= inv; cy *= inv; bw *= inv; bh *= inv
                        if region:
                            cx += region[0]; cy += region[1]
                        text_results.append(TextResult(
                            text=text.strip(), x=cx, y=cy, w=bw, h=bh,
                            confidence=float(conf),
                        ))
            return text_results
        except Exception as e:
            logger.error("PaddleOCR inference failed: %s", e, exc_info=True)
            raise

    def find_text(
        self,
        screenshot: bytes,
        keyword: str,
        region: tuple[int, int, int, int] | None = None,
    ) -> tuple[float, float] | None:
        """Find the center position of a specific text keyword.

        Returns (center_x, center_y) or None if not found.
        """
        texts = self.read_text(screenshot, region)
        keyword_lower = keyword.lower()
        for t in texts:
            if keyword_lower in t.text.lower():
                return (t.x, t.y)
        return None

    def is_loaded(self) -> bool:
        return self._initialized


# Module-level singleton
ocr_service = OCRService()
