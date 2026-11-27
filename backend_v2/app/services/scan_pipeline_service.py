import time
import os
import cv2
import logging
import numpy as np
import tempfile
from typing import Any, Dict, Optional
from datetime import datetime

from app.schemas.product_intelligence_schema import ProductIntelligence
from app.schemas.validation_schema import ValidationResult
from app.schemas.alert_schema import AlertResult
from app.services.barcode_service import BarcodeService
from app.services.barcode_intelligence_service import BarcodeIntelligenceService
from app.services.product_lookup_service import search_product
from app.database import SessionLocal

class ProductLookupService:
    def lookup_product(self, barcode: str):
        db = SessionLocal()
        try:
            res = search_product(db=db, query=barcode)
            if res.get("status") == "FOUND":
                class ProductData: pass
                prod = ProductData()
                prod.found = True
                for k, v in res.get("product", {}).items():
                    setattr(prod, k, v)
                return prod
            return None
        finally:
            db.close()

from app.services.paddle_ocr_service import extract_text
from app.services.product_intelligence_service import ProductIntelligenceService
from app.services.scan_validation_service import ValidationService
from app.services.date_extraction_service import extract_fields
from app.services.standalone_date_extractor import StandaloneDateExtractor
from app.services.alert_service import AlertService
from app.services.vision_llm_service import (
    extract_structured_fields_from_text,
    extract_structured_fields_via_llm,
    is_valid_gemini_key,
    is_valid_openai_key,
    is_valid_hf_key,
)

log = logging.getLogger("scan_pipeline")


class PipelineResult(ProductIntelligence):
    validation: Optional[ValidationResult] = None
    alerts: Optional[AlertResult] = None
    status: str = "FAILED"
    execution_times: Dict[str, float] = {}
    total_time: float = 0.0
    reject_reason: Optional[str] = None
    exp_computed: bool = False
    ocr_blocks: Optional[Dict[str, Any]] = None


