"""Generate a crisp multi-resolution PowerBI KPI Maker app icon (.ico)."""

from pathlib import Path
from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "assets" / "app_icon.ico"
OUT.parent.mkdir(parents=True, exist_ok=True)

SIZE = 256
img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
draw = ImageDraw.Draw(img)

# Rounded dark slate background
draw.rounded_rectangle([12, 12, 244, 244], radius=52, fill="#111827", outline="#F2C811", width=8)

# 3 Signature Power BI amber bars (ascending)
draw.rounded_rectangle([54, 134, 92, 206], radius=10, fill="#B5920A")
draw.rounded_rectangle([109, 96, 147, 206], radius=10, fill="#E0B60D")
draw.rounded_rectangle([164, 52, 202, 206], radius=10, fill="#F2C811")

# Small upward trend dot accent
draw.ellipse([172, 34, 194, 56], fill="#38BDF8")

img.save(str(OUT), format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
print(f"Created icon: {OUT} ({OUT.stat().st_size} bytes)")
