"""Offline asymmetric (Ed25519) license verification for PowerBI KPI Maker.

Only the 32-byte PUBLIC key is embedded here — the private signing key stays
strictly inside `seller_tools/private_key.hex` and is NEVER bundled into the .exe
or installer.

Implements pure-Python RFC 8032 Ed25519 verification with zero external dependencies.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import platform
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# --- Commercial Configuration (customize brand/pricing/support here!) ---
APP_NAME = "PowerBI KPI Maker"
APP_VERSION = "1.0.0"
PRICE_LABEL = "Pay via Paytm / UPI"
UPI_ID = "paytmqr5n92la@ptys"
SELLER_NAME = "PowerBI KPI Maker"
SUPPORT_EMAIL = "aman.jawalekar@gmail.com"
SUPPORT_CONTACT = "aman.jawalekar@gmail.com"
LICENSE_REQUIRED_FOR_EXPORT = True

# 32-byte Ed25519 PUBLIC key (hex). Replaced automatically by seller_tools/keygen.py --init
PUBLIC_KEY_HEX = "19c737d6794f4ad6c000456b979d88a8bef3e0b7a2ffa5fb5bf8921534dc48a3"

# --- Minimal RFC 8032 Ed25519 Constants & Verify ---
_B_BITS = 256
_Q = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493


def _inv(z: int) -> int:
    return pow(z, _Q - 2, _Q)


_D = (-121665 * _inv(121666)) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * _inv(_D * y * y + 1) % _Q
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if x % 2 != 0:
        x = _Q - x
    return x


_BY = (4 * _inv(5)) % _Q
_BX = _xrecover(_BY)
_BASE_PT = (_BX % _Q, _BY % _Q, 1, (_BX * _BY) % _Q)


def _ed_add(P: Tuple[int, int, int, int], Q: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    x1, y1, z1, t1 = P
    x2, y2, z2, t2 = Q
    a = ((y1 - x1) * (y2 - x2)) % _Q
    b = ((y1 + x1) * (y2 + x2)) % _Q
    c = (t1 * 2 * _D * t2) % _Q
    d = (z1 * 2 * z2) % _Q
    e = (b - a) % _Q
    f = (d - c) % _Q
    g = (d + c) % _Q
    h = (b + a) % _Q
    return ((e * f) % _Q, (g * h) % _Q, (f * g) % _Q, (e * h) % _Q)


def _ed_mul(P: Tuple[int, int, int, int], e: int) -> Tuple[int, int, int, int]:
    R = (0, 1, 1, 0)
    Q = P
    while e > 0:
        if e & 1:
            R = _ed_add(R, Q)
        Q = _ed_add(Q, Q)
        e >>= 1
    return R


def _ed_encode_point(P: Tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = P
    zi = _inv(z)
    xp = (x * zi) % _Q
    yp = (y * zi) % _Q
    bits = yp | ((xp & 1) << 255)
    return bits.to_bytes(32, "little")


def _ed_decode_point(b: bytes) -> Optional[Tuple[int, int, int, int]]:
    if len(b) != 32:
        return None
    bits = int.from_bytes(b, "little")
    y = bits & ((1 << 255) - 1)
    if y >= _Q:
        return None
    sign = (bits >> 255) & 1
    x2 = ((y * y - 1) * _inv(_D * y * y + 1)) % _Q
    if x2 == 0:
        if sign:
            return None
        x = 0
    else:
        x = pow(x2, (_Q + 3) // 8, _Q)
        if (x * x - x2) % _Q != 0:
            x = (x * _I) % _Q
        if (x * x - x2) % _Q != 0:
            return None
        if (x & 1) != sign:
            x = _Q - x
    return (x, y, 1, (x * y) % _Q)


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_key) != 32 or len(signature) != 64:
        return False
    A = _ed_decode_point(public_key)
    R = _ed_decode_point(signature[:32])
    if A is None or R is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _L
    lhs = _ed_mul(_BASE_PT, s)
    rhs = _ed_add(R, _ed_mul(A, h))
    return _ed_encode_point(lhs) == _ed_encode_point(rhs)


# --- Machine ID & Storage ---
def _license_file_path() -> Path:
    override = os.environ.get("POWERBI_KPI_DATA_DIR")
    if override:
        base = Path(override)
        p = base / "license.json"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        p = base / APP_NAME / "license.json"
    else:
        base = Path.home() / ".config"
        p = base / APP_NAME / "license.json"
    return p


def get_machine_id() -> str:
    """Stable short machine fingerprint so buyers can request machine-locked keys."""
    parts = [platform.node(), platform.machine(), str(uuid.getnode())]
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["reg", "query", r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Cryptography", "/v", "MachineGuid"],
                stderr=subprocess.DEVNULL,
                timeout=2,
                text=True,
            )
            for line in out.splitlines():
                if "MachineGuid" in line:
                    parts.append(line.strip().split()[-1])
                    break
        except Exception:
            pass
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest().upper()
    return f"{digest[:4]}-{digest[4:8]}-{digest[8:12]}-{digest[12:16]}"


def _b64u_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def verify_license_key(key: str, machine_id: Optional[str] = None) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Verify an offline signed key `PKPI-<payload_b64u>.<sig_b64u>`."""
    raw = (key or "").strip().replace("\r", "").replace("\n", "").replace(" ", "")
    if not raw:
        return False, "Please paste your license key.", None
    if not raw.startswith("PKPI-") or "." not in raw:
        return False, "Invalid license key format (expected PKPI-... ).", None
    if not PUBLIC_KEY_HEX or "REPLACE_" in PUBLIC_KEY_HEX or len(PUBLIC_KEY_HEX) != 64:
        return False, "App license public key is not configured yet.", None

    body = raw[5:]
    payload_b64, sig_b64 = body.split(".", 1)
    try:
        payload_bytes = _b64u_decode(payload_b64)
        sig_bytes = _b64u_decode(sig_b64)
        pub_bytes = bytes.fromhex(PUBLIC_KEY_HEX)
    except Exception:
        return False, "Malformed license key encoding.", None

    if not ed25519_verify(pub_bytes, payload_bytes, sig_bytes):
        return False, "Invalid signature — license key is not genuine or was modified.", None

    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        return False, "Corrupted license payload.", None

    mid = machine_id or get_machine_id()
    key_mid = str(payload.get("mid", "ANY")).upper()
    if key_mid != "ANY" and key_mid != mid.upper():
        return False, f"This license key is locked to a different PC ({key_mid}). Your Machine ID is {mid}.", None

    exp = str(payload.get("exp", "LIFETIME")).upper()
    if exp != "LIFETIME":
        try:
            exp_date = dt.datetime.strptime(exp, "%Y-%m-%d").date()
            if dt.date.today() > exp_date:
                return False, f"This license expired on {exp}.", None
        except ValueError:
            return False, "Invalid expiration date in license key.", None

    return True, "License verified successfully!", payload


