# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec building a 100% self-contained offline Windows 11 x64 portable package."""
from PyInstaller.utils.hooks import collect_submodules

sqlglot_mods = collect_submodules("sqlglot")
pil_mods = collect_submodules("PIL")

a = Analysis(
    ["../main.py"],
    pathex=[".."],
    binaries=[],
    datas=[
        ("../assets", "assets"),
        ("../docs", "docs"),
    ],
    hiddenimports=sqlglot_mods + pil_mods + [
        "duckdb",
        "python_calamine",
        "pyarrow",
        "pyarrow.compute",
        "pyarrow.parquet",
        "xlsxwriter",
        "openpyxl",
        "et_xmlfile",
        "PIL",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ExcelSQL_Studio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon="../assets/app.ico",
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="ExcelSQL_Studio_Win11",
)
