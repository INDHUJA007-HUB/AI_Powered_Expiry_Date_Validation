"""
services/paddle_ocr_service.py
Sprint 3 — Raw OCR text extraction using EasyOCR first for better robustness!

Responsibilities:
    - Load EasyOCR reader exactly once (module-level singleton).
    - If EasyOCR fails, fall back to PaddleOCR (and vice versa).
    - Add image preprocessing to improve OCR results.
    - Expose extract_text(image_path) → {"raw_text": "...", "confidence": 0.91}
"""

from __future__ import annotations

import os
import logging
import threading
from typing import Optional

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
os.environ.setdefault("OMP_NUM_THREADS", "1")

logger = logging.getLogger(__name__)

# ── Singletons ────────────────────────────────────────────────────────────────
_paddle_reader: Optional[any] = None
_easy_reader: Optional[any] = None
_use_easyocr: bool = True  # Default to EasyOCR for better robustness
_init_lock = threading.Lock()


def _preprocess_image(image_path: str) -> str:
    """
    Apply preprocessing to improve OCR:
    - Resize to reasonable dimensions
    - Enhance contrast/sharpness
    - Denoise
    Returns path to preprocessed image
    """
    try:
        import cv2
        from PIL import Image, ImageEnhance, ImageFilter

        img = cv2.imread(image_path)
        if img is None:
            return image_path

        # Resize if too large (max 1080)
        h, w = img.shape[:2]
        max_dim = 1080
        if max(h, w) > max_dim:
            scale = max_dim / max(h, w)
            new_w = int(w * scale)
            new_h = int(h * scale)
            img = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)

        pil_img = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
        pil_img = ImageEnhance.Contrast(pil_img).enhance(1.3)
        pil_img = ImageEnhance.Sharpness(pil_img).enhance(1.5)
        pil_img = pil_img.filter(ImageFilter.SMOOTH)

        temp_dir = os.path.dirname(image_path)
        filename, ext = os.path.splitext(os.path.basename(image_path))
        preprocessed_path = os.path.join(temp_dir, f"{filename}_preprocessed{ext}")
        pil_img.save(preprocessed_path)

        logger.info(f"Preprocessed image saved to: {preprocessed_path}")
        return preprocessed_path
    except Exception as e:
        logger.error(f"Image preprocessing failed, using original: {e}")
        return image_path


def _load_easyocr():
    global _easy_reader
    if _easy_reader is None:
        import easyocr
        logging.getLogger('easyocr').setLevel(logging.WARNING)
        _easy_reader = easyocr.Reader(['en'], gpu=False)
        logger.info("Successfully loaded EasyOCR reader.")
    return _easy_reader


def _load_paddleocr():
    global _paddle_reader
    if _paddle_reader is None:
        from paddleocr import PaddleOCR
        logging.getLogger('ppocr').setLevel(logging.WARNING)
        try:
            _paddle_reader = PaddleOCR(
                use_textline_orientation=True,
                lang='en',
                device='cpu',
                enable_mkldnn=False,
                show_log=False
            )
            logger.info("Successfully initialized PaddleOCR with CPU arguments.")
        except Exception as e:
            logger.debug(f"PaddleOCR new init failed: {e}. Trying classic fallback...")
            try:
                _paddle_reader = PaddleOCR(
                    use_angle_cls=True,
                    lang='en',
                    use_gpu=False,
                    show_log=False
                )
                logger.info("Successfully initialized PaddleOCR with classic arguments.")
            except Exception as e2:
                logger.debug(f"PaddleOCR classic init failed: {e2}. Trying minimal arguments...")
                _paddle_reader = PaddleOCR(lang='en', show_log=False)
                logger.info("Successfully initialized PaddleOCR with minimal arguments.")
    return _paddle_reader


def _get_reader():
    """
    Thread-safe lazy initialization for the shared EasyOCR or PaddleOCR Reader.
    Supports fallback in both directions if one backend is unavailable.
    """
    global _use_easyocr

    with _init_lock:
        if _use_easyocr:
            try:
                return _load_easyocr()
            except Exception as e:
                logger.error(f"Failed to load EasyOCR: {e}. Falling back to PaddleOCR.")
                _use_easyocr = False
                return _load_paddleocr()

        try:
            return _load_paddleocr()
        except Exception as exc:
            logger.error(f"Failed to load PaddleOCR: {exc}. Falling back to EasyOCR.")
            _use_easyocr = True
            return _load_easyocr()