def get_license_status() -> Dict[str, Any]:
    mid = get_machine_id()
    lf = _license_file_path()
    info: Dict[str, Any] = {
        "licensed": False,
        "required_for_export": LICENSE_REQUIRED_FOR_EXPORT,
        "machine_id": mid,
        "app_name": APP_NAME,
        "version": APP_VERSION,
        "price_label": PRICE_LABEL,
        "upi_id": UPI_ID,
        "seller_name": SELLER_NAME,
        "support_email": SUPPORT_EMAIL,
        "support_contact": SUPPORT_CONTACT,
        "buyer": None,
        "tier": "TRIAL",
        "expires": None,
        "license_id": None,
        "message": "Unactivated — preview & inspect free; activate a Pro license key to export .pbip & cleaned CSV.",
    }
    if lf.exists():
        try:
            saved = json.loads(lf.read_text(encoding="utf-8"))
            ok, msg, payload = verify_license_key(saved.get("key", ""), mid)
            if ok and payload:
                info.update({
                    "licensed": True,
                    "buyer": payload.get("buyer", "Licensed User"),
                    "tier": payload.get("tier", "PRO"),
                    "expires": payload.get("exp", "LIFETIME"),
                    "license_id": payload.get("id", ""),
                    "message": f"Activated for {payload.get('buyer', 'Licensed User')} ({payload.get('exp', 'LIFETIME')})",
                })
            else:
                info["message"] = msg
        except Exception:
            info["message"] = "Could not read saved license file."
    return info


def activate_license_key(key: str) -> Dict[str, Any]:
    ok, msg, payload = verify_license_key(key)
    if not ok or payload is None:
        return {"ok": False, "detail": msg, "status": get_license_status()}
    lf = _license_file_path()
    lf.parent.mkdir(parents=True, exist_ok=True)
    lf.write_text(json.dumps({"key": key.strip()}, indent=2), encoding="utf-8")
    return {"ok": True, "detail": f"Activated Pro license for {payload.get('buyer', 'User')}!", "status": get_license_status()}


def deactivate_license() -> Dict[str, Any]:
    lf = _license_file_path()
    if lf.exists():
        lf.unlink()
    return {"ok": True, "detail": "License removed from this PC.", "status": get_license_status()}
