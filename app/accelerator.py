"""Hardware auto-detection and CPU/GPU acceleration engine for PowerBI KPI Maker.

Gracefully uses the fastest available backend on the host machine:
- Multi-core CPU (ProcessPoolExecutor / ThreadPoolExecutor + Chan's parallel Welford merge)
- Vectorized BLAS matrix math (NumPy float64) for instant stats & correlation matrices
- Optional NVIDIA CUDA GPU acceleration (via CuPy if installed) with zero-crash fallback to CPU
"""

from __future__ import annotations

import importlib
import importlib.util
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from functools import lru_cache
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

import numpy as np

ComputeMode = Literal["auto", "gpu", "cpu"]

_PREF_LOCK = threading.Lock()
_COMPUTE_PREFERENCE: ComputeMode = "auto"

cp: Any = None
_HAS_CUPY = False
_GPU_ERROR: Optional[str] = None
_CUPY_PROBED = False


def _smoke_test_cupy(mod: Any) -> Tuple[bool, Optional[str]]:
    """Verify CuPy can actually compile & execute a kernel (catches missing CUDA headers!)."""
    try:
        if int(mod.cuda.runtime.getDeviceCount()) <= 0:
            return False, "No CUDA devices visible to CuPy."
        x = mod.arange(4, dtype=mod.float32)
        val = float((x @ x).get())
        if abs(val - 14.0) > 1e-4:
            return False, "Unexpected CUDA compute result."
        return True, None
    except Exception as exc:
        return False, str(exc)


def _ensure_cupy_probed() -> None:
    """Lazy, timeout-safe CuPy probe (never blocks module import on startup!)."""
    global cp, _HAS_CUPY, _GPU_ERROR, _CUPY_PROBED
    if _CUPY_PROBED:
        return
    _CUPY_PROBED = True
    # Run an isolated quick probe subprocess with a hard 5s timeout first so a wedged
    # CUDA driver or missing-header hang can never freeze the GUI or API server.
    if importlib.util.find_spec("cupy") is None:
        cp = None
        _HAS_CUPY = False
        _GPU_ERROR = None
        return
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import cupy as cp; x=cp.arange(4, dtype=cp.float32); assert abs(float((x@x).get())-14.0)<1e-4",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=6,
        )
        if proc.returncode != 0:
            cp = None
            _HAS_CUPY = False
            tail = (proc.stderr or proc.stdout or "CuPy smoke test failed.").strip().splitlines()
            _GPU_ERROR = tail[-1][:240] if tail else "CuPy smoke test failed."
            return
        mod = importlib.import_module("cupy")
        cp = mod
        _HAS_CUPY = True
        _GPU_ERROR = None
    except subprocess.TimeoutExpired:
        cp = None
        _HAS_CUPY = False
        _GPU_ERROR = "CUDA probe timed out (falling back safely to multi-core CPU)."
    except Exception as exc:
        cp = None
        _HAS_CUPY = False
        _GPU_ERROR = str(exc)


def refresh_gpu_status() -> bool:
    """Re-check/import CuPy dynamically (e.g., right after auto-installing it)."""
    global _CUPY_PROBED
    _CUPY_PROBED = False
    _ensure_cupy_probed()
    _static_hardware_probe.cache_clear()
    return _HAS_CUPY


def get_compute_preference() -> ComputeMode:
    with _PREF_LOCK:
        return _COMPUTE_PREFERENCE


def set_compute_preference(mode: str) -> Dict[str, Any]:
    global _COMPUTE_PREFERENCE
    m = (mode or "auto").lower().strip()
    if m not in ("auto", "gpu", "cpu"):
        raise ValueError("Compute mode must be 'auto', 'gpu', or 'cpu'.")
    with _PREF_LOCK:
        _COMPUTE_PREFERENCE = m  # type: ignore[assignment]
    return detect_hardware()


