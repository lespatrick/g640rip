"""FastAPI-based Local Web Dashboard for Canon G640 micro-RIP."""

import asyncio
import base64
import io
import os
import struct
import time
from typing import List, Optional
from fastapi import FastAPI, File, Form, Request, Response, UploadFile, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
import uvicorn

from ..transport.constants import CANON_MEDIA_TYPES, PAPER_SIZES, PRINT_QUALITY_DRAFT, PRINT_QUALITY_HIGH, PRINT_QUALITY_NORMAL
from ..transport.discovery import discover_canon_printers, PrinterInfo
from ..transport.ipp_client import IPPClient
from ..raster.urf_encoder import encode_image_to_urf
from ..color.engine import ColorEngine
from ..color.ink_limit import InkLimiter
from ..color.lcms2_capi import INTENT_RELATIVE_COLORIMETRIC, INTENT_PERCEPTUAL
from ..color.soft_proof import SoftProofEngine, get_display_profile_path
from ..calibration import (
    CalibrationStep,
    audit_icc_profile,
    build_icc_from_scan,
    check_argyll_tools,
    create_session,
    list_sessions,
    load_session,
    refine_icc_from_residuals,
    save_session,
    verify_printed_scan,
)

app = FastAPI(title="Canon G640 Micro-RIP Dashboard", version="1.0.0")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def list_system_icc_profiles() -> List[dict]:
    """Scan macOS system and user ColorSync profile directories."""
    paths = [
        "/Library/ColorSync/Profiles",
        "/System/Library/ColorSync/Profiles",
        os.path.expanduser("~/Library/ColorSync/Profiles"),
        os.path.abspath("./profiles"),
    ]
    profiles = []
    seen = set()
    for base in paths:
        if not os.path.exists(base):
            continue
        for root, _, files in os.walk(base):
            for f in files:
                if f.lower().endswith((".icc", ".icm")):
                    full_p = os.path.join(root, f)
                    if f not in seen:
                        seen.add(f)
                        profiles.append({
                            "name": os.path.splitext(f)[0],
                            "filename": f,
                            "path": full_p,
                        })
    profiles.sort(key=lambda x: x["name"])
    return profiles


