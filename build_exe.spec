# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for PowerBI KPI Maker standalone Windows GUI (.exe)."""

block_cipher = None

a = Analysis(
    ['desktop_app.py'],
    pathex=['.'],
    binaries=[],
    datas=[
        ('static', 'static'),
        ('sample_data', 'sample_data'),
        ('assets', 'assets'),
        ('docs_commercial', 'docs_commercial'),
    ],
    hiddenimports=[
        'uvicorn.logging',
        'uvicorn.loops',
        'uvicorn.loops.auto',
        'uvicorn.protocols',
        'uvicorn.protocols.http',
        'uvicorn.protocols.http.auto',
        'uvicorn.protocols.websockets',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.lifespan',
        'uvicorn.lifespan.on',
        'multipart',
        'python_multipart',
        'app.csv_worker',
        'app.data_quality',
        'app.accelerator',
        'app.file_handler',
        'app.kpi_engine',
        'app.licensing',
        'app.pbip_generator',
        'app.models',
        'app.main',
        'webview.platforms.edgechromium',
        'webview.platforms.winforms',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Keep the standalone bundle sleek & fast (excludes giant optional ML/GPU libraries)
        'cupy', 'cupy_backends', 'cuda', 'torch', 'tensorflow', 'cv2',
        'faster_whisper', 'ctranslate2', 'onnxruntime', 'nvidia',
        'yt_dlp', 'duckduckgo_search', 'matplotlib', 'scipy', 'pandas',
        'tkinter', 'IPython', 'jupyter', 'pytest', 'seller_tools',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='PowerBI KPI Maker',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon='assets/app_icon.ico',
    version='version_info.txt',
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='PowerBI KPI Maker',
)
