# -*- mode: python ; coding: utf-8 -*-
"""Optional PyInstaller spec if rebuilding from source on a Windows machine."""

a = Analysis(
    ["../main.py"],
    pathex=[".."],
    binaries=[],
    datas=[
        ("../assets", "assets"),
        ("../docs", "docs"),
    ],
    hiddenimports=[
        "duckdb",
        "sqlglot",
        "sqlglot.dialects.oracle",
        "sqlglot.dialects.duckdb",
        "python_calamine",
        "pyarrow",
        "pyarrow.parquet",
        "xlsxwriter",
        "openpyxl",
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
    name="ExcelSQL_Studio",
)
