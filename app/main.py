"""FastAPI backend for PowerBI KPI Maker.

All uploaded files, cleaned CSVs, rejected/excluded audit CSVs, and SQLite databases
are stored on disk per session so heavy/large datasets never exhaust server RAM.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.file_handler import clean_to_storage, inspect_file, query_sample_rows
from app.kpi_engine import compute_dashboard_preview, parse_user_intent, suggest_kpis_and_questions
from app.licensing import (
    LICENSE_REQUIRED_FOR_EXPORT,
    activate_license_key,
    deactivate_license,
    get_license_status,
)
from app.models import CleaningConfig, IntentParseRequest, KPIConfigRequest
from app.pbip_generator import generate_pbip_zip

if getattr(sys, "frozen", False):
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    SESSIONS_DIR = LOCAL_APPDATA / "PowerBI KPI Maker" / "sessions"
else:
    BUNDLE_DIR = Path(__file__).resolve().parent.parent
    SESSIONS_DIR = BUNDLE_DIR / ".sessions"

ROOT_DIR = BUNDLE_DIR
STATIC_DIR = BUNDLE_DIR / "static"
SAMPLES_DIR = BUNDLE_DIR / "sample_data"
ASSETS_DIR = BUNDLE_DIR / "assets"
DOCS_COMMERCIAL_DIR = BUNDLE_DIR / "docs_commercial"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="PowerBI KPI Maker", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MB streaming chunks


def _session_dir(session_id: str) -> Path:
    if not re.match(r"^[a-f0-9]{12,32}$", session_id or ""):
        raise HTTPException(status_code=400, detail="Invalid session ID.")
    p = SESSIONS_DIR / session_id
    if not p.exists():
        raise HTTPException(status_code=404, detail="Session not found. Please upload your file again.")
    return p


def _read_meta(sdir: Path) -> Dict[str, Any]:
    meta_path = sdir / "meta.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Session metadata missing.")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def _write_meta(sdir: Path, meta: Dict[str, Any]) -> None:
    (sdir / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


@app.get("/", response_class=HTMLResponse)
async def root() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
async def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/api/license")
async def license_status() -> Dict[str, Any]:
    st = get_license_status()
    qr_path = _find_qr_image()
    st["has_qr"] = qr_path is not None
    return st


def _find_qr_image() -> Optional[Path]:
    for ext in ("png", "jpg", "jpeg", "webp"):
        p = ASSETS_DIR / f"payment_qr.{ext}"
        if p.exists():
            return p
    return None


@app.get("/api/license/qr")
async def license_qr() -> FileResponse:
    p = _find_qr_image()
    if p is None:
        raise HTTPException(status_code=404, detail="Payment QR image not yet configured.")
    return FileResponse(str(p))


class ActivateLicenseRequest(BaseModel):
    key: str


@app.post("/api/license/activate")
async def license_activate(req: ActivateLicenseRequest) -> JSONResponse:
    res = activate_license_key(req.key)
    status_code = 200 if res["ok"] else 400
    return JSONResponse(res, status_code=status_code)


@app.post("/api/license/deactivate")
async def license_deactivate() -> JSONResponse:
    return JSONResponse(deactivate_license())


@app.get("/api/docs/eula")
async def get_eula() -> Dict[str, str]:
    p = DOCS_COMMERCIAL_DIR / "EULA.txt"
    if not p.exists():
        return {"text": "End-User License Agreement (EULA.txt) will be bundled with the release installer."}
    return {"text": p.read_text(encoding="utf-8")}


@app.get("/api/hardware")
async def hardware_info() -> Dict[str, Any]:
    from app.accelerator import detect_hardware
    return detect_hardware()


class ComputeModeRequest(BaseModel):
    mode: str  # "auto" | "gpu" | "cpu"


@app.post("/api/compute-mode")
async def set_compute_mode(req: ComputeModeRequest) -> JSONResponse:
    from app.accelerator import set_compute_preference
    try:
        hw = set_compute_preference(req.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(hw)


@app.post("/api/install-gpu-stream")
async def install_gpu_stream() -> StreamingResponse:
    """Auto-install the matching CUDA CuPy wheel with live streaming progress."""
    from app.accelerator import install_gpu_package

    def work(emit: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
        return install_gpu_package(progress_cb=emit)

    return await _run_with_progress_stream(work)


@app.get("/api/samples")
async def list_samples() -> Dict[str, Any]:
    items = []
    if SAMPLES_DIR.exists():
        for p in sorted(SAMPLES_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() in (".csv", ".tsv", ".xlsx", ".xlsm"):
                items.append({
                    "filename": p.name,
                    "size_bytes": p.stat().st_size,
                    "type": p.suffix.lower().lstrip("."),
                    "description": (
                        "Multi-sheet Excel with title banner, merged cells, serial dates, currency formatting, formulas, #DIV/0! errors, duplicates & Grand Total row"
                        if "excel" in p.name.lower() or p.suffix.lower() == ".xlsx"
                        else "UTF-8 BOM CSV with currency strings, accounting negatives, mixed dates, N/A values, whitespace, duplicates & Grand Total row"
                    ),
                })
    return {"samples": items}


def _ndjson_line(obj: Dict[str, Any]) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


async def _run_with_progress_stream(worker_fn: Callable[[Callable[[Dict[str, Any]], None]], Dict[str, Any]]) -> StreamingResponse:
    """Run a heavy synchronous task in a worker thread while streaming live NDJSON % events."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    SENTINEL = object()

    def push_progress(ev: Dict[str, Any]) -> None:
        loop.call_soon_threadsafe(q.put_nowait, {"type": "progress", **ev})

    def runner() -> None:
        try:
            result = worker_fn(push_progress)
            loop.call_soon_threadsafe(q.put_nowait, {"type": "result", "data": result})
        except Exception as exc:
            loop.call_soon_threadsafe(q.put_nowait, {"type": "error", "detail": str(exc)})
        finally:
            loop.call_soon_threadsafe(q.put_nowait, SENTINEL)

    threading.Thread(target=runner, daemon=True).start()

    async def event_gen():
        while True:
            item = await q.get()
            if item is SENTINEL:
                break
            yield _ndjson_line(item)

    return StreamingResponse(
        event_gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/upload-raw")
async def upload_raw(file: UploadFile = File(...)) -> JSONResponse:
    """Stream raw CSV/Excel upload to disk first so the client can show exact upload %."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename.")
    ext = Path(file.filename).suffix.lower()
    if ext not in (".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".xltx", ".xls"):
        raise HTTPException(status_code=400, detail=f"Unsupported file type '{ext}'. Upload a CSV, TSV, or Excel (.xlsx/.xlsm) file.")

    session_id = uuid.uuid4().hex
    sdir = SESSIONS_DIR / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    raw_path = sdir / f"raw{ext}"

    bytes_written = 0
    try:
        with open(raw_path, "wb") as out:
            while True:
                chunk = await file.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
                bytes_written += len(chunk)
        if bytes_written == 0:
            raise ValueError("Uploaded file is empty.")
    except Exception as exc:
        shutil.rmtree(sdir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    meta = {
        "session_id": session_id,
        "original_filename": file.filename,
        "raw_path": str(raw_path),
        "bytes": bytes_written,
        "inspection": None,
        "cleaning": None,
        "cleaned_csv_path": None,
        "rejected_csv_path": None,
        "sqlite_path": None,
    }
    _write_meta(sdir, meta)
    return JSONResponse({"session_id": session_id, "filename": file.filename, "size_bytes": bytes_written})


class InspectStreamRequest(BaseModel):
    session_id: str
    sheet_name: Optional[str] = None
    header_row: Optional[int] = None


@app.post("/api/inspect-stream")
async def inspect_stream(req: InspectStreamRequest) -> StreamingResponse:
    sdir = _session_dir(req.session_id)
    meta = _read_meta(sdir)

    def work(emit: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
        inspection = inspect_file(
            Path(meta["raw_path"]),
            meta["original_filename"],
            sheet_name=req.sheet_name,
            header_row=req.header_row,
            progress_cb=emit,
        )
        meta["inspection"] = inspection
        _write_meta(sdir, meta)
        return {"session_id": req.session_id, "filename": meta["original_filename"], "inspection": inspection}

    return await _run_with_progress_stream(work)


@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)) -> JSONResponse:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename.")
    ext = Path(file.filename).suffix.lower()
    if ext not in (".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".xltx", ".xls"):
        raise HTTPException(status_code=400, detail=f"Unsupported file type '{ext}'. Upload a CSV, TSV, or Excel (.xlsx/.xlsm) file.")

    session_id = uuid.uuid4().hex
    sdir = SESSIONS_DIR / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    raw_path = sdir / f"raw{ext}"

    # Stream upload to disk in 1 MB chunks so heavy files don't spike RAM
    bytes_written = 0
    try:
        with open(raw_path, "wb") as out:
            while True:
                chunk = await file.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
                bytes_written += len(chunk)
        if bytes_written == 0:
            raise ValueError("Uploaded file is empty.")
        inspection = inspect_file(raw_path, file.filename)
    except Exception as exc:
        shutil.rmtree(sdir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    meta = {
        "session_id": session_id,
        "original_filename": file.filename,
        "raw_path": str(raw_path),
        "bytes": bytes_written,
        "inspection": inspection,
        "cleaning": None,
        "cleaned_csv_path": None,
        "rejected_csv_path": None,
        "sqlite_path": None,
    }
    _write_meta(sdir, meta)
    return JSONResponse({"session_id": session_id, "filename": file.filename, "inspection": inspection})


class LoadSampleRequest(BaseModel):
    filename: str


@app.post("/api/load-sample")
async def load_sample(req: LoadSampleRequest) -> JSONResponse:
    safe_name = Path(req.filename).name
    src = SAMPLES_DIR / safe_name
    if not src.exists():
        raise HTTPException(status_code=404, detail="Sample file not found.")

    session_id = uuid.uuid4().hex
    sdir = SESSIONS_DIR / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    raw_path = sdir / f"raw{src.suffix.lower()}"
    shutil.copyfile(src, raw_path)

    inspection = inspect_file(raw_path, safe_name)
    meta = {
        "session_id": session_id,
        "original_filename": safe_name,
        "raw_path": str(raw_path),
        "bytes": raw_path.stat().st_size,
        "inspection": inspection,
        "cleaning": None,
        "cleaned_csv_path": None,
        "rejected_csv_path": None,
        "sqlite_path": None,
    }
    _write_meta(sdir, meta)
    return JSONResponse({"session_id": session_id, "filename": safe_name, "inspection": inspection})


class ReinspectRequest(BaseModel):
    session_id: str
    sheet_name: Optional[str] = None
    header_row: Optional[int] = None


@app.post("/api/reinspect")
async def reinspect(req: ReinspectRequest) -> JSONResponse:
    sdir = _session_dir(req.session_id)
    meta = _read_meta(sdir)
    try:
        inspection = inspect_file(
            Path(meta["raw_path"]),
            meta["original_filename"],
            sheet_name=req.sheet_name,
            header_row=req.header_row,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    meta["inspection"] = inspection
    _write_meta(sdir, meta)
    return JSONResponse({"session_id": req.session_id, "inspection": inspection})


class CleanRequest(BaseModel):
    session_id: str
    config: CleaningConfig


@app.post("/api/clean-stream")
async def clean_stream(req: CleanRequest) -> StreamingResponse:
    sdir = _session_dir(req.session_id)
    meta = _read_meta(sdir)
    cleaned_csv = sdir / "cleaned_data.csv"
    rejected_csv = sdir / "excluded_rows.csv"
    sqlite_db = sdir / "session.db"

    def work(emit: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
        def _clean_cb(ev: Dict[str, Any]) -> None:
            emit({**ev, "percent": int(round(ev["percent"] * 0.90))})

        clean_info = clean_to_storage(
            Path(meta["raw_path"]),
            meta["original_filename"],
            req.config,
            cleaned_csv,
            sqlite_db,
            out_rejected_csv_path=rejected_csv,
            progress_cb=_clean_cb,
        )
        prev_ins = meta.get("inspection") or {}
        if prev_ins.get("active_sheet") != clean_info["sheet_name"] or prev_ins.get("header_row") != clean_info["header_row"]:
            meta["inspection"] = inspect_file(
                Path(meta["raw_path"]),
                meta["original_filename"],
                sheet_name=req.config.sheet_name,
                header_row=req.config.header_row,
            )
        meta["cleaning"] = clean_info
        meta["cleaned_csv_path"] = str(cleaned_csv)
        meta["rejected_csv_path"] = str(rejected_csv)
        meta["sqlite_path"] = str(sqlite_db)
        _write_meta(sdir, meta)

        emit({"stage": "Learning important KPIs & drivers from data", "percent": 94, "rows": clean_info["rows_after"], "detail": "Analyzing variance, trends & correlations"})
        sample_page = query_sample_rows(sqlite_db, clean_info["columns"], offset=0, limit=25)
        kpi_bundle = suggest_kpis_and_questions(clean_info["columns"], clean_info["rows_after"], sqlite_path=sqlite_db)
        emit({"stage": "Complete", "percent": 100, "rows": clean_info["rows_after"], "detail": f"{clean_info['rows_after']:,} rows verified & reconciled"})
        return {
            "session_id": req.session_id,
            "cleaning": clean_info,
            "sample": sample_page,
            "kpi_suggestions": kpi_bundle,
        }

    return await _run_with_progress_stream(work)


@app.post("/api/clean")
async def clean_dataset(req: CleanRequest) -> JSONResponse:
    sdir = _session_dir(req.session_id)
    meta = _read_meta(sdir)
    cleaned_csv = sdir / "cleaned_data.csv"
    rejected_csv = sdir / "excluded_rows.csv"
    sqlite_db = sdir / "session.db"

    try:
        clean_info = clean_to_storage(
            Path(meta["raw_path"]),
            meta["original_filename"],
            req.config,
            cleaned_csv,
            sqlite_db,
            out_rejected_csv_path=rejected_csv,
        )
        # Refresh inspection reference only if user changed sheet/header without re-scanning
        prev_ins = meta.get("inspection") or {}
        if prev_ins.get("active_sheet") != clean_info["sheet_name"] or prev_ins.get("header_row") != clean_info["header_row"]:
            meta["inspection"] = inspect_file(
                Path(meta["raw_path"]),
                meta["original_filename"],
                sheet_name=req.config.sheet_name,
                header_row=req.config.header_row,
            )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    meta["cleaning"] = clean_info
    meta["cleaned_csv_path"] = str(cleaned_csv)
    meta["rejected_csv_path"] = str(rejected_csv)
    meta["sqlite_path"] = str(sqlite_db)
    _write_meta(sdir, meta)

    sample_page = query_sample_rows(sqlite_db, clean_info["columns"], offset=0, limit=25)
    kpi_bundle = suggest_kpis_and_questions(clean_info["columns"], clean_info["rows_after"], sqlite_path=sqlite_db)
    return JSONResponse({
        "session_id": req.session_id,
        "cleaning": clean_info,
        "sample": sample_page,
        "kpi_suggestions": kpi_bundle,
    })


@app.get("/api/cleaned-rows/{session_id}")
async def get_cleaned_rows(
    session_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=200),
) -> JSONResponse:
    sdir = _session_dir(session_id)
    meta = _read_meta(sdir)
    if not meta.get("sqlite_path") or not meta.get("cleaning"):
        raise HTTPException(status_code=400, detail="Dataset has not been cleaned yet.")
    return JSONResponse(query_sample_rows(Path(meta["sqlite_path"]), meta["cleaning"]["columns"], offset=offset, limit=limit))


@app.post("/api/parse-intent")
async def parse_intent(req: IntentParseRequest) -> JSONResponse:
    sdir = _session_dir(req.session_id)
    meta = _read_meta(sdir)
    if not meta.get("cleaning"):
        raise HTTPException(status_code=400, detail="Please inspect and clean your data first.")
    res = parse_user_intent(req.prompt, meta["cleaning"]["columns"])
    return JSONResponse(res)


class PreviewRequest(BaseModel):
    config: KPIConfigRequest
    filters: Dict[str, str] = {}
    sort_col: Optional[str] = None
    sort_dir: str = "desc"
    table_offset: int = 0
    table_limit: int = 25


@app.post("/api/preview")
async def preview_dashboard(req: PreviewRequest) -> JSONResponse:
    sdir = _session_dir(req.config.session_id)
    meta = _read_meta(sdir)
    if not meta.get("sqlite_path") or not meta.get("cleaning"):
        raise HTTPException(status_code=400, detail="Please inspect and clean your data first.")
    preview = compute_dashboard_preview(
        Path(meta["sqlite_path"]),
        meta["cleaning"]["columns"],
        req.config,
        filters=req.filters,
        sort_col=req.sort_col,
        sort_dir=req.sort_dir,
        table_offset=req.table_offset,
        table_limit=req.table_limit,
    )
    return JSONResponse(preview)


@app.post("/api/export-pbip")
async def export_pbip(cfg: KPIConfigRequest) -> FileResponse:
    if LICENSE_REQUIRED_FOR_EXPORT and not get_license_status()["licensed"]:
        raise HTTPException(status_code=402, detail="License required: Activate your Pro license key to export Power BI (.pbip) projects.")
    sdir = _session_dir(cfg.session_id)
    meta = _read_meta(sdir)
    if not meta.get("cleaned_csv_path") or not meta.get("cleaning"):
        raise HTTPException(status_code=400, detail="Please inspect and clean your data first.")

    safe_name = re.sub(r'[<>:"/\\|?*]+', " ", (cfg.project_name or "KPI Dashboard")).strip() or "KPI Dashboard"
    zip_name = f"{safe_name}_PowerBI_Project.zip"
    zip_path = sdir / zip_name

    rej_path = Path(meta["rejected_csv_path"]) if meta.get("rejected_csv_path") else None
    insights_data = None
    if meta.get("sqlite_path") and Path(meta["sqlite_path"]).exists():
        pv = compute_dashboard_preview(Path(meta["sqlite_path"]), meta["cleaning"]["columns"], cfg)
        insights_data = pv.get("insights")
    generate_pbip_zip(
        zip_path,
        Path(meta["cleaned_csv_path"]),
        rej_path,
        meta["inspection"],
        meta["cleaning"],
        cfg,
        insights=insights_data,
    )
    return FileResponse(str(zip_path), media_type="application/zip", filename=zip_name)


@app.get("/api/download/{session_id}/{kind}")
async def download_data(session_id: str, kind: str) -> FileResponse:
    sdir = _session_dir(session_id)
    meta = _read_meta(sdir)
    if kind == "cleaned":
        if LICENSE_REQUIRED_FOR_EXPORT and not get_license_status()["licensed"]:
            raise HTTPException(status_code=402, detail="License required: Activate your Pro license key to download cleaned_data.csv.")
        p = Path(meta.get("cleaned_csv_path") or "")
        if not p.exists():
            raise HTTPException(status_code=404, detail="Cleaned CSV not found.")
        return FileResponse(str(p), media_type="text/csv", filename="cleaned_data.csv")
    if kind == "excluded":
        p = Path(meta.get("rejected_csv_path") or "")
        if not p.exists():
            raise HTTPException(status_code=404, detail="Excluded rows CSV not found.")
        return FileResponse(str(p), media_type="text/csv", filename="excluded_rows.csv")
    raise HTTPException(status_code=400, detail="Unknown download kind.")