@app.get("/", response_class=HTMLResponse)
async def get_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        with open(index_file, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>Canon G640 Micro-RIP UI</h1><p>Static index.html missing.</p>"


@app.get("/api/printers")
async def get_printers():
    data = []
    if os.environ.get("G640_AIRPRINT_MOCK") == "1":
        port = os.environ.get("G640_PORT", "8640")
        data.append({
            "name": "Canon G640 AirPrint Mock",
            "host": "127.0.0.1",
            "ip": "127.0.0.1",
            "ipp_url": f"ipp://127.0.0.1:{port}/ipp/print",
            "formats": ["image/urf", "image/pwg-raster"],
            "urf": {"version": "1.4", "quality": "3-5", "resolution": "600"},
        })
    printers = discover_canon_printers(timeout_sec=2.0)
    for p in printers:
        data.append({
            "name": p.name,
            "host": p.host,
            "ip": p.ip_address,
            "ipp_url": p.ipp_url,
            "formats": p.formats,
            "urf": p.urf_features,
        })
    return {"printers": data}


@app.get("/api/profiles")
async def get_profiles():
    system_profs = list_system_icc_profiles()
    native_opt = {
        "name": "Native sRGB (Canon Factory ChromaLife100+ Engine)",
        "filename": "none",
        "path": "none",
    }
    return {"profiles": [native_opt] + system_profs}


@app.get("/api/profiles/download")
async def download_profile(filename: str):
    """Download an ICC profile by filename from known profile or targets directories."""
    safe_name = os.path.basename(filename)
    if not safe_name.lower().endswith((".icc", ".icm")):
        raise HTTPException(status_code=400, detail="Invalid ICC profile filename")

    for p in list_system_icc_profiles():
        if p["filename"] == safe_name and os.path.exists(p["path"]):
            return FileResponse(
                p["path"],
                media_type="application/vnd.iccprofile",
                filename=safe_name,
            )

    targets_candidate = os.path.join(os.path.abspath("./targets"), safe_name)
    if os.path.exists(targets_candidate):
        return FileResponse(
            targets_candidate,
            media_type="application/vnd.iccprofile",
            filename=safe_name,
        )

    raise HTTPException(status_code=404, detail=f"ICC profile not found: {safe_name}")


@app.get("/api/media-options")
async def get_media_options():
    # Standard sizes without 10x15, with 4x6 as default
    sizes = [p for p in ["4x6", "A4", "5x7", "A5", "Letter"] if p in PAPER_SIZES]
    return {
        "media_types": CANON_MEDIA_TYPES,
        "paper_sizes": sizes,
        "qualities": ["high", "normal", "draft"],
        "show_advanced_framing": os.environ.get("G640_SHOW_ADVANCED_FRAMING", "0") == "1",
    }


@app.post("/api/proof")
async def post_proof(
    file: UploadFile = File(...),
    paper_profile_path: str = Form(...),
    simulate_paper_white: bool = Form(False),
    intent: str = Form("perceptual"),
    contrast: float = Form(0.0),
):
    """Generate soft proof and gamut warning preview."""
    contents = await file.read()
    try:
        orig_img = Image.open(io.BytesIO(contents)).convert("RGB")
        # For screen soft proof preview, cap to 1600px for real-time LittleCMS2 responsiveness
        if orig_img.width > 1600 or orig_img.height > 1600:
            orig_img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid image file: {e}")

    # Apply photographic contrast boost if configured
    if abs(contrast) >= 1e-4:
        orig_img = ColorEngine.apply_contrast_curve(orig_img, contrast)

    # Encode to Base64 JPEG/PNG for instant Web display
    def to_b64(img: Image.Image) -> str:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    if paper_profile_path in ("none", "", None):
        # Native sRGB mode: no proof transform needed
        b64_orig = to_b64(orig_img)
        return {
            "original_preview": b64_orig,
            "proof_preview": b64_orig,
            "gamut_preview": b64_orig,
            "out_of_gamut_percent": 0.0,
        }

    if not os.path.exists(paper_profile_path):
        raise HTTPException(status_code=400, detail="Specified paper profile does not exist.")

    proof_intent = INTENT_PERCEPTUAL if intent == "perceptual" else INTENT_RELATIVE_COLORIMETRIC

    # Generate soft proof
    engine = SoftProofEngine(
        paper_profile_path=paper_profile_path,
        simulate_paper_white=simulate_paper_white,
    )
    proof_img = engine.render_soft_proof(orig_img, intent=proof_intent)
    gamut_img, mask = engine.render_gamut_warning(orig_img)
    gamut_pct = round(float((mask.sum() / mask.size) * 100.0), 2)

    return {
        "original_preview": to_b64(orig_img),
        "proof_preview": to_b64(proof_img),
        "gamut_preview": to_b64(gamut_img),
        "out_of_gamut_percent": gamut_pct,
    }


@app.post("/api/export-raster")
async def post_export_raster(
    file: UploadFile = File(...),
    mode: str = Form("production"),
    paper_profile_path: Optional[str] = Form(None),
    media_type: str = Form("glossy"),
    paper_size: str = Form("4x6"),
    quality: str = Form("high"),
    ink_limit: float = Form(1.0),
    contrast: float = Form(0.0),
    borderless: bool = Form(True),
    fit_mode: str = Form("compensate"),
    bleed_pct: float = Form(0.0),
    comp_x_pct: float = Form(0.0),
    comp_y_pct: float = Form(3.5),
    scale_x_pct: float = Form(-3.5),
    scale_y_pct: float = Form(-5.0),
    offset_x_pct: float = Form(0.82),
    offset_y_pct: float = Form(1.41),
    intent: str = Form("rel_col"),
):
    """Generate raw URF stream and return as downloadable file."""
    contents = await file.read()
    try:
        img = Image.open(io.BytesIO(contents)).convert("RGB")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid image file: {e}")

    qual_val = PRINT_QUALITY_HIGH if quality == "high" else (PRINT_QUALITY_DRAFT if quality == "draft" else PRINT_QUALITY_NORMAL)
    use_intent = INTENT_PERCEPTUAL if intent == "perceptual" else INTENT_RELATIVE_COLORIMETRIC
    prof_path = None if paper_profile_path in ("none", "", None, "None") else paper_profile_path

    if mode == "target":
        engine = ColorEngine()
        processed_img = engine.process_calibration_target(img, page_size_name=paper_size, dpi=600)
    else:
        limiter = InkLimiter(max_total_ink=ink_limit)
        engine = ColorEngine(
            paper_profile_path=prof_path,
            ink_limiter=limiter,
            contrast=contrast,
            intent=use_intent,
            use_bpc=True,
        )
        processed_img = engine.process_production_image(
            img,
            page_size_name=paper_size,
            borderless=borderless,
            fit_mode=fit_mode,
            bleed_pct=bleed_pct,
            comp_x_pct=comp_x_pct,
            comp_y_pct=comp_y_pct,
            offset_x_pct=offset_x_pct,
            offset_y_pct=offset_y_pct,
            scale_x_pct=scale_x_pct,
            scale_y_pct=scale_y_pct,
            contrast=contrast,
        )

    urf_bytes = encode_image_to_urf(processed_img, dpi=600, quality=qual_val)
    from fastapi.responses import Response
    return Response(
        content=urf_bytes,
        media_type="image/urf",
        headers={"Content-Disposition": f"attachment; filename=raw_raster_{file.filename}.urf"},
    )


@app.post("/api/print")
async def post_print(
    file: UploadFile = File(...),
    printer_uri: str = Form(...),
    mode: str = Form("production"),  # "production" or "target"
    paper_profile_path: Optional[str] = Form(None),
    media_type: str = Form("glossy"),
    paper_size: str = Form("4x6"),
    quality: str = Form("high"),
    ink_limit: float = Form(1.0),
    contrast: float = Form(0.0),
    backend: str = Form("cups_raw"),
    borderless: bool = Form(True),
    fit_mode: str = Form("compensate"),
    bleed_pct: float = Form(0.0),
    comp_x_pct: float = Form(0.0),
    comp_y_pct: float = Form(3.5),
    scale_x_pct: float = Form(-3.5),
    scale_y_pct: float = Form(-5.0),
    offset_x_pct: float = Form(0.82),
    offset_y_pct: float = Form(1.41),
    intent: str = Form("rel_col"),
):
    """Execute raw IPP Print-Job directly to printer."""
    contents = await file.read()
    try:
        img = Image.open(io.BytesIO(contents)).convert("RGB")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid image file: {e}")

    # Quality enum
    qual_val = PRINT_QUALITY_HIGH if quality == "high" else (PRINT_QUALITY_DRAFT if quality == "draft" else PRINT_QUALITY_NORMAL)
    use_intent = INTENT_PERCEPTUAL if intent == "perceptual" else INTENT_RELATIVE_COLORIMETRIC
    prof_path = None if paper_profile_path in ("none", "", None, "None") else paper_profile_path
    canon_media = CANON_MEDIA_TYPES.get(media_type.lower(), media_type)
    page_spec = PAPER_SIZES.get(paper_size, PAPER_SIZES["4x6"])

    if mode == "target":
        # Calibration Target Mode (1:1 zero color management)
        engine = ColorEngine()
        processed_img = engine.process_calibration_target(img, page_size_name=paper_size, dpi=600)
        job_title = f"ArgyllTarget-{file.filename}"
    else:
        # Production Mode
        limiter = InkLimiter(max_total_ink=ink_limit)
        engine = ColorEngine(
            paper_profile_path=prof_path,
            ink_limiter=limiter,
            contrast=contrast,
            intent=use_intent,
            use_bpc=True,
        )
        processed_img = engine.process_production_image(
            img,
            page_size_name=paper_size,
            borderless=borderless,
            fit_mode=fit_mode,
            bleed_pct=bleed_pct,
            comp_x_pct=comp_x_pct,
            comp_y_pct=comp_y_pct,
            offset_x_pct=offset_x_pct,
            offset_y_pct=offset_y_pct,
            scale_x_pct=scale_x_pct,
            scale_y_pct=scale_y_pct,
            contrast=contrast,
        )
        job_title = f"G640RIP-{file.filename}"

    # Encode URF
    urf_bytes = encode_image_to_urf(processed_img, dpi=600, quality=qual_val)

    # Dispatch directly via IPP / CUPS raw spooler
    client = IPPClient(printer_uri=printer_uri, timeout_sec=600.0)
    try:
        resp = await asyncio.to_thread(
            client.print_job,
            raster_data=urf_bytes,
            document_format="image/urf",
            job_name=job_title,
            media=page_spec["media_name"],
            media_type=canon_media,
            print_quality=qual_val,
            backend=backend,
            borderless=borderless,
        )
        return {"status": "success", "message": "Job dispatched successfully", "resp": resp}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Print failed: {e}")


@app.post("/api/cancel")
async def post_cancel(
    printer_uri: Optional[str] = Form(None),
    job_id: Optional[int] = Form(None),
):
    """Cancel active print job or purge all queue jobs."""
    target_uri = printer_uri or "ipp://192.168.0.41:631/ipp/print"
    client = IPPClient(printer_uri=target_uri, timeout_sec=10.0)
    res = client.cancel_job(job_id=job_id)
    return res


@app.get("/api/jobs")
async def get_jobs():
    """List current active jobs from CUPS / lpstat."""
    import subprocess
    try:
        out = subprocess.check_output(["lpstat", "-o"], text=True)
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        return {"jobs": lines}
    except Exception:
        return {"jobs": []}


# ---------------------------------------------------------------------------
# Calibration Wizard API
# ---------------------------------------------------------------------------


@app.get("/api/calibration/tools")
async def get_calibration_tools():
    return {"tools": check_argyll_tools()}


@app.get("/api/calibration/sessions")
async def get_calibration_sessions():
    return {"sessions": [s.to_dict() for s in list_sessions()]}


@app.post("/api/calibration/sessions")
async def create_calibration_session(
    paper_name: str = Form("Canon_G640_10x15_Glossy2"),
    media_type: str = Form("glossy"),
    paper_size: str = Form("4x6"),
    target_type: str = Form("80p"),
    strength: float = Form(1.0),
    bias_factor: float = Form(0.50),
    warmth: float = Form(0.0),
    ink_limit: float = Form(1.0),
    dry_minutes: int = Form(20),
    printer_uri: Optional[str] = Form(None),
):
    sess = create_session(
        paper_name=paper_name,
        media_type=media_type,
        paper_size=paper_size,
        target_type=target_type,
        strength=strength,
        bias_factor=bias_factor,
        warmth=warmth,
        ink_limit=ink_limit,
        dry_minutes=dry_minutes,
        printer_uri=printer_uri,
    )
    return {"session": sess.to_dict()}


@app.get("/api/calibration/sessions/{session_id}")
async def get_calibration_session(session_id: str):
    try:
        sess = load_session(session_id)
        return {"session": sess.to_dict()}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Calibration session not found")


@app.get("/api/calibration/sessions/{session_id}/download-icc")
async def download_session_icc(session_id: str):
    """Download the current ICC profile generated in a calibration session."""
    try:
        sess = load_session(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Calibration session not found")

    icc_path = sess.current_icc_path or sess.installed_icc_path
    if not icc_path or not os.path.exists(icc_path):
        raise HTTPException(status_code=404, detail="No ICC profile available for this session")

    return FileResponse(
        icc_path,
        media_type="application/vnd.iccprofile",
        filename=os.path.basename(icc_path),
    )


def _dispatch_calibration_print(
    image_path: str,
    paper_size: str,
    media_type: str,
    printer_uri: str,
    backend: str,
    icc_profile_path: Optional[str] = None,
) -> dict:
    if not os.path.exists(image_path):
        raise HTTPException(status_code=404, detail=f"Target image not found: {image_path}")
    img = Image.open(image_path).convert("RGB")
    if icc_profile_path is None:
        engine = ColorEngine()
        processed = engine.process_calibration_target(img, page_size_name=paper_size, dpi=600)
        job_title = f"G640-Target-{os.path.basename(image_path)}"
    else:
        engine = ColorEngine(
            paper_profile_path=icc_profile_path,
            intent=INTENT_RELATIVE_COLORIMETRIC,
            use_bpc=True,
        )
        processed = engine.process_production_image(
            img,
            page_size_name=paper_size,
            borderless=False,
            fit_mode="fit",
        )
        job_title = f"G640-Verify-{os.path.basename(icc_profile_path)}"

    urf_bytes = encode_image_to_urf(processed, dpi=600, quality=PRINT_QUALITY_HIGH)
    canon_media = CANON_MEDIA_TYPES.get(media_type.lower(), media_type)
    page_spec = PAPER_SIZES.get(paper_size, PAPER_SIZES["4x6"])
    client = IPPClient(printer_uri=printer_uri, timeout_sec=600.0)
    return client.print_job(
        raster_data=urf_bytes,
        document_format="image/urf",
        job_name=job_title,
        media=page_spec["media_name"],
        media_type=canon_media,
        print_quality=PRINT_QUALITY_HIGH,
        backend=backend,
        borderless=False,
    )


@app.post("/api/calibration/sessions/{session_id}/print-target")
async def print_calibration_target_step(
    session_id: str,
    printer_uri: str = Form(...),
    backend: str = Form("cups_raw"),
):
    from datetime import datetime, timezone

    try:
        sess = load_session(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Calibration session not found")

    try:
        resp = await asyncio.to_thread(
            _dispatch_calibration_print,
            sess.target_image_path,
            paper_size=sess.paper_size,
            media_type=sess.media_type,
            printer_uri=printer_uri,
            backend=backend,
            icc_profile_path=None,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Target print failed: {e}")

    sess.printer_uri = printer_uri
    sess.printed_at = datetime.now(timezone.utc).isoformat()
    sess.step = CalibrationStep.TARGET_PRINTED.value
    save_session(sess)
    return {"status": "success", "session": sess.to_dict(), "resp": resp}


@app.post("/api/calibration/sessions/{session_id}/build")
async def build_calibration_profile_step(
    session_id: str,
    scan_file: UploadFile = File(...),
    strength: Optional[float] = Form(None),
    bias_factor: Optional[float] = Form(None),
    warmth: Optional[float] = Form(None),
    ink_limit: Optional[float] = Form(None),
):
    try:
        sess = load_session(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Calibration session not found")

    scans_dir = os.path.join("targets", "scans")
    os.makedirs(scans_dir, exist_ok=True)
    ext = os.path.splitext(scan_file.filename or "scan.tif")[1] or ".tif"
    scan_path = os.path.join(scans_dir, f"{sess.session_id}_initial{ext}")
    with open(scan_path, "wb") as f:
        f.write(await scan_file.read())

    if strength is not None:
        sess.strength = strength
    if bias_factor is not None:
        sess.bias_factor = bias_factor
    if warmth is not None:
        sess.warmth = warmth
    if ink_limit is not None:
        sess.ink_limit = ink_limit

    try:
        build_res = build_icc_from_scan(
            scan_path=scan_path,
            ti2_path=sess.ti2_path,
            base_name=sess.paper_name,
            strength=sess.strength,
            bias_factor=sess.bias_factor,
            warmth=sess.warmth,
            ink_limit=sess.ink_limit,
        )
        audit = audit_icc_profile(build_res.icc_path, build_res.ti3_path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Profile build failed: {e}")

    sess.scan_path = scan_path
    sess.overlay_path = build_res.overlay_path
    sess.current_ti3_path = build_res.ti3_path
    sess.current_icc_path = build_res.icc_path
    sess.installed_icc_path = build_res.installed_icc_path
    sess.iterations.append({"iteration": 0, "type": "initial", "audit": audit.to_dict()})
    sess.step = CalibrationStep.PROFILE_BUILT.value
    save_session(sess)

    overlay_b64 = None
    if build_res.overlay_path and os.path.exists(build_res.overlay_path):
        with open(build_res.overlay_path, "rb") as f:
            overlay_b64 = base64.b64encode(f.read()).decode("utf-8")

    return {
        "status": "success",
        "session": sess.to_dict(),
        "audit": audit.to_dict(),
        "overlay_b64": overlay_b64,
    }


@app.post("/api/calibration/sessions/{session_id}/verify-print")
async def print_verification_target_step(
    session_id: str,
    printer_uri: str = Form(...),
    backend: str = Form("cups_raw"),
):
    try:
        sess = load_session(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Calibration session not found")
    if not sess.current_icc_path:
        raise HTTPException(status_code=400, detail="No ICC profile built yet for this session")

    try:
        resp = await asyncio.to_thread(
            _dispatch_calibration_print,
            sess.target_image_path,
            paper_size=sess.paper_size,
            media_type=sess.media_type,
            printer_uri=printer_uri,
            backend=backend,
            icc_profile_path=sess.current_icc_path,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Verification print failed: {e}")

    sess.step = CalibrationStep.VERIFY_PRINTED.value
    save_session(sess)
    return {"status": "success", "session": sess.to_dict(), "resp": resp}


@app.post("/api/calibration/sessions/{session_id}/refine")
async def refine_calibration_profile_step(
    session_id: str,
    scan_file: UploadFile = File(...),
    rate: float = Form(0.60),
):
    try:
        sess = load_session(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Calibration session not found")
    if not sess.current_ti3_path:
        raise HTTPException(status_code=400, detail="No base .ti3 file available for refinement")

    scans_dir = os.path.join("targets", "scans")
    os.makedirs(scans_dir, exist_ok=True)
    ext = os.path.splitext(scan_file.filename or "verify.tif")[1] or ".tif"
    iter_idx = len(sess.iterations)
    ver_scan_path = os.path.join(scans_dir, f"{sess.session_id}_verify_iter{iter_idx}{ext}")
    with open(ver_scan_path, "wb") as f:
        f.write(await scan_file.read())

    residuals_path = os.path.join("targets", f"{sess.session_id}_residuals_iter{iter_idx}.json")
    try:
        ver_res = verify_printed_scan(ver_scan_path, ti2_path=sess.ti2_path, out_json_path=residuals_path)
        ref_res = refine_icc_from_residuals(
            base_ti3_path=sess.current_ti3_path,
            residuals_data=ver_res.raw_data,
            rate=rate,
        )
        audit = audit_icc_profile(ref_res.icc_path, ref_res.ti3_path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Refinement failed: {e}")

    sess.current_ti3_path = ref_res.ti3_path
    sess.current_icc_path = ref_res.icc_path
    sess.installed_icc_path = ref_res.installed_icc_path
    sess.iterations.append({
        "iteration": iter_idx,
        "type": "refinement",
        "closed_loop": ver_res.to_dict(),
        "audit": audit.to_dict(),
    })
    save_session(sess)

    return {
        "status": "success",
        "session": sess.to_dict(),
        "closed_loop": ver_res.to_dict(),
        "audit": audit.to_dict(),
    }


@app.post("/ipp/print")
async def mock_ipp_print(request: Request):
    """Built-in AirPrint / IPP 2.0 mock endpoint for testing without physical printer."""
    from ..transport.ipp_client import (
        IPPMessage,
        IPP_VERSION_2_0,
        TAG_CHARSET,
        TAG_INTEGER,
        TAG_NATURAL_LANGUAGE,
    )

    body = await request.body()
    req_id = 1
    if len(body) >= 8:
        req_id = struct.unpack(">I", body[4:8])[0]

    # Extract trailing UNIRAST (URF) payload if present
    urf_idx = body.find(b"UNIRAST")
    saved_path = None
    if urf_idx != -1:
        mock_dir = os.path.join("targets", "mock_jobs")
        os.makedirs(mock_dir, exist_ok=True)
        ts = int(time.time() * 1000)
        saved_path = os.path.join(mock_dir, f"mock_job_{ts}.urf")
        with open(saved_path, "wb") as f:
            f.write(body[urf_idx:])

    resp = IPPMessage(version=IPP_VERSION_2_0, operation_or_status=0x0000, request_id=req_id)
    resp.add_operation_attr(TAG_CHARSET, "attributes-charset", "utf-8")
    resp.add_operation_attr(TAG_NATURAL_LANGUAGE, "attributes-natural-language", "en-us")
    resp.add_job_attr(TAG_INTEGER, "job-id", int(time.time()) % 100000)
    resp.add_job_attr(TAG_INTEGER, "job-state", 9)  # completed

    return Response(content=resp.encode(), media_type="application/ipp")


@app.get("/api/mock-jobs")
async def list_mock_jobs():
    """List URF jobs captured by the AirPrint mock."""
    mock_dir = os.path.join("targets", "mock_jobs")
    if not os.path.exists(mock_dir):
        return {"jobs": []}
    files = sorted(
        [f for f in os.listdir(mock_dir) if f.endswith(".urf")],
        reverse=True,
    )
    return {
        "jobs": [
            {"filename": f, "size_bytes": os.path.getsize(os.path.join(mock_dir, f))}
            for f in files
        ]
    }


def start_server(host: str = "127.0.0.1", port: int = 8640):
    """Entrypoint to run uvicorn server."""
    os.environ["G640_PORT"] = str(port)
    uvicorn.run(app, host=host, port=port, log_level="info")

