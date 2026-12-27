"""Render a crisp 1280x720 H.264 walkthrough video (docs/how_to_use.mp4) using Pillow + PyAV."""

from __future__ import annotations

import math
from pathlib import Path
from typing import List, Tuple

import av
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT_MP4 = ROOT / "docs" / "how_to_use.mp4"
OUT_POSTER = ROOT / "docs" / "how_to_use_poster.png"
OUT_MP4.parent.mkdir(parents=True, exist_ok=True)

W, H = 1280, 720
FPS = 30
FONT_REG = r"C:\Windows\Fonts\segoeui.ttf"
FONT_BOLD = r"C:\Windows\Fonts\segoeuib.ttf"
FONT_LIGHT = r"C:\Windows\Fonts\segoeuisl.ttf"


def fnt(path: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


F_TITLE = fnt(FONT_BOLD, 54)
F_H1 = fnt(FONT_BOLD, 38)
F_H2 = fnt(FONT_BOLD, 24)
F_BODY = fnt(FONT_REG, 22)
F_SMALL = fnt(FONT_REG, 17)
F_BADGE = fnt(FONT_BOLD, 16)
F_NUM = fnt(FONT_BOLD, 42)

BG_DARK = (11, 17, 32)
CARD = (17, 24, 39)
BORDER = (38, 49, 68)
AMBER = (242, 200, 17)
CYAN = (56, 189, 248)
GREEN = (52, 211, 153)
RED = (248, 113, 113)
TEXT = (241, 245, 249)
MUTED = (148, 163, 184)


def draw_topbar(draw: ImageDraw.ImageDraw, step_active: int) -> None:
    draw.rectangle([0, 0, W, 68], fill=(7, 11, 20))
    draw.rectangle([0, 65, W, 68], fill=AMBER)
    # Mini Power BI bars logo
    draw.rounded_rectangle([28, 34, 36, 52], radius=2, fill=(181, 146, 10))
    draw.rounded_rectangle([40, 24, 48, 52], radius=2, fill=(224, 182, 13))
    draw.rounded_rectangle([52, 14, 60, 52], radius=2, fill=AMBER)
    draw.text((76, 19), "PowerBI KPI Maker", font=fnt(FONT_BOLD, 22), fill=TEXT)

    steps = ["1. Upload", "2. Inspect & Clean", "3. Define KPIs", "4. Preview & Export"]
    sx = 600
    for idx, lbl in enumerate(steps, start=1):
        w_pill = 152 if idx != 2 else 178
        active = idx == step_active
        done = idx < step_active
        bg = AMBER if active else ((16, 65, 50) if done else (24, 33, 50))
        fg = (17, 24, 39) if active else (GREEN if done else MUTED)
        draw.rounded_rectangle([sx, 18, sx + w_pill, 50], radius=16, fill=bg)
        draw.text((sx + 18, 23), lbl, font=F_BADGE, fill=fg)
        sx += w_pill + 10


def draw_progress_footer(draw: ImageDraw.ImageDraw, global_t: float, total_s: float) -> None:
    pct = max(0.0, min(1.0, global_t / total_s))
    draw.rectangle([0, H - 6, W, H], fill=(24, 33, 50))
    draw.rectangle([0, H - 6, int(W * pct), H], fill=AMBER)


def draw_scene_title(t: float, dur: float) -> Image.Image:
    img = Image.new("RGB", (W, H), BG_DARK)
    d = ImageDraw.Draw(img)
    # Soft accent glow strip
    d.rectangle([0, 0, W, 6], fill=AMBER)
    # Animated bars logo
    prog = min(1.0, t / 1.2)
    ease = 1 - (1 - prog) ** 3
    bx, by = 560, 210
    for i, (hh, col) in enumerate([(70, (181, 146, 10)), (110, (224, 182, 13)), (155, AMBER)]):
        cur_h = int(hh * ease)
        d.rounded_rectangle([bx + i * 54, by - cur_h, bx + i * 54 + 38, by], radius=8, fill=col)
    d.ellipse([bx + 114, by - int(155 * ease) - 24, bx + 138, by - int(155 * ease)], fill=CYAN)

    d.text((W // 2, 275), "PowerBI KPI Maker", font=F_TITLE, fill=TEXT, anchor="mm")
    d.text((W // 2, 338), "Turn Any Messy CSV or Excel File into a Ready Power BI Dashboard (.pbip)", font=fnt(FONT_REG, 26), fill=CYAN, anchor="mm")

    # Feature pills
    pills = ["100% Offline Desktop App", "Full-Dataset Accuracy", "Purpose-Aware Cleaning", "Auto-Learned KPIs & Insights"]
    px = 148
    for p in pills:
        pw = d.textlength(p, font=F_BADGE) + 34
        d.rounded_rectangle([px, 412, px + pw, 452], radius=20, fill=CARD, outline=AMBER, width=2)
        d.text((px + 17, 422), p, font=F_BADGE, fill=TEXT)
        px += pw + 18

    d.text((W // 2, 540), "Quick Walkthrough  •  From Raw File to Executive Dashboard in 4 Simple Steps", font=F_BODY, fill=MUTED, anchor="mm")
    d.text((W // 2, 600), "Version 1.0.0  •  Windows Standalone Application", font=F_SMALL, fill=(100, 116, 139), anchor="mm")
    return img


def draw_scene_upload(t: float, dur: float) -> Image.Image:
    img = Image.new("RGB", (W, H), BG_DARK)
    d = ImageDraw.Draw(img)
    draw_topbar(d, 1)

    d.text((70, 108), "Step 1 — Upload Any CSV or Excel File", font=F_H1, fill=TEXT)
    d.text((70, 158), "Drag & drop .csv, .tsv, .xlsx, or .xlsm — even heavy multi-sheet datasets with 100k+ rows.", font=F_BODY, fill=MUTED)

    # Dropzone card
    d.rounded_rectangle([70, 215, 760, 560], radius=16, fill=CARD, outline=AMBER, width=3)
    d.text((415, 295), "ecommerce_orders.csv  /  sales_report.xlsx", font=F_H2, fill=TEXT, anchor="mm")
    d.text((415, 336), "Streaming full-file scan  •  Zero sampling  •  Zero silent truncation", font=F_SMALL, fill=CYAN, anchor="mm")

    # Animated live % loading bar
    pct = min(100, int((t / (dur * 0.72)) * 100))
    d.rounded_rectangle([130, 395, 700, 425], radius=15, fill=(30, 41, 59))
    fill_w = max(24, int(570 * (pct / 100)))
    d.rounded_rectangle([130, 395, 130 + fill_w, 425], radius=15, fill=AMBER if pct < 100 else GREEN)
    d.text((415, 456), f"{pct}%  —  Scanning {int(pct * 2000):,} / 200,000 rows  (8 CPU cores)", font=F_H2, fill=TEXT, anchor="mm")
    if pct >= 100:
        d.text((415, 502), "100% Scanned & Verified!", font=F_BODY, fill=GREEN, anchor="mm")

    # Right bullets
    d.rounded_rectangle([800, 215, 1210, 560], radius=16, fill=CARD, outline=BORDER, width=2)
    d.text((830, 245), "What Happens Live", font=F_H2, fill=AMBER)
    items = [
        "• Detects encoding & delimiter",
        "• Reads multi-sheet Excel XML",
        "• Shows real byte & row % live",
        "• Multi-core CPU acceleration",
        "• Exact BLAKE2b duplicate scan",
        "• Never drops late columns",
    ]
    for i, txt in enumerate(items):
        d.text((830, 300 + i * 38), txt, font=F_BODY, fill=TEXT)
    return img


def draw_scene_clean(t: float, dur: float) -> Image.Image:
    img = Image.new("RGB", (W, H), BG_DARK)
    d = ImageDraw.Draw(img)
    draw_topbar(d, 2)

    d.text((70, 102), "Step 2 — Understand & Clean Carefully", font=F_H1, fill=TEXT)
    d.text((70, 150), "First briefs you on your dataset, asks its PURPOSE, then cleans with full reconciliation.", font=F_BODY, fill=MUTED)

    # Briefing banner
    d.rounded_rectangle([70, 198, 1210, 272], radius=12, fill=(14, 42, 66), outline=CYAN, width=2)
    d.text((96, 214), "ABOUT YOUR DATASET", font=F_BADGE, fill=CYAN)
    d.text((96, 238), "Skipped 2 banner rows  •  Flagged 1 Grand Total row  •  Found 3 duplicates  •  Checked PINs, Phones, Addresses & Emails", font=F_SMALL, fill=TEXT)

    # 6 Purpose cards
    purposes = [
        ("Executive KPI / Sales", True),
        ("Financial / Audit", False),
        ("CRM / Contact List", False),
        ("Trend / Time-Series", False),
        ("Operations / SLA", False),
        ("ML / Modeling", False),
    ]
    px = 70
    for i, (lbl, sel) in enumerate(purposes):
        d.rounded_rectangle([px, 296, px + 180, 362], radius=10, fill=(22, 46, 82) if sel else CARD, outline=AMBER if sel else BORDER, width=2)
        d.text((px + 90, 329), lbl, font=fnt(FONT_BOLD, 14), fill=AMBER if sel else TEXT, anchor="mm")
        px += 192

    # Reconciliation & Quality Cards
    boxes = [
        ("Row Balance Check", "PASS — 323 → 320 kept", "3 dupes + 1 Total saved to\nexcluded_rows.csv", GREEN),
        ("Contact Validation", "PIN • Phone • Addr • Email", "Fixes .0, keeps + & zeros,\nflags scientific notation", CYAN),
        ("Missing Values", "Smart Advice per Column", "Never fabricates contacts;\nmedian/zero/Unknown as fit", AMBER),
    ]
    bx = 70
    for title, big, sub, col in boxes:
        d.rounded_rectangle([bx, 392, bx + 362, 578], radius=14, fill=CARD, outline=col, width=2)
        d.text((bx + 24, 418), title, font=F_BADGE, fill=col)
        d.text((bx + 24, 456), big, font=F_H2, fill=TEXT)
        d.text((bx + 24, 506), sub, font=F_SMALL, fill=MUTED)
        bx += 389

    d.text((W // 2, 628), "Zero Silent Data Loss  •  Full Numeric Precision Preserved (Sum Diff = 0.0000)", font=F_BODY, fill=GREEN, anchor="mm")
    return img


def draw_scene_kpi(t: float, dur: float) -> Image.Image:
    img = Image.new("RGB", (W, H), BG_DARK)
    d = ImageDraw.Draw(img)
    draw_topbar(d, 3)

    d.text((70, 102), "Step 3 — Auto-Learned KPIs & Plain-English Goals", font=F_H1, fill=TEXT)
    d.text((70, 150), "Learns what matters from 100% of your data, then asks what YOU want your KPIs to show.", font=F_BODY, fill=MUTED)

    # Plain-English request box
    d.rounded_rectangle([70, 200, 1210, 272], radius=12, fill=(38, 32, 12), outline=AMBER, width=2)
    prompt = '  "Show monthly revenue vs target, profit margin %, and top 5 regions"'
    shown = prompt[: int(min(len(prompt), (t / 2.2) * len(prompt)))]
    d.text((92, 224), shown + "|", font=F_H2, fill=AMBER)

    # Ranked KPI cards
    kpis = [
        ("99/100 ESSENTIAL", "Total Revenue", "-2.3% vs Revenue Target", RED),
        ("92/100 ESSENTIAL", "Total Profit", "High spread (CV 0.57)", GREEN),
        ("90/100 ESSENTIAL", "Profit Margin %", "Auto-discovered ratio", CYAN),
        ("80/100 ESSENTIAL", "Cost-to-Revenue %", "Lower is better", AMBER),
        ("38/100 OPTIONAL", "Duplicate Metric", "Flagged: Redundant (r=1.0)", MUTED),
    ]
    ky = 298
    for badge, name, sig, col in kpis:
        d.rounded_rectangle([70, ky, 760, ky + 58], radius=10, fill=CARD, outline=col, width=2)
        d.text((92, ky + 19), badge, font=fnt(FONT_BOLD, 13), fill=col)
        d.text((275, ky + 16), name, font=F_H2, fill=TEXT)
        d.text((520, ky + 20), sig, font=F_SMALL, fill=MUTED)
        ky += 69

    # Driver panel
    d.rounded_rectangle([795, 298, 1210, 632], radius=14, fill=CARD, outline=CYAN, width=2)
    d.text((825, 326), "What I Learned Automatically", font=F_H2, fill=CYAN)
    notes = [
        "• Target shortfall detection",
        "• MoM / YoY trend momentum",
        "• Pairwise correlation ratios",
        "• Constant & redundant guards",
        "• Top driver dimension ranking",
        "• Custom Ratio KPI builder",
        "• 4 Executive Power BI themes",
    ]
    for i, n in enumerate(notes):
        d.text((825, 380 + i * 34), n, font=F_SMALL, fill=TEXT)
    return img


def draw_scene_preview(t: float, dur: float) -> Image.Image:
    img = Image.new("RGB", (W, H), BG_DARK)
    d = ImageDraw.Draw(img)
    draw_topbar(d, 4)

    d.text((70, 98), "Step 4 — Live Preview, Auto-Insights & Export (.pbip)", font=F_H1, fill=TEXT)

    # Mock KPI row
    cards = [
        ("Total Revenue", "$216,606", "-2.3% vs tgt", RED),
        ("Total Cost", "$110,713", "-29.1% MoM", GREEN),
        ("Total Units Sold", "2,015", "+12.4% MoM", GREEN),
        ("Avg Return Rate", "5.0%", "On Track", CYAN),
    ]
    cx = 70
    for title, val, tag, col in cards:
        d.rounded_rectangle([cx, 162, cx + 266, 282], radius=12, fill=CARD, outline=BORDER, width=2)
        d.rectangle([cx, 162, cx + 266, 168], fill=col)
        d.text((cx + 20, 182), title, font=F_SMALL, fill=MUTED)
        d.text((cx + 20, 208), val, font=F_NUM, fill=TEXT)
        d.text((cx + 20, 256), tag, font=fnt(FONT_BOLD, 14), fill=col)
        cx += 291

    # Insights banner
    d.rounded_rectangle([70, 298, 1210, 366], radius=10, fill=(14, 42, 66), outline=CYAN, width=2)
    d.text((92, 310), "AUTO-INSIGHTS  (Updates live when slicers change!)", font=F_BADGE, fill=CYAN)
    d.text((92, 334), "Top Channel 'Social' drives 30.9% ($66,878) — 1.4x ahead of 'Paid Search'. Peak: 2025-07 ($23,862). Low: 2025-04 ($12,370).", font=F_SMALL, fill=TEXT)

    # Animated trend line chart
    d.rounded_rectangle([70, 386, 730, 628], radius=12, fill=CARD, outline=BORDER, width=2)
    d.text((96, 404), "Total Revenue Trend (Monthly)", font=F_H2, fill=TEXT)
    pts_raw = [(110, 560), (195, 535), (280, 585), (365, 495), (450, 465), (535, 510), (620, 478), (700, 445)]
    n_draw = max(2, int(min(len(pts_raw), 2 + (t / (dur * 0.65)) * (len(pts_raw) - 2))))
    for i in range(n_draw - 1):
        d.line([pts_raw[i], pts_raw[i + 1]], fill=CYAN, width=4)
    for i in range(n_draw):
        px, py = pts_raw[i]
        d.ellipse([px - 5, py - 5, px + 5, py + 5], fill=AMBER)

    # Animated bar chart
    d.rounded_rectangle([756, 386, 1210, 628], radius=12, fill=CARD, outline=BORDER, width=2)
    d.text((782, 404), "Breakdown by Channel", font=F_H2, fill=TEXT)
    bars = [("Social", 0.92, AMBER), ("Organic", 0.78, CYAN), ("Email", 0.66, GREEN), ("Paid Search", 0.56, (139, 92, 246))]
    by = 456
    bar_anim = min(1.0, t / 1.8)
    for lbl, frac, col in bars:
        d.text((782, by), lbl, font=F_SMALL, fill=TEXT)
        bw = int(260 * frac * bar_anim)
        d.rounded_rectangle([915, by + 3, 915 + max(8, bw), by + 24], radius=6, fill=col)
        by += 40

    # Export badge
    d.rounded_rectangle([420, 646, 860, 694], radius=24, fill=AMBER)
    d.text((640, 670), "Export Power BI Project (.pbip ZIP)", font=F_H2, fill=(17, 24, 39), anchor="mm")
    return img


def draw_scene_outro(t: float, dur: float) -> Image.Image:
    img = Image.new("RGB", (W, H), BG_DARK)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 6], fill=GREEN)

    d.text((W // 2, 108), "Open in Power BI Desktop & Unlock Pro", font=F_H1, fill=TEXT, anchor="mm")

    # Left: Open in Power BI
    d.rounded_rectangle([70, 178, 620, 560], radius=16, fill=CARD, outline=CYAN, width=2)
    d.text((104, 212), "Open Your Exported .pbip", font=F_H2, fill=CYAN)
    pbi_steps = [
        "1. Extract the downloaded ZIP archive",
        "2. Double-click <Project>.pbip",
        "3. Transform data → Edit parameters",
        "4. Point DataFilePath to cleaned_data.csv",
        "5. Click Close & Apply → Refresh!",
        "",
        "Includes PBIR report, TMDL model,",
        "DAX _Measures, DateTable & Audit Docs.",
    ]
    for i, s in enumerate(pbi_steps):
        d.text((104, 272 + i * 33), s, font=F_SMALL, fill=TEXT if i < 5 else MUTED)

    # Right: Activate Pro
    d.rounded_rectangle([660, 178, 1210, 560], radius=16, fill=CARD, outline=AMBER, width=2)
    d.text((694, 212), "Activate Pro License", font=F_H2, fill=AMBER)
    act_steps = [
        "1. Click 'Activate Pro' (top right)",
        "2. Scan the Paytm / UPI QR code",
        "   UPI ID: paytmqr5n92la@ptys",
        "3. Copy your Machine ID & send",
        "   with payment screenshot",
        "4. Paste your signed PKPI-... key",
        "   to unlock unlimited exports!",
    ]
    for i, s in enumerate(act_steps):
        d.text((694, 272 + i * 36), s, font=F_SMALL, fill=AMBER if "paytmqr" in s else TEXT)

    d.text((W // 2, 628), "100% Offline  •  Your Data Never Leaves Your PC", font=F_H2, fill=GREEN, anchor="mm")
    return img


def blend(im1: Image.Image, im2: Image.Image, alpha: float) -> Image.Image:
    return Image.blend(im1, im2, max(0.0, min(1.0, alpha)))


def main() -> None:
    scenes: List[Tuple[str, float, object]] = [
        ("title", 5.0, draw_scene_title),
        ("upload", 7.0, draw_scene_upload),
        ("clean", 7.5, draw_scene_clean),
        ("kpi", 7.5, draw_scene_kpi),
        ("preview", 8.0, draw_scene_preview),
        ("outro", 6.5, draw_scene_outro),
    ]
    total_s = sum(d for _, d, _ in scenes)
    fade_s = 0.45

    # Save crisp poster thumbnail from Preview scene
    poster = draw_scene_title(2.0, 5.0)
    poster.save(str(OUT_POSTER))

    container = av.open(str(OUT_MP4), mode="w")
    stream = container.add_stream("libx264", rate=FPS)
    stream.width = W
    stream.height = H
    stream.pix_fmt = "yuv420p"
    stream.options = {"crf": "23", "preset": "fast"}

    global_frame = 0
    for idx, (_, dur, fn) in enumerate(scenes):
        n_frames = int(dur * FPS)
        fade_frames = int(fade_s * FPS)
        prev_fn = scenes[idx - 1][2] if idx > 0 else None
        prev_dur = scenes[idx - 1][1] if idx > 0 else 1.0

        for fi in range(n_frames):
            t_local = fi / FPS
            im = fn(t_local, dur)
            if prev_fn and fi < fade_frames:
                prev_im = prev_fn(prev_dur, prev_dur)
                im = blend(prev_im, im, fi / max(1, fade_frames))
            d = ImageDraw.Draw(im)
            draw_progress_footer(d, global_frame / FPS, total_s)

            frame = av.VideoFrame.from_ndarray(np.asarray(im), format="rgb24")
            for packet in stream.encode(frame):
                container.mux(packet)
            global_frame += 1

    for packet in stream.encode():
        container.mux(packet)
    container.close()

    print(f"Video saved:  {OUT_MP4} ({OUT_MP4.stat().st_size:,} bytes, {total_s:.1f}s @ {FPS}fps)")
    print(f"Poster saved: {OUT_POSTER} ({OUT_POSTER.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
