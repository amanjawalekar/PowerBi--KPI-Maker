"""Launch PowerBI KPI Maker with automatic dependency & NVIDIA GPU setup.

Usage:
  python run.py                  # Auto-installs missing packages (+ matching CuPy if NVIDIA GPU found)
  python run.py --no-gpu-install # Skip automatic CuPy GPU install
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys

CORE_PACKAGES = [
    ("fastapi", "fastapi>=0.115.0"),
    ("uvicorn", "uvicorn>=0.30.0"),
    ("multipart", "python-multipart>=0.0.12"),
    ("pydantic", "pydantic>=2.7.0"),
    ("numpy", "numpy>=1.26.0"),
]


def _ensure_core_packages() -> None:
    missing = [spec for mod, spec in CORE_PACKAGES if importlib.util.find_spec(mod) is None]
    if not missing:
        return
    print(f"  [Setup] Installing missing core packages: {', '.join(missing)}")
    subprocess.check_call([sys.executable, "-m", "pip", "install", *missing])


def _detect_nvidia_cuda_pkg() -> tuple[str | None, str | None, str | None]:
    if not shutil.which("nvidia-smi"):
        return None, None, None
    try:
        gpu_name = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            stderr=subprocess.DEVNULL,
            timeout=3,
            text=True,
        ).strip().splitlines()[0].strip()
        hdr = subprocess.check_output(["nvidia-smi"], stderr=subprocess.DEVNULL, timeout=3, text=True)
        m = re.search(r"CUDA(?:\s+UMD)?\s+Version:\s*(\d+\.\d+)", hdr)
        cuda_ver = m.group(1) if m else None
        cuda_major = int(cuda_ver.split(".")[0]) if cuda_ver else 12
        pkg = "cupy-cuda13x[ctk]" if cuda_major >= 13 else "cupy-cuda12x[ctk]"
        return gpu_name, cuda_ver, pkg
    except Exception:
        return None, None, None


def _ensure_gpu_package() -> None:
    if "--no-gpu-install" in sys.argv:
        return
    gpu_name, cuda_ver, pkg = _detect_nvidia_cuda_pkg()
    if not gpu_name or not pkg:
        return
    # Smoke-test CuPy directly so missing CUDA headers trigger [ctk] auto-repair!
    if importlib.util.find_spec("cupy") is not None:
        try:
            import cupy as cp  # type: ignore

            x = cp.arange(4, dtype=cp.float32)
            _ = float((x @ x).get())
            return
        except Exception as exc:
            print(f"  [Setup] CuPy is installed but failed CUDA header/kernel test ({exc}).")
            print(f"  [Setup] Installing CUDA toolkit headers via: {pkg}")
    else:
        print(f"  [Setup] Detected NVIDIA GPU: {gpu_name} (CUDA {cuda_ver or '?'})")
        print(f"  [Setup] Auto-installing {pkg} for GPU acceleration (pass --no-gpu-install to skip)...")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])
        print(f"  [Setup] {pkg} installed successfully!")
    except Exception as exc:
        print(f"  [Setup] Could not auto-install {pkg} ({exc}). Continuing safely with multi-core CPU + NumPy BLAS.")


if __name__ == "__main__":
    _ensure_core_packages()
    _ensure_gpu_package()

    import uvicorn

    print("\n  PowerBI KPI Maker running at: http://127.0.0.1:8765\n")
    uvicorn.run("app.main:app", host="127.0.0.1", port=8765, reload=False)