def _probe_nvidia_gpu() -> Optional[Dict[str, Any]]:
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            stderr=subprocess.DEVNULL,
            timeout=3,
            text=True,
        ).strip()
        if not out:
            return None
        first = out.splitlines()[0]
        parts = [p.strip() for p in first.split(",", 1)]
        cuda_ver = None
        try:
            hdr = subprocess.check_output(["nvidia-smi"], stderr=subprocess.DEVNULL, timeout=3, text=True)
            m = re.search(r"CUDA(?:\s+UMD)?\s+Version:\s*(\d+\.\d+)", hdr)
            if m:
                cuda_ver = m.group(1)
        except Exception:
            pass
        cuda_major = int(cuda_ver.split(".")[0]) if cuda_ver else 12
        pkg = "cupy-cuda13x[ctk]" if cuda_major >= 13 else "cupy-cuda12x[ctk]"
        return {
            "name": parts[0],
            "memory": parts[1] if len(parts) > 1 else "unknown",
            "cuda_version": cuda_ver,
            "recommended_pkg": pkg,
        }
    except Exception:
        return None


def install_gpu_package(progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """Automatically install the CUDA-matched CuPy wheel using pip and activate GPU immediately."""
    base = _static_hardware_probe()
    if not base["gpu_detected"]:
        return {"ok": False, "detail": "No NVIDIA GPU detected on this system.", "hardware": detect_hardware()}
    if base["gpu_ready"]:
        return {"ok": True, "detail": f"CUDA already active on {base['gpu_name']}.", "hardware": detect_hardware()}

    pkg = base.get("recommended_pkg") or "cupy-cuda12x"
    if progress_cb:
        progress_cb({"stage": f"Installing {pkg}", "percent": 15, "rows": 0, "detail": f"Downloading for {base['gpu_name']} (CUDA {base.get('cuda_version') or '?'})"})

    proc = subprocess.Popen(
        [sys.executable, "-m", "pip", "install", pkg],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    tail_lines: List[str] = []
    pct = 20
    if proc.stdout:
        for line in proc.stdout:
            clean = line.strip()
            if not clean:
                continue
            tail_lines.append(clean)
            if len(tail_lines) > 12:
                tail_lines.pop(0)
            if "Collecting" in clean:
                pct = max(pct, 30)
            elif "Downloading" in clean:
                pct = max(pct, 50)
            elif "Installing collected" in clean:
                pct = max(pct, 80)
            if progress_cb:
                progress_cb({"stage": f"Installing {pkg}", "percent": pct, "rows": 0, "detail": clean[:90]})
    rc = proc.wait()
    if rc != 0:
        return {
            "ok": False,
            "detail": f"pip install {pkg} exited with code {rc}. Last output: {' | '.join(tail_lines[-3:])}",
            "hardware": detect_hardware(),
        }

    ok = refresh_gpu_status()
    if progress_cb:
        progress_cb({"stage": "CUDA GPU activated" if ok else "Installed (restart may be needed)", "percent": 100, "rows": 0, "detail": base["gpu_name"] or ""})
    return {
        "ok": ok,
        "detail": (
            f"Successfully installed {pkg} and activated CUDA GPU compute on {base['gpu_name']}!"
            if ok
            else f"Installed {pkg}, but CUDA could not initialize automatically. Restart the app or check CUDA runtime."
        ),
        "hardware": detect_hardware(),
    }


@lru_cache(maxsize=1)
def _static_hardware_probe() -> Dict[str, Any]:
    cpu_cores = os.cpu_count() or 1
    recommended_workers = max(1, min(8, cpu_cores - 1 if cpu_cores > 2 else 1))
    gpu = _probe_nvidia_gpu()
    # Skip CuPy subprocess probe when running as a frozen PyInstaller executable
    if not getattr(sys, "frozen", False):
        _ensure_cupy_probed()
    rec_pkg = gpu["recommended_pkg"] if gpu else None
    return {
        "cpu_cores": cpu_cores,
        "workers": recommended_workers,
        "numpy_version": np.__version__,
        "gpu_detected": gpu is not None,
        "gpu_name": gpu["name"] if gpu else None,
        "gpu_memory": gpu["memory"] if gpu else None,
        "cuda_version": gpu["cuda_version"] if gpu else None,
        "recommended_pkg": rec_pkg,
        "gpu_ready": bool(_HAS_CUPY and gpu is not None),
        "gpu_error": _GPU_ERROR if not _HAS_CUPY else None,
        "install_command": f'pip install "{rec_pkg}"' if (gpu and not _HAS_CUPY and rec_pkg) else None,
    }


def detect_hardware() -> Dict[str, Any]:
    """Return live hardware capabilities + active user compute preference."""
    base = _static_hardware_probe()
    pref = get_compute_preference()
    gpu_ready = base["gpu_ready"]
    gpu_name = base["gpu_name"]
    workers = base["workers"]

    if pref == "cpu":
        effective = "cpu_numpy"
        mode_label = f"CPU ({workers} cores + NumPy)"
        gpu_note = (
            f"CPU mode selected by user ({gpu_name} left free)."
            if gpu_name
            else "CPU mode active (multi-core + NumPy BLAS)."
        )
    elif pref == "gpu":
        if gpu_ready:
            effective = "gpu_cupy"
            mode_label = f"GPU ({gpu_name})"
            gpu_note = f"CUDA GPU acceleration active via CuPy on {gpu_name}."
        elif base["gpu_detected"]:
            effective = "cpu_numpy"
            pkg = base.get("recommended_pkg") or "cupy-cuda12x"
            mode_label = f"CPU fallback ({gpu_name} needs {pkg})"
            gpu_note = (
                f"{gpu_name} ({base['gpu_memory']}, CUDA {base.get('cuda_version') or '?'}) detected, "
                f"but {pkg} is not installed yet. Click 'Install CUDA' or run 'pip install {pkg}'."
            )
        else:
            effective = "cpu_numpy"
            mode_label = f"CPU fallback (no NVIDIA GPU)"
            gpu_note = "No NVIDIA GPU detected; safely using multi-core CPU + NumPy BLAS."
    else:  # auto
        if gpu_ready:
            effective = "gpu_cupy"
            mode_label = f"Auto: GPU ({gpu_name})"
            gpu_note = f"Auto mode selected NVIDIA CUDA GPU ({gpu_name}) + {workers}-core CPU."
        elif base["gpu_detected"]:
            effective = "cpu_numpy"
            pkg = base.get("recommended_pkg") or "cupy-cuda12x"
            mode_label = f"Auto: {workers}-Core CPU"
            gpu_note = (
                f"{gpu_name} ({base['gpu_memory']}, CUDA {base.get('cuda_version') or '?'}) detected. "
                f"Click 'Install CUDA' to install {pkg} and offload matrix/correlation ops to GPU."
            )
        else:
            effective = "cpu_numpy"
            mode_label = f"Auto: {workers}-Core CPU"
            gpu_note = "Running fast multi-core CPU + NumPy BLAS."

    return {
        **base,
        "preference": pref,
        "effective_backend": effective,
        "gpu_compute_active": effective == "gpu_cupy",
        "gpu_note": gpu_note,
        "mode_label": mode_label,
    }


def compute_csv_byte_chunks(file_path: str, data_start_offset: int, file_size: int, num_chunks: int) -> List[Tuple[int, int]]:
    """Split a CSV file cleanly along newline boundaries so NO row is ever split across workers.

    Handles RFC-4180 basic safety by verifying newline boundary; caller disables parallel
    chunking if file contains multi-line quoted fields in head sample.
    """
    total = file_size - data_start_offset
    if num_chunks <= 1 or total < 1_048_576:
        return [(data_start_offset, file_size)]

    target_size = total // num_chunks
    chunks: List[Tuple[int, int]] = []
    pos = data_start_offset

    with open(file_path, "rb") as f:
        while pos < file_size:
            end = pos + target_size
            if end >= file_size:
                chunks.append((pos, file_size))
                break
            f.seek(end)
            # Advance to end of current line so chunk ends cleanly on '\n'
            f.readline()
            new_end = f.tell()
            if new_end <= pos or new_end >= file_size:
                chunks.append((pos, file_size))
                break
            chunks.append((pos, new_end))
            pos = new_end
    return chunks


def chan_merge_welford(
    n_a: int, mean_a: float, m2_a: float,
    n_b: int, mean_b: float, m2_b: float,
) -> Tuple[int, float, float]:
    """Mathematically exact parallel merge of two Welford variance accumulators (Chan et al.)."""
    if n_a == 0:
        return n_b, mean_b, m2_b
    if n_b == 0:
        return n_a, mean_a, m2_a
    n = n_a + n_b
    delta = mean_b - mean_a
    mean = mean_a + delta * (n_b / n)
    m2 = m2_a + m2_b + (delta * delta) * (n_a * n_b / n)
    return n, mean, m2


def vectorized_correlation_matrix(
    columns_data: Dict[str, List[Optional[float]]],
    preference: Optional[str] = None,
) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], str]:
    """Compute exact pairwise Pearson correlation + containment matrix using GPU (CuPy) or NumPy BLAS.

    Honors user preference ('auto' | 'gpu' | 'cpu').
    Returns (results_map[(col_a, col_b)] = {'n': int, 'r': float, 'a_le_b_frac': float}, backend_used).
    """
    names = list(columns_data.keys())
    k = len(names)
    if k < 2:
        return {}, "cpu"

    n_rows = len(columns_data[names[0]])
    if n_rows < 5:
        return {}, "cpu"

    pref = (preference or get_compute_preference()).lower().strip()
    try_gpu = _HAS_CUPY and (pref == "gpu" or (pref == "auto" and n_rows >= 2000))

    # Build float64 matrix (NaN for missing values)
    mat_np = np.empty((n_rows, k), dtype=np.float64)
    for j, nm in enumerate(names):
        arr = columns_data[nm]
        mat_np[:, j] = [np.nan if v is None else float(v) for v in arr]

    backend = "cpu_numpy"
    xp = np
    mat = mat_np
    if try_gpu:
        try:
            mat = cp.asarray(mat_np)
            xp = cp
            backend = "gpu_cupy"
        except Exception:
            mat = mat_np
            xp = np
            backend = "cpu_numpy"

    valid = ~xp.isnan(mat)
    # Fast path when no NaNs exist: single GEMM correlation!
    results: Dict[Tuple[str, str], Dict[str, Any]] = {}
    if bool(xp.all(valid)):
        means = mat.mean(axis=0)
        centered = mat - means
        norms = xp.sqrt(xp.sum(centered * centered, axis=0))
        cov = centered.T @ centered
        if backend == "gpu_cupy":
            cov_cpu = cp.asnumpy(cov)
            norms_cpu = cp.asnumpy(norms)
        else:
            cov_cpu = cov
            norms_cpu = norms
        abs_mat = np.abs(mat_np)
        for i in range(k):
            for j in range(i + 1, k):
                den = norms_cpu[i] * norms_cpu[j]
                r = float(cov_cpu[i, j] / den) if den > 1e-12 else 0.0
                r = max(-1.0, min(1.0, r))
                a_le_b = float(np.mean(abs_mat[:, i] <= abs_mat[:, j] * 1.0001))
                results[(names[i], names[j])] = {"n": n_rows, "r": r, "a_le_b_frac": a_le_b}
    else:
        # Pairwise valid mask on CPU/NumPy (still fully vectorized & exact!)
        abs_mat = np.abs(mat_np)
        valid_np = ~np.isnan(mat_np)
        for i in range(k):
            for j in range(i + 1, k):
                mask = valid_np[:, i] & valid_np[:, j]
                cnt = int(np.sum(mask))
                if cnt < 5:
                    results[(names[i], names[j])] = {"n": cnt, "r": 0.0, "a_le_b_frac": 0.0}
                    continue
                x = mat_np[mask, i]
                y = mat_np[mask, j]
                xc = x - x.mean()
                yc = y - y.mean()
                den = math.sqrt(float(np.dot(xc, xc)) * float(np.dot(yc, yc)))
                r = float(np.dot(xc, yc) / den) if den > 1e-12 else 0.0
                r = max(-1.0, min(1.0, r))
                a_le_b = float(np.mean(abs_mat[mask, i] <= abs_mat[mask, j] * 1.0001))
                results[(names[i], names[j])] = {"n": cnt, "r": r, "a_le_b_frac": a_le_b}

    return results, backend