class ScanPipelineService:
    def __init__(self):
        self.barcode_service = BarcodeService()
        self.barcode_intel_service = BarcodeIntelligenceService()
        self.product_lookup_service = ProductLookupService()
        self.product_intel_service = ProductIntelligenceService()
        self.validation_service = ValidationService()
        self.alert_service = AlertService()

    def process_scan(self, image: Any) -> PipelineResult:
        start_total = time.time()
        execution_times = {}

        barcode_raw = None
        barcode_data = None
        product_lookup = None
        ocr_data = None
        ocr_blocks = None

        # Determine image source
        image_path = None
        frame = None
        temp_file_path = None  # Track separately so cleanup is explicit

        log.info("[Pipeline] === process_scan START ===")
        print("[Pipeline] === process_scan START ===", flush=True)

        if isinstance(image, str):
            image_path = image
            log.info("[Pipeline] Input: file path = %s", image_path)
            print(f"[Pipeline] Input: file path = {image_path}", flush=True)
            frame = cv2.imread(image_path)
            if frame is None:
                log.error("[Pipeline] cv2.imread returned None for path: %s", image_path)
                print(f"[Pipeline] ERROR: cv2.imread returned None for {image_path}", flush=True)

        elif isinstance(image, np.ndarray):
            frame = image
            log.info("[Pipeline] Input: numpy array, shape=%s", frame.shape)
            print(f"[Pipeline] Input: numpy array shape={frame.shape}", flush=True)
            try:
                # Use mkstemp: creates file, returns (fd, path).
                # Close the fd immediately so cv2.imwrite can open the path itself.
                fd, temp_file_path = tempfile.mkstemp(suffix=".jpg")
                os.close(fd)
                result_ok = cv2.imwrite(temp_file_path, frame)
                if result_ok:
                    image_path = temp_file_path
                    log.info("[Pipeline] Frame written to temp file: %s", temp_file_path)
                    print(f"[Pipeline] Frame saved to temp: {temp_file_path}", flush=True)
                else:
                    log.error("[Pipeline] cv2.imwrite FAILED for: %s", temp_file_path)
                    print(f"[Pipeline] ERROR: cv2.imwrite failed for {temp_file_path}", flush=True)
            except Exception as exc:
                log.error("[Pipeline] Temp file creation failed: %s", exc, exc_info=True)
                print(f"[Pipeline] ERROR creating temp file: {exc}", flush=True)

        # ── Frame Quality Gating Check (don't block processing, just warn) ─────
        quality_reason = None
        if frame is not None:
            try:
                from app.services.date_roi_service import is_frame_usable
                usable, reason = is_frame_usable(frame)
                if not usable:
                    log.warning("[Pipeline] Quality gate WARNED: %s (proceeding anyway)", reason)
                    print(f"[Pipeline] QUALITY GATE WARNED: {reason} — proceeding with OCR anyway", flush=True)
                    quality_reason = reason
            except Exception as q_exc:
                log.warning("[Pipeline] Quality gating execution error: %s", q_exc)

        # ── Stage 0: GS1 DataMatrix Direct Check ──────────────────────────────
        t0 = time.time()
        log.info("[Pipeline] --- Stage 0: GS1 DataMatrix direct check ---")
        print("[Pipeline] --- Stage 0: GS1 DataMatrix direct check ---", flush=True)
        gs1_result = None
        if frame is not None:
            try:
                from app.services.gs1_barcode_service import extract_dates_from_datamatrix
                gs1_result = extract_dates_from_datamatrix(frame)
            except Exception as gs1_exc:
                log.warning("[Pipeline] GS1 check failed: %s", gs1_exc)
                print(f"[Pipeline] GS1 check failed: {gs1_exc}", flush=True)
        execution_times["gs1_datamatrix"] = time.time() - t0

        # ── Stage 1: Barcode Detection ───────────────────────────────────────
        t0 = time.time()
        log.info("[Pipeline] --- Stage 1: Barcode Detection ---")
        print("[Pipeline] --- Stage 1: Barcode Detection ---", flush=True)
        try:
            if frame is not None:
                detect_result = self.barcode_service.detect(frame)
                if detect_result and "barcode" in detect_result:
                    barcode_raw = detect_result["barcode"]
                    log.info("[Pipeline] Barcode detected: %s", barcode_raw)
                    print(f"[Pipeline] Barcode detected: {barcode_raw}", flush=True)

                    # Check if the detected barcode string is a GS1-128 linear barcode
                    is_gs1 = False
                    if barcode_raw.startswith("("):
                        is_gs1 = True
                    elif len(barcode_raw) > 13 and (barcode_raw.startswith("01") or barcode_raw.startswith("17") or barcode_raw.startswith("11") or barcode_raw.startswith("10")):
                        is_gs1 = True
                    
                    if is_gs1:
                        try:
                            from app.services.gs1_barcode_service import parse_gs1_string, gs1_date_to_iso, AI_GTIN, AI_MFG_DATE, AI_EXP_DATE, AI_BATCH
                            log.info("[Pipeline] Routing linear barcode %s to GS1-128 parser", barcode_raw)
                            print(f"[Pipeline] Routing linear barcode {barcode_raw} to GS1-128 parser", flush=True)
                            fields = parse_gs1_string(barcode_raw)
                            gs1_result = {
                                'found': True,
                                'gtin': fields.get(AI_GTIN),
                                'mfg': gs1_date_to_iso(fields.get(AI_MFG_DATE)),
                                'exp': gs1_date_to_iso(fields.get(AI_EXP_DATE)),
                                'batch': fields.get(AI_BATCH),
                            }
                            if gs1_result.get("gtin"):
                                barcode_raw = gs1_result["gtin"]
                        except Exception as parse_exc:
                            log.warning("[Pipeline] GS1-128 parsing failed: %s", parse_exc)

                elif gs1_result and gs1_result.get("found") and gs1_result.get("gtin"):
                    barcode_raw = gs1_result.get("gtin")
                    log.info("[Pipeline] Using GTIN from GS1 DataMatrix: %s", barcode_raw)
                    print(f"[Pipeline] Using GTIN from GS1 DataMatrix: {barcode_raw}", flush=True)
                else:
                    log.info("[Pipeline] No barcode found in frame.")
                    print("[Pipeline] No barcode found in frame.", flush=True)
        except Exception as exc:
            log.error("[Pipeline] Barcode detection FAILED: %s", exc, exc_info=True)
            print(f"[Pipeline] ERROR barcode detection: {exc}", flush=True)
        execution_times["detect_barcode"] = time.time() - t0

        # ── Stage 2: Barcode Intelligence ───────────────────────────────────
        t0 = time.time()
        log.info("[Pipeline] --- Stage 2: Barcode Intelligence ---")
        print("[Pipeline] --- Stage 2: Barcode Intelligence ---", flush=True)
        if barcode_raw:
            try:
                barcode_data = self.barcode_intel_service.parse_barcode(barcode_raw)
                log.info("[Pipeline] Barcode intelligence OK.")
                print("[Pipeline] Barcode intelligence OK.", flush=True)
            except Exception as exc:
                log.error("[Pipeline] Barcode intelligence FAILED: %s", exc, exc_info=True)
                print(f"[Pipeline] ERROR barcode intelligence: {exc}", flush=True)
        else:
            log.info("[Pipeline] Skipping Barcode Intelligence (no barcode).")
            print("[Pipeline] Skipping Barcode Intelligence (no barcode).", flush=True)
        execution_times["barcode_intelligence"] = time.time() - t0

        # ── Stage 3: Product Lookup ──────────────────────────────────────────
        t0 = time.time()
        log.info("[Pipeline] --- Stage 3: Product Lookup ---")
        print("[Pipeline] --- Stage 3: Product Lookup ---", flush=True)
        if barcode_raw:
            try:
                product_lookup = self.product_lookup_service.lookup_product(barcode_raw)
                log.info("[Pipeline] Product lookup OK: found=%s", getattr(product_lookup, "found", None))
                print(f"[Pipeline] Product lookup OK.", flush=True)
            except Exception as exc:
                log.error("[Pipeline] Product lookup FAILED: %s", exc, exc_info=True)
                print(f"[Pipeline] ERROR product lookup: {exc}", flush=True)
        else:
            log.info("[Pipeline] Skipping Product Lookup (no barcode).")
            print("[Pipeline] Skipping Product Lookup (no barcode).", flush=True)
        execution_times["product_lookup"] = time.time() - t0

                # ── Stage 4: OCR + Date Extraction ──────────────────────────────────
        t0 = time.time()
        log.info("[Pipeline] --- Stage 4: OCR + Date Extraction ---")
        print("[Pipeline] --- Stage 4: OCR + Date Extraction ---", flush=True)

        def run_stage4_ocr():
            res = {
                "ocr_data": None,
                "ocr_blocks": None,
                "computed_flag": False
            }
            try:
                # Keep partial GS1 details to merge later if needed
                partial_gs1 = gs1_result if (gs1_result and gs1_result.get("found")) else None

                # ── STAGE 4.0: Direct dates from GS1 DataMatrix ───────────────────
                if gs1_result and gs1_result.get("found") and gs1_result.get("mfg") and gs1_result.get("exp"):
                    log.info("[Pipeline] Skipping OCR because dates are parsed directly from GS1 barcode!")
                    print("[Pipeline] Skipping OCR (GS1 dates direct).", flush=True)

                    mfg_iso = None
                    exp_iso = None
                    if gs1_result.get("mfg"):
                        try:
                            mfg_iso = datetime.strptime(gs1_result["mfg"], "%d/%m/%Y").strftime("%Y-%m-%d")
                        except Exception:
                            mfg_iso = gs1_result["mfg"]
                    if gs1_result.get("exp"):
                        try:
                            exp_iso = datetime.strptime(gs1_result["exp"], "%d/%m/%Y").strftime("%Y-%m-%d")
                        except Exception:
                            exp_iso = gs1_result["exp"]

                    raw_summary = (
                        f"Product: (GS1 Direct)\n"
                        f"Batch:   {gs1_result.get('batch') or ''}\n"
                        f"MFG:     {mfg_iso or ''}\n"
                        f"EXP:     {exp_iso or ''}"
                    )
                    res["ocr_data"] = {
                        "raw_text":         raw_summary,
                        "confidence":        1.0,
                        "line_count":        0,
                        "image_path":        image_path,
                        "expiry_date":       exp_iso,
                        "best_before_date":  exp_iso,
                        "batch_number":      gs1_result.get("batch"),
                        "price":             None,
                        "detected_fields": {
                            "mfg_date":     mfg_iso,
                            "lot_number":   None,
                            "weight":       None,
                            "product_name": None,
                        }
                    }
                elif image_path and os.path.isfile(image_path):
                    def _build_llm_result(llm_obj, local_ocr_dict=None):
                        batch_val = llm_obj.batch_number
                        if not batch_val and partial_gs1:
                            batch_val = partial_gs1.get("batch")

                        exp_val = llm_obj.expiry_date
                        computed_flag = False
                        if llm_obj.mfg_date and not exp_val and getattr(llm_obj, "shelf_life_days", None):
                            try:
                                from dateutil.relativedelta import relativedelta
                                mfg_dt = datetime.strptime(llm_obj.mfg_date, "%Y-%m-%d").date()
                                exp_dt = mfg_dt + relativedelta(days=int(llm_obj.shelf_life_days))
                                exp_val = exp_dt.strftime("%Y-%m-%d")
                                computed_flag = True
                                log.info("[Pipeline] Computed expiry date %s from mfg %s using LLM shelf_life_days (%d days)",
                                         exp_val, llm_obj.mfg_date, llm_obj.shelf_life_days)
                            except Exception as math_exc:
                                log.warning("[Pipeline] Python relative date math failed: %s", math_exc)

                        raw_summary = (
                            f"Product: {llm_obj.product_name or ''}\n"
                            f"Batch:   {llm_obj.batch_number or ''}\n"
                            f"MFG:     {llm_obj.mfg_date or ''}\n"
                            f"EXP:     {llm_obj.expiry_date or ''}\n"
                            f"MRP:     {llm_obj.mrp or ''}\n"
                            f"Weight:  {llm_obj.weight or ''}"
                        )
                        data = {
                            "raw_text":         local_ocr_dict["raw_text"] if local_ocr_dict else raw_summary,
                            "confidence":       llm_obj.confidence_score,
                            "line_count":       local_ocr_dict.get("line_count", 6) if local_ocr_dict else 0,
                            "image_path":       image_path,
                            "expiry_date":      exp_val,
                            "best_before_date": exp_val,
                            "batch_number":     batch_val,
                            "price":            llm_obj.mrp,
                            "product_name":     llm_obj.product_name,
                            "category":         getattr(llm_obj, "category", None),
                            "ingredients":      getattr(llm_obj, "ingredients", None),
                            "weight":           llm_obj.weight,
                            "exp_computed":     computed_flag,
                            "detected_fields": {
                                "mfg_date":     llm_obj.mfg_date,
                                "lot_number":   None,
                                "weight":       llm_obj.weight,
                                "product_name": llm_obj.product_name,
                            }
                        }
                        return data, computed_flag

                    gemini_key = os.environ.get("GEMINI_API_KEY")
                    openai_key = os.environ.get("OPENAI_API_KEY")
                    hf_key = os.environ.get("HUGGINGFACE_API_KEY")
                    has_vision_llm_key = is_valid_gemini_key(gemini_key) or is_valid_openai_key(openai_key)
                    has_any_llm_key = has_vision_llm_key or is_valid_hf_key(hf_key)

                    final_llm = None
                    if has_vision_llm_key:
                        log.info("[Pipeline] Stage 4A: API Key found! Skipping local OCR. Calling Vision LLM directly...")
                        print("[Pipeline] Stage 4A: API Key found! Skipping local OCR. Calling Vision LLM directly...", flush=True)
                        try:
                            import base64
                            with open(image_path, "rb") as img_file:
                                img_b64 = base64.b64encode(img_file.read()).decode("utf-8")
                            final_llm = extract_structured_fields_via_llm(image_b64=img_b64, is_crop=False)
                        except Exception as llm_exc:
                            log.warning("[Pipeline] Vision LLM failed: %s", llm_exc)
                            print(f"[Pipeline] Vision LLM failed: {llm_exc}", flush=True)

                    if final_llm:
                        ocr_data_llm, computed_llm = _build_llm_result(final_llm)
                        res["ocr_data"] = ocr_data_llm
                        res["computed_flag"] = computed_llm
                        print(f"[Pipeline] Vision LLM OK: expiry={ocr_data_llm['expiry_date']} mfg={final_llm.mfg_date}", flush=True)
                        return res

                    # ── STAGE 4A: Local EasyOCR/PaddleOCR ───────────────────────
                    log.info("[Pipeline] Stage 4A: Running local OCR...")
                    print("[Pipeline] Stage 4A: Running local OCR...", flush=True)
                    local_ocr = None
                    local_ocr_blocks = None
                    try:
                        local_ocr = extract_text(image_path)
                        if local_ocr and "blocks" in local_ocr:
                            h_img, w_img = frame.shape[:2] if frame is not None else (0, 0)
                            local_ocr_blocks = {
                                "width": w_img,
                                "height": h_img,
                                "blocks": local_ocr["blocks"]
                            }
                        log.info("[Pipeline] Stage 4A: Local OCR done. lines=%s conf=%.2f",
                                 local_ocr.get("line_count", 0), local_ocr.get("confidence", 0))
                        print(f"[Pipeline] Stage 4A OK: lines={local_ocr.get('line_count', 0)} "
                              f"conf={local_ocr.get('confidence', 0):.2f}", flush=True)
                    except Exception as ocr_exc:
                        log.warning("[Pipeline] Stage 4A: Local OCR failed: %s", ocr_exc)
                        print(f"[Pipeline] Stage 4A WARN: Local OCR failed: {ocr_exc}", flush=True)

                    res["ocr_blocks"] = local_ocr_blocks

                    # ── STAGE 4B & 4C: LLM Extraction (only when valid key exists) ─
                    llm_text_result = None
                    llm_vision_result = None
                    crop_bytes = None
                    crop_found = False

                    if has_any_llm_key:
                        if local_ocr and local_ocr.get("raw_text"):
                            log.info("[Pipeline] Stage 4B: Sending OCR text to text LLM...")
                            llm_text_result = extract_structured_fields_from_text(local_ocr["raw_text"])

                        dates_missing = (
                            llm_text_result is None
                            or (not llm_text_result.expiry_date and not llm_text_result.mfg_date)
                        )
                        if dates_missing and has_vision_llm_key:
                            log.info("[Pipeline] Stage 4C: Dates missing — attempting targeted ROI Vision LLM...")
                            if frame is not None:
                                try:
                                    from app.services.date_roi_service import extract_date_crop, crop_to_base64
                                    ocr_blks = local_ocr.get("blocks") if local_ocr else None
                                    crop_bytes, crop_found = extract_date_crop(frame, ocr_blocks=ocr_blks, barcode=barcode_raw)
                                except Exception as crop_exc:
                                    log.warning("[Pipeline] ROI detection failed: %s", crop_exc)

                            if crop_found and crop_bytes:
                                try:
                                    crop_b64 = crop_to_base64(crop_bytes)
                                    llm_vision_result = extract_structured_fields_via_llm(image_b64=crop_b64, is_crop=True)
                                except Exception as llm_crop_exc:
                                    log.warning("[Pipeline] Vision LLM on ROI crop failed: %s", llm_crop_exc)

                            if not llm_vision_result:
                                try:
                                    llm_vision_result = extract_structured_fields_via_llm(image_path=image_path, is_crop=False)
                                except Exception as llm_full_exc:
                                    log.warning("[Pipeline] Vision LLM on full image failed: %s", llm_full_exc)

                    final = llm_vision_result or llm_text_result
                    if final:
                        ocr_data_llm, computed_llm = _build_llm_result(final, local_ocr)
                        res["computed_flag"] = computed_llm
                        res["ocr_data"] = ocr_data_llm
                        log.info("[Pipeline] Stage 4 COMPLETE via LLM: expiry=%s, computed=%s",
                                 ocr_data_llm["expiry_date"], computed_llm)
                        print(f"[Pipeline] Stage 4 COMPLETE via LLM: expiry={ocr_data_llm['expiry_date']} "
                              f"(computed={computed_llm})", flush=True)
                    else:
                        # ── Regex + StandaloneDateExtractor fallback (plus ROI crop OCR if dates still missing) ─
                        extracted = None
                        if local_ocr and local_ocr.get("raw_text"):
                            extracted = extract_fields(local_ocr["raw_text"])
                            if not (extracted.candidate_mfg_date or extracted.candidate_expiry_date):
                                standalone_extracted = StandaloneDateExtractor.extract_dates_from_text(local_ocr["raw_text"])
                                if standalone_extracted.mfg_date:
                                    extracted.candidate_mfg_date = standalone_extracted.mfg_date
                                if standalone_extracted.expiry_date:
                                    extracted.candidate_expiry_date = standalone_extracted.expiry_date
                                if standalone_extracted.batch_number and not extracted.candidate_batch:
                                    extracted.candidate_batch = standalone_extracted.batch_number

                        if (not extracted or not (extracted.candidate_mfg_date or extracted.candidate_expiry_date)) and frame is not None:
                            try:
                                from app.services.date_roi_service import extract_date_crop
                                ocr_blks = local_ocr.get("blocks") if local_ocr else None
                                if crop_bytes is None:
                                    crop_bytes, crop_found = extract_date_crop(frame, ocr_blocks=ocr_blks, barcode=barcode_raw)
                                if crop_found and crop_bytes:
                                    crop_tmp = None
                                    try:
                                        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
                                            tf.write(crop_bytes)
                                            crop_tmp = tf.name
                                        crop_ocr = extract_text(crop_tmp, canvas_size=2560)
                                        if crop_ocr and crop_ocr.get("raw_text"):
                                            if local_ocr:
                                                local_ocr["raw_text"] = (local_ocr.get("raw_text", "") + "\n" + crop_ocr["raw_text"]).strip()
                                            else:
                                                local_ocr = crop_ocr
                                            extracted = extract_fields(local_ocr["raw_text"])
                                            if not (extracted.candidate_mfg_date or extracted.candidate_expiry_date):
                                                standalone_extracted = StandaloneDateExtractor.extract_dates_from_text(local_ocr["raw_text"])
                                                if standalone_extracted.mfg_date:
                                                    extracted.candidate_mfg_date = standalone_extracted.mfg_date
                                                if standalone_extracted.expiry_date:
                                                    extracted.candidate_expiry_date = standalone_extracted.expiry_date
                                                if standalone_extracted.batch_number and not extracted.candidate_batch:
                                                    extracted.candidate_batch = standalone_extracted.batch_number
                                    finally:
                                        if crop_tmp and os.path.exists(crop_tmp):
                                            os.remove(crop_tmp)
                            except Exception as crop_ocr_exc:
                                log.warning("[Pipeline] ROI crop OCR fallback failed: %s", crop_ocr_exc)

                        if local_ocr and extracted:
                            batch_val = extracted.candidate_batch
                            if not batch_val and partial_gs1:
                                batch_val = partial_gs1.get("batch")

                            res["computed_flag"] = extracted.exp_computed
                            res["ocr_data"] = {
                                **local_ocr,
                                "expiry_date":      extracted.candidate_expiry_date,
                                "best_before_date": extracted.candidate_best_before or extracted.candidate_expiry_date,
                                "batch_number":     batch_val,
                                "price":            extracted.candidate_mrp,
                                "exp_computed":     extracted.exp_computed,
                                "detected_fields": {
                                    "mfg_date":     extracted.candidate_mfg_date,
                                    "lot_number":   extracted.candidate_lot,
                                    "weight":       extracted.candidate_weight,
                                    "product_name": extracted.candidate_product_name,
                                }
                            }
                            log.info("[Pipeline] Regex heuristics OK: expiry=%s, computed=%s",
                                     extracted.candidate_expiry_date, extracted.exp_computed)
                            print(f"[Pipeline] Regex heuristics OK: expiry={extracted.candidate_expiry_date} "
                                  f"(computed={extracted.exp_computed})", flush=True)
                        else:
                            log.warning("[Pipeline] No text and no LLM result. OCR data is empty.")
                            print("[Pipeline] No OCR data available.", flush=True)
                else:
                    log.warning("[Pipeline] OCR skipped: image_path unavailable or file missing.")
                    print("[Pipeline] OCR skipped: no valid image path.", flush=True)
            except Exception as exc:
                log.error("[Pipeline] OCR/Date Extraction FAILED: %s", exc, exc_info=True)
                print(f"[Pipeline] ERROR OCR/Date Extraction: {exc}", flush=True)
            return res

        import threading

        result_holder = {}
        def worker():
            try:
                result_holder["res"] = run_stage4_ocr()
            except Exception as e:
                result_holder["err"] = e

        t = threading.Thread(target=worker)
        t.daemon = True
        t.start()

        t.join(timeout=25.0)
        if t.is_alive():
            log.warning("[Pipeline] Stage 4 OCR + Date Extraction TIMED OUT after 25 seconds!")
            print("[Pipeline] Stage 4 OCR + Date Extraction TIMED OUT after 25 seconds!", flush=True)
            computed_flag = False
            ocr_blocks = None
            ocr_data = {
                "raw_text":         "OCR processing timed out after 25 seconds",
                "confidence":        0.0,
                "line_count":        0,
                "image_path":        image_path,
                "expiry_date":       None,
                "best_before_date":  None,
                "batch_number":      None,
                "price":             None,
                "detected_fields": {
                    "mfg_date":     None,
                    "lot_number":   None,
                    "product_name": None,
                    "weight":       None,
                }
            }
        else:
            if "err" in result_holder:
                raise result_holder["err"]
            res = result_holder.get("res", {})
            ocr_data = res.get("ocr_data")
            ocr_blocks = res.get("ocr_blocks")
            computed_flag = res.get("computed_flag", False)
        execution_times["ocr_extraction"] = time.time() - t0

        # Cleanup temp file AFTER OCR completes (never before)
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
                log.info("[Pipeline] Temp file removed: %s", temp_file_path)
                print("[Pipeline] Temp file cleaned up.", flush=True)
            except Exception as exc:
                log.warning("[Pipeline] Could not remove temp file %s: %s", temp_file_path, exc)

        # ── Stage 5: Product Intelligence ───────────────────────────────────
        t0 = time.time()
        log.info("[Pipeline] --- Stage 5: Product Intelligence ---")
        print("[Pipeline] --- Stage 5: Product Intelligence ---", flush=True)
        try:
            profile = self.product_intel_service.build_product_profile(
                barcode_data=barcode_data,
                product_lookup=product_lookup,
                ocr_data=ocr_data
            )
            log.info("[Pipeline] Product profile built OK.")
            print("[Pipeline] Product profile built OK.", flush=True)
        except Exception as exc:
            log.error("[Pipeline] Product Intelligence FAILED: %s", exc, exc_info=True)
            print(f"[Pipeline] ERROR Product Intelligence: {exc}. Using empty fallback.", flush=True)
            profile = self.product_intel_service.build_product_profile()
        execution_times["product_intelligence"] = time.time() - t0

        # ── Stage 6: Validation ──────────────────────────────────────────────
        t0 = time.time()
        log.info("[Pipeline] --- Stage 6: Validation ---")
        print("[Pipeline] --- Stage 6: Validation ---", flush=True)
        validation_res = None
        try:
            validation_res = self.validation_service.validate_product(profile)
            log.info("[Pipeline] Validation OK: status=%s score=%s",
                     getattr(validation_res, "overall_status", None),
                     getattr(validation_res, "overall_score", None))
            print(f"[Pipeline] Validation OK: status={getattr(validation_res, 'overall_status', None)}", flush=True)
        except Exception as exc:
            log.error("[Pipeline] Validation FAILED: %s", exc, exc_info=True)
            print(f"[Pipeline] ERROR Validation: {exc}", flush=True)
        execution_times["validation"] = time.time() - t0

        # ── Stage 7: Alert Engine ────────────────────────────────────────────
        t0 = time.time()
        log.info("[Pipeline] --- Stage 7: Alert Engine ---")
        print("[Pipeline] --- Stage 7: Alert Engine ---", flush=True)
        alerts_res = None
        try:
            if validation_res:
                alerts_res = self.alert_service.generate_alerts(validation_res)
                alert_count = len(alerts_res.alerts) if alerts_res and alerts_res.alerts else 0
                log.info("[Pipeline] Alert Engine OK: %d alerts.", alert_count)
                print(f"[Pipeline] Alert Engine OK: {alert_count} alerts.", flush=True)
            else:
                log.info("[Pipeline] Alert Engine skipped (no validation result).")
                print("[Pipeline] Alert Engine skipped (no validation result).", flush=True)
        except Exception as exc:
            log.error("[Pipeline] Alert Engine FAILED: %s", exc, exc_info=True)
            print(f"[Pipeline] ERROR Alert Engine: {exc}", flush=True)
        execution_times["alert_generation"] = time.time() - t0

        # ── Final Result ─────────────────────────────────────────────────────
        total_time = time.time() - start_total

        status = "FAILED"
        if validation_res:
            if validation_res.overall_status == "VALID":
                status = "SUCCESS"
            elif validation_res.overall_status == "WARNING":
                status = "PARTIAL_SUCCESS"

        # Apply user confidence and missing expiry gate (but still allow review)
        confidence = 0.0
        computed_flag = False
        if ocr_data:
            confidence = ocr_data.get("confidence", 0.0)
            computed_flag = bool(ocr_data.get("exp_computed", False))

        has_expiry = False
        has_mfg = False
        if profile and profile.expiry and profile.expiry.expiry_date:
            has_expiry = True
        if profile and profile.manufacturing and profile.manufacturing.manufacturing_date:
            has_mfg = True

        # If any dates found, set to PARTIAL_SUCCESS so operator can review manually
        if (has_expiry or has_mfg) and status == "FAILED":
            status = "PARTIAL_SUCCESS"
            log.info("[Pipeline] Dates found despite low confidence — upgrading status to PARTIAL_SUCCESS for manual review.")

        # If quality gate failed, still keep partial status if we have dates, else FAILED_QUALITY
        if quality_reason and status == "FAILED":
            status = "FAILED_QUALITY"

        if not has_expiry:
            log.warning("[Pipeline] Expiry date missing (confidence=%.2f, status=%s).", confidence, status)
        elif confidence < 0.20:
            log.warning("[Pipeline] Scan has expiry but overall OCR confidence %.2f is very low.", confidence)

        result = PipelineResult(
            **profile.model_dump(),
            validation=validation_res,
            alerts=alerts_res,
            status=status,
            execution_times=execution_times,
            total_time=total_time,
            exp_computed=computed_flag,
            ocr_blocks=ocr_blocks,
            reject_reason=quality_reason
        )

        log.info("[Pipeline] === COMPLETE: status=%s, total_time=%.2fs, computed=%s ===", status, total_time, computed_flag)
        print(f"[Pipeline] === COMPLETE: status={status}, time={total_time:.2f}s, computed={computed_flag} ===", flush=True)
        return result