# ── Public API ────────────────────────────────────────────────────────────────

def extract_text(image_path: str, canvas_size: int = 1280) -> dict:
    """
    Run EasyOCR (with PaddleOCR fallback) on a single image and return aggregated raw text.
    """
    image_path = os.path.abspath(image_path)

    if not os.path.isfile(image_path):
        raise FileNotFoundError(f"Image not found: {image_path}")

    processed_path = _preprocess_image(image_path)
    reader = _get_reader()

    try:
        if _use_easyocr:
            easyocr_path = processed_path.replace("\\", "/")
            with _init_lock:
                results = reader.readtext(easyocr_path, canvas_size=canvas_size)

            if not results:
                return {
                    "raw_text":   "",
                    "confidence": 0.0,
                    "line_count": 0,
                    "image_path": image_path,
                    "blocks":     [],
                }

            clean_texts: list[str] = []
            clean_scores: list[float] = []
            blocks: list[dict] = []

            for box, text, confidence in results:
                if text.strip():
                    clean_texts.append(text.strip())
                    clean_scores.append(float(confidence))

                    try:
                        x_coords = [float(pt[0]) for pt in box]
                        y_coords = [float(pt[1]) for pt in box]
                        x_min, x_max = min(x_coords), max(x_coords)
                        y_min, y_max = min(y_coords), max(y_coords)
                    except Exception:
                        x_min, y_min, x_max, y_max = 0.0, 0.0, 0.0, 0.0

                    blocks.append({
                        "text": text.strip(),
                        "confidence": round(float(confidence), 4),
                        "x_min": round(x_min, 1),
                        "y_min": round(y_min, 1),
                        "x_max": round(x_max, 1),
                        "y_max": round(y_max, 1)
                    })

            raw_text   = "\n".join(clean_texts)
            confidence = round(sum(clean_scores) / len(clean_scores), 4) if clean_scores else 0.0

            return {
                "raw_text":   raw_text,
                "confidence": confidence,
                "line_count": len(clean_texts),
                "image_path": image_path,
                "blocks":     blocks,
            }
        else:
            with _init_lock:
                try:
                    results = reader.ocr(processed_path, cls=True)
                except TypeError:
                    results = reader.ocr(processed_path)

            if not results or not results[0]:
                return {
                    "raw_text":   "",
                    "confidence": 0.0,
                    "line_count": 0,
                    "image_path": image_path,
                    "blocks":     [],
                }

            clean_texts = []
            clean_scores = []
            blocks = []

            first_page = results[0]
            if isinstance(first_page, dict):
                rec_texts = first_page.get("rec_texts", [])
                rec_scores = first_page.get("rec_scores", [])
                for text, confidence in zip(rec_texts, rec_scores):
                    if text and text.strip():
                        clean_texts.append(text.strip())
                        clean_scores.append(float(confidence))
                        blocks.append({
                            "text": text.strip(),
                            "confidence": round(float(confidence), 4),
                            "x_min": 0.0, "y_min": 0.0, "x_max": 0.0, "y_max": 0.0
                        })
            elif isinstance(first_page, list):
                for line in first_page:
                    if line and len(line) >= 2:
                        box = line[0]
                        text, confidence = line[1]
                        if text and text.strip():
                            clean_texts.append(text.strip())
                            clean_scores.append(float(confidence))

                            try:
                                x_coords = [float(pt[0]) for pt in box]
                                y_coords = [float(pt[1]) for pt in box]
                                x_min, x_max = min(x_coords), max(x_coords)
                                y_min, y_max = min(y_coords), max(y_coords)
                            except Exception:
                                x_min, y_min, x_max, y_max = 0.0, 0.0, 0.0, 0.0

                            blocks.append({
                                "text": text.strip(),
                                "confidence": round(float(confidence), 4),
                                "x_min": round(x_min, 1),
                                "y_min": round(y_min, 1),
                                "x_max": round(x_max, 1),
                                "y_max": round(y_max, 1)
                            })

            raw_text   = "\n".join(clean_texts)
            confidence = round(sum(clean_scores) / len(clean_scores), 4) if clean_scores else 0.0

            return {
                "raw_text":   raw_text,
                "confidence": confidence,
                "line_count": len(clean_texts),
                "image_path": image_path,
                "blocks":     blocks,
            }
    finally:
        if processed_path != image_path and os.path.exists(processed_path):
            try:
                os.remove(processed_path)
            except Exception:
                pass
