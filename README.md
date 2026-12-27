# PowerBI KPI Maker

![Version](https://img.shields.io/badge/version-1.0.0-f2c811?style=flat-square)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0284c7?style=flat-square)
![Privacy](https://img.shields.io/badge/privacy-100%25%20offline-059669?style=flat-square)
![Output](https://img.shields.io/badge/output-Power%20BI%20.pbip%20%2F%20PBIR%20%2F%20TMDL-1e3a5f?style=flat-square)

A **100% offline Windows desktop application** that understands messy/heavy CSV and Excel files, adapts cleaning rules to your dataset's purpose, automatically learns what matters in your KPIs, shows live executive insights, and exports a ready-to-open **Power BI Project (`.pbip`)**.

---

## How to Use (Walkthrough Video)

[![PowerBI KPI Maker Walkthrough](docs/how_to_use_poster.png)](docs/how_to_use.mp4)

> **Video:** [docs/how_to_use.mp4](docs/how_to_use.mp4) (1280×720 H.264, 41.5s) — covers Upload, Purpose-Aware Cleaning, Auto-Learned KPIs, Live Insights, `.pbip` Export & Pro Activation.

---

## Key Features

- **Heavy-Dataset Ready (Zero Sampling, Zero Silent Truncation):**
  - Streaming line-by-line CSV/TSV reader (full-file encoding detection, BOM stripping, delimiter sniffing, ragged-row padding).
  - Streaming `.xlsx` / `.xlsm` XML parser (`ET.iterparse`) supporting multi-sheet workbooks, hidden sheets, merged cells (banner vs vertical fill-down), formulas (missing-cache checks), error tokens (`#DIV/0!`, `#N/A`), and Excel serial dates (1900 & 1904 systems).
  - **Live percentage loading** (`0% → 100%`) across upload, scan, clean, SQLite load, and KPI learning.
  - **Multi-core CPU acceleration** (`ProcessPoolExecutor` + Chan's exact parallel Welford merge + cross-chunk BLAKE2b deduplication) plus **NumPy BLAS** vectorized correlation matrices (and optional **NVIDIA CUDA / CuPy** in Python mode with user-selectable `Auto / GPU / CPU`).
- **Purpose-Aware Data Handling & Validation:**
  - Adapts cleaning rules automatically to your dataset's purpose: **Executive KPI / Sales**, **Financial / Audit / Accounting** *(keeps legitimate duplicate charges safe)*, **CRM / Contact List**, **Time-Series**, **Operations / SLA**, or **Analytics / Modeling**.
  - Domain validation for **pincodes/ZIPs**, **phone numbers** *(flags Excel scientific-notation damage & dummy numbers)*, **addresses**, and **emails**, plus smart missing-value recommendations.
  - Full **Row & Numeric Sum Reconciliation Ledger** (`sum_diff = 0.0000`) and `excluded_rows.csv` audit trail.
- **Auto-Learned KPI Intelligence & Live Insights:**
  - Scores and ranks KPIs (`0–100`, `essential / recommended / optional`) using completeness, variance (CV), target gaps, trend momentum, pairwise correlations, and driver-dimension spread — flagging constant and redundant metrics automatically.
  - Plain-English prompt box (*"Show monthly revenue vs target, profit margin %, and top 5 regions"*) and custom ratio KPI builder.
  - Live **Auto-Insights** panel directly beneath the KPI cards that updates dynamically with every slicer click.
- **Native Power BI Project (`.pbip`) Export:**
  - Exports a complete `.zip` containing `<Project>.pbip`, `.Report/` (**PBIR** pages, KPI cards, trend line, bar, donut, slicers, scorecard table, custom theme JSON), `.SemanticModel/` (**TMDL** typed columns, `DateTable`, relationships, Power Query M `DataFilePath` parameter, DAX `_Measures`), `data/cleaned_data.csv`, `data/excluded_rows.csv`, `docs/DATA_HANDLING_REPORT.md`, `docs/DAX_AND_POWER_QUERY_GUIDE.md`, and `docs/EXECUTIVE_INSIGHTS.md`.
- **100% Offline Privacy & Licensing:**
  - Your datasets never leave your PC.
  - Free to upload, inspect, clean, learn KPIs, and preview live. Pro license activation (offline **Ed25519** signed keys, Machine ID locked or multi-PC) unlocks `.pbip` & `cleaned_data.csv` exports.

---

## Installation

### Option A — Windows Installer (End Users)
Run **`PowerBI-KPI-Maker-Setup-1.0.0.exe`** (from GitHub Releases / distribution link), follow the wizard, and launch **PowerBI KPI Maker** from your Desktop or Start Menu.

### Option B — Run from Source (Developers)
```powershell
git clone https://github.com/<your-username>/powerbi-kpi-maker.git
cd powerbi-kpi-maker
python run.py                # Browser mode (auto-installs missing deps + CUDA CuPy [ctk] if NVIDIA GPU found)
python desktop_app.py        # Native Windows desktop window (Edge WebView2)
```
Pass `--no-gpu-install` to `python run.py` to skip optional GPU setup.

### Building the Standalone `.exe` & Installer
```powershell
pip install pyinstaller pillow
python -m PyInstaller build_exe.spec --noconfirm --clean
# Optional (requires Inno Setup 6):
build_installer.bat
```

---

## Opening an Exported `.pbip` in Power BI Desktop

1. Extract the downloaded `.zip` archive to a folder (e.g., `C:\PowerBI\MyDashboard`).
2. In **Power BI Desktop**, enable preview features (first time only): **Power BI Project (.pbip)**, **TMDL**, and **PBIR**.
3. Double-click **`<Project>.pbip`**.
4. Click **Transform data → Edit parameters**, point **`DataFilePath`** to `data\cleaned_data.csv`, and click **Close & Apply → Refresh**.

---

## Included Sample Datasets
- `sample_data/ecommerce_orders.csv` — UTF-8 BOM CSV with title banners, currency formatting, accounting negatives, mixed dates, `N/A` tokens, duplicates & `Grand Total` row.
- `sample_data/messy_sales_report.xlsx` — Multi-sheet Excel workbook with merged banners & vertical group cells, Excel serial dates, formulas, `#DIV/0!` errors, duplicates & `Total` row.

---

## Project Structure

```text
powerbi-kpi-maker/
├── app/
│   ├── main.py             # FastAPI backend & NDJSON streaming progress
│   ├── file_handler.py     # Streaming CSV/XLSX parser, cleaner & SQLite loader
│   ├── data_quality.py     # Purpose profiles + PIN/Phone/Address/Email validation
│   ├── kpi_engine.py       # Auto-learning KPI discovery, intent parser & live insights
│   ├── accelerator.py      # Multi-core CPU + NumPy BLAS + optional CUDA/CuPy
│   ├── csv_worker.py       # Parallel CSV chunk scanner
│   ├── pbip_generator.py   # PBIP / PBIR / TMDL / DAX / M exporter
│   └── licensing.py        # Offline Ed25519 license verifier (public key only)
├── static/                 # Zero-dependency offline 4-step web UI
├── docs/                   # Walkthrough video (how_to_use.mp4) & poster
├── docs_commercial/        # EULA & printable Quick-Start Guide
├── installer/              # Inno Setup 6 script (PowerBI_KPI_Maker.iss)
├── sample_data/            # Messy CSV & Excel test files
├── desktop_app.py          # Native pywebview desktop GUI launcher
├── run.py                  # Auto-bootstrap browser launcher
├── build_exe.spec          # PyInstaller spec (excludes seller_tools)
└── build_installer.bat     # One-click EXE + Setup.exe build
```

---

## License & Support

- See [docs_commercial/EULA.txt](docs_commercial/EULA.txt) and [LICENSE](LICENSE) for usage terms.
- **Security notice:** Seller private keys (`seller_tools/private_key.hex`, `issued_keys_log.csv`) and build artifacts (`dist/`, `dist_installer/`) are excluded via `.gitignore`.
- To unlock Pro exports, open **Activate Pro** inside the app, scan the Paytm / UPI QR (`paytmqr5n92la@ptys`), and click **I Paid — Email `aman.jawalekar@gmail.com`** with your **Machine ID** and payment screenshot.
- **Support:** [aman.jawalekar@gmail.com](mailto:aman.jawalekar@gmail.com)
