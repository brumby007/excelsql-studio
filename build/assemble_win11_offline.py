"""Assemble a 100% offline, zero-install Windows 11 x64 portable package (.zip)
and verify all PE (.exe / .pyd / .dll) DLL imports using x86_64-w64-mingw32-objdump.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD_CACHE = "/tmp/win_build"
PY_EMBED_ZIP = os.path.join(BUILD_CACHE, "python-3.12.10-embed-amd64.zip")
WHEELS_DIR = os.path.join(BUILD_CACHE, "wheels")

DIST_DIR = os.path.join(ROOT, "dist")
PKG_NAME = "ExcelSQL_Studio_Win11"
PKG_DIR = os.path.join(DIST_DIR, PKG_NAME)
ZIP_OUT = os.path.join(DIST_DIR, "ExcelSQL_Studio_Win11_x64_Offline_Portable.zip")

# Known standard Windows 10/11 OS system DLL names (C:\Windows\System32)
WIN_SYS_DLLS = {
    "kernel32.dll", "user32.dll", "gdi32.dll", "shell32.dll", "ole32.dll",
    "oleaut32.dll", "advapi32.dll", "ws2_32.dll", "wsock32.dll", "shlwapi.dll",
    "comdlg32.dll", "comctl32.dll", "imm32.dll", "winmm.dll", "version.dll",
    "uxtheme.dll", "dwmapi.dll", "d3d11.dll", "d3d12.dll", "dxgi.dll",
    "dwrite.dll", "d2d1.dll", "d3dcompiler_47.dll", "wtsapi32.dll",
    "netapi32.dll", "userenv.dll", "authz.dll", "mpr.dll", "setupapi.dll",
    "cfgmgr32.dll", "propsys.dll", "uiautomationcore.dll", "bcrypt.dll",
    "crypt32.dll", "ncrypt.dll", "secur32.dll", "iphlpapi.dll", "dnsapi.dll",
    "winhttp.dll", "wininet.dll", "webservices.dll", "rpcrt4.dll", "ntdll.dll",
    "dbghelp.dll", "psapi.dll", "pdh.dll", "powrprof.dll", "shcore.dll",
    "msvcrt.dll", "ucrtbase.dll", "d3d9.dll", "opengl32.dll",
    "synchronization.dll", "bcryptprimitives.dll", "pathcch.dll", "credui.dll",
    "winspool.drv", "icuuc.dll", "icuin.dll", "mscms.dll", "rstrtmgr.dll",
    "cabinet.dll", "msi.dll",
}


def is_windows_os_dll(dll_name: str) -> bool:
    low = dll_name.lower()
    if low in WIN_SYS_DLLS:
        return True
    if low.startswith(("api-ms-win-", "ext-ms-win-")):
        return True
    return False


def step_compile_launcher(out_exe: str) -> None:
    build_dir = os.path.join(ROOT, "build")
    rc_obj = os.path.join(BUILD_CACHE, "launcher_res.o")
    subprocess.run(
        ["x86_64-w64-mingw32-windres", "launcher.rc", "-O", "coff", "-o", rc_obj],
        cwd=build_dir,
        check=True,
    )
    subprocess.run(
        [
            "x86_64-w64-mingw32-gcc",
            "-O2",
            "-Wall",
            "-municode",
            "-mwindows",
            "-s",
            "launcher_win32.c",
            rc_obj,
            "-lshell32",
            "-luser32",
            "-o",
            out_exe,
        ],
        cwd=build_dir,
        check=True,
    )


def step_trim_unused_pyside6(pyside_dir: str) -> None:
    """Remove unused Qt Designer / QML / Quick / Lsp tools while keeping QtCore/Gui/Widgets/Svg & Win11 styles."""
    for sub in ("qml", "include", "glue", "typesystems", "metatypes", "scripts"):
        p = os.path.join(pyside_dir, sub)
        if os.path.isdir(p):
            shutil.rmtree(p)

    for sub_plug in (
        "qmltooling", "designer", "sqldrivers", "networkinformation",
        "tls", "generic", "vectorimageformats", "platforminputcontexts",
    ):
        p = os.path.join(pyside_dir, "plugins", sub_plug)
        if os.path.isdir(p):
            shutil.rmtree(p)

    qpdf = os.path.join(pyside_dir, "plugins", "imageformats", "qpdf.dll")
    if os.path.exists(qpdf):
        os.remove(qpdf)

    # Keep only Chinese translations
    tr_dir = os.path.join(pyside_dir, "translations")
    if os.path.isdir(tr_dir):
        for fn in os.listdir(tr_dir):
            if "zh_CN" not in fn and "zh_TW" not in fn:
                os.remove(os.path.join(tr_dir, fn))

    # Remove unused standalone Qt dev executables and non-Widgets Qt modules
    drop_prefixes = (
        "Qt6Qml", "Qt6Quick", "Qt6Designer", "Qt6Help", "Qt6Labs", "Qt6Lottie",
        "Qt6OpenGLWidgets", "Qt6ShaderTools", "Qt6Sql", "Qt6Test", "Qt6StateMachine",
        "Qt6UiTools", "QtQml", "QtQuick", "QtDesigner", "QtHelp", "QtLabs",
        "QtOpenGL", "QtSql", "QtTest", "QtStateMachine", "QtXml", "QtConcurrent",
        "QtDBus", "QtPrintSupport", "QtUiTools", "QtNetwork.", "pyside6qml",
    )
    for fn in list(os.listdir(pyside_dir)):
        full = os.path.join(pyside_dir, fn)
        if not os.path.isfile(full):
            continue
        if fn.lower().endswith(".exe") or fn.lower() == "opengl32sw.dll":
            os.remove(full)
        elif fn.startswith(drop_prefixes):
            os.remove(full)


def step_verify_pe_imports(pkg_root: str) -> int:
    """Inspect PE import headers of every kept .exe / .pyd / .dll to confirm no missing runtime DLLs."""
    all_binaries: dict[str, str] = {}
    pe_paths: list[str] = []
    for dirpath, _, filenames in os.walk(pkg_root):
        for fn in filenames:
            if fn.lower().endswith((".dll", ".pyd", ".exe")):
                full = os.path.join(dirpath, fn)
                all_binaries[fn.lower()] = full
                pe_paths.append(full)

    dll_re = re.compile(r"^\s*DLL Name:\s*(.+?)\s*$", re.MULTILINE)
    missing: set[tuple[str, str]] = set()
    for pe in pe_paths:
        res = subprocess.run(
            ["x86_64-w64-mingw32-objdump", "-p", pe],
            capture_output=True,
            text=True,
            check=True,
        )
        for m in dll_re.finditer(res.stdout):
            dep = m.group(1).strip()
            if not is_windows_os_dll(dep) and dep.lower() not in all_binaries:
                missing.add((os.path.relpath(pe, pkg_root), dep))

    if missing:
        raise RuntimeError(f"Missing non-OS DLL dependencies detected: {sorted(missing)}")
    return len(pe_paths)


def main() -> None:
    if os.path.exists(PKG_DIR):
        shutil.rmtree(PKG_DIR)
    os.makedirs(PKG_DIR, exist_ok=True)

    # 1. Generate icons
    subprocess.run([os.path.join(ROOT, ".venv", "bin", "python"), os.path.join(ROOT, "build", "make_icon.py")], check=True)

    # 2. Cross-compile native Win11 GUI launcher ExcelSQL_Studio.exe
    exe_out = os.path.join(PKG_DIR, "ExcelSQL_Studio.exe")
    step_compile_launcher(exe_out)

    # 3. Extract Python 3.12 Windows x64 embeddable runtime
    rt_dir = os.path.join(PKG_DIR, "runtime")
    os.makedirs(rt_dir, exist_ok=True)
    with zipfile.ZipFile(PY_EMBED_ZIP) as z:
        z.extractall(rt_dir)

    pth_path = os.path.join(rt_dir, "python312._pth")
    with open(pth_path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("python312.zip\n.\n..\nLib\\site-packages\nimport site\n")

    # 4. Extract all win_amd64 wheels into runtime/Lib/site-packages
    sp_dir = os.path.join(rt_dir, "Lib", "site-packages")
    os.makedirs(sp_dir, exist_ok=True)
    wheels = sorted(glob.glob(os.path.join(WHEELS_DIR, "*.whl")))
    if not wheels:
        raise RuntimeError("No Windows wheels found in " + WHEELS_DIR)
    for whl in wheels:
        with zipfile.ZipFile(whl) as z:
            z.extractall(sp_dir)

    # Remove pyarrow C++ headers/static libs/tests if bundled inside wheel to keep package compact
    for extra in ("include", "tests", "src"):
        p = os.path.join(sp_dir, "pyarrow", extra)
        if os.path.isdir(p):
            shutil.rmtree(p)
    for fn in os.listdir(os.path.join(sp_dir, "pyarrow")):
        if fn.lower().endswith(".lib"):
            os.remove(os.path.join(sp_dir, "pyarrow", fn))

    # 5. Copy VC++ runtime DLLs from PySide6 into runtime/ next to pythonw.exe
    pyside_dir = os.path.join(sp_dir, "PySide6")
    for fn in os.listdir(pyside_dir):
        if "140" in fn.lower() and fn.lower().endswith(".dll"):
            dst = os.path.join(rt_dir, fn)
            if not os.path.exists(dst):
                shutil.copy2(os.path.join(pyside_dir, fn), dst)

    # 6. Trim unused Qt modules & verify every PE DLL import
    step_trim_unused_pyside6(pyside_dir)

    # 7. Copy application source, assets & docs
    shutil.copy2(os.path.join(ROOT, "main.py"), os.path.join(PKG_DIR, "main.py"))
    shutil.copytree(
        os.path.join(ROOT, "app"),
        os.path.join(PKG_DIR, "app"),
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(os.path.join(ROOT, "assets"), os.path.join(PKG_DIR, "assets"))
    shutil.copytree(os.path.join(ROOT, "docs"), os.path.join(PKG_DIR, "docs"))

    # Diagnostic batch launcher + Chinese offline user guide
    with open(os.path.join(PKG_DIR, "启动_故障排查模式.bat"), "w", encoding="gb18030", newline="\r\n") as f:
        f.write(
            "@echo off\n"
            "cd /d \"%~dp0\"\n"
            "set PYTHONUTF8=1\n"
            "\"%~dp0runtime\\python.exe\" \"%~dp0main.py\" %*\n"
            "if errorlevel 1 pause\n"
        )

    with open(os.path.join(PKG_DIR, "内网离线版_使用说明.txt"), "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write(
            "============================================================\n"
            "  ExcelSQL Studio v1.0.13 —— Windows 11 内网离线免安装绿色版\n"
            "============================================================\n\n"
            "【使用方法（全程断网可用，无需安装 Python 或任何依赖）】\n"
            "1. 将整个压缩包完整解压到内网电脑任意目录（支持中文路径，如 D:\\对账工具\\ExcelSQL_Studio_Win11）。\n"
            "2. 直接双击【ExcelSQL_Studio.exe】即可启动软件！\n"
            "   （已内置 64 位 Python 3.12、DuckDB 分析数据库引擎、Oracle SQL 转换器、VC++ 运行库和全部界面组件）\n\n"
            "【四步快速上手】\n"
            "1. 导入表格：点击左上角「＋ 添加 Excel / CSV」（或直接将多个 Excel 拖入窗口），可自定义表名为 A、B、C、D。\n"
            "   * 比对工号/身份证/长编码时，可在导入弹窗中选「全部按文本读取」，确保前导 0 不丢失。\n"
            "2. 编写 Oracle SQL 或打开「⚡ 数据比对向导」：\n"
            "   * 支持 MINUS、UNION [ALL]、INTERSECT、LEFT/RIGHT/FULL JOIN、(+) 外连接、GROUP BY、DISTINCT；\n"
            "   * 支持 NVL、NVL2、DECODE、ROWNUM、DUAL、SUBSTR、INSTR、LPAD、TO_CHAR、TO_DATE、ADD_MONTHS、LISTAGG、MERGE INTO 等；\n"
            "   * 编辑器上方「📋 插入常用比对 SQL 模板」内置了「A+B+C 对比 D」和「A 表 GROUP BY 后对比 B」现成模板。\n"
            "3. 按 F8（或 Ctrl+Enter）立即执行，底部可快速筛选、排序、框选单元格自动求和/算均值。\n"
            "4. 保存结果：\n"
            "   * 查询/比对结果可点击「导出 Excel」或「导出彩色比对报告」；\n"
            "   * 使用 INSERT / UPDATE / DELETE / MERGE 修改过的表默认仅在内存中生效（表名带 * 号），\n"
            "     右键左侧表名（或点击顶部「💾 保存/写回表」）可选择：\n"
            "     ①「另存为新 Excel / CSV 文件」\n"
            "     ②「写回原文件」（写回前自动在原文件旁「ExcelSQL_备份」目录备份原文件，且保留工作簿其他 Sheet）。\n"
        )

    pe_count = step_verify_pe_imports(PKG_DIR)
    print(f"Verified {pe_count} Windows x64 PE binaries (.exe/.pyd/.dll) with ZERO missing DLL dependencies.")

    # 8. Package into final .zip
    if os.path.exists(ZIP_OUT):
        os.remove(ZIP_OUT)
    with zipfile.ZipFile(ZIP_OUT, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for dirpath, _, filenames in os.walk(PKG_DIR):
            for fn in sorted(filenames):
                full = os.path.join(dirpath, fn)
                arcname = os.path.relpath(full, DIST_DIR)
                zf.write(full, arcname)

    sz_mb = os.path.getsize(ZIP_OUT) / (1024 * 1024)
    print(f"Offline Windows 11 package ready: {ZIP_OUT} ({sz_mb:.1f} MB)")


if __name__ == "__main__":
    main()
