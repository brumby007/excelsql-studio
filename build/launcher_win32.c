/* Native Windows 11 x64 Unicode GUI launcher for ExcelSQL Studio (offline green edition).
 * Supports Chinese directory paths and drag-and-drop file arguments with zero console flash.
 */
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <shellapi.h>
#include <wchar.h>

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR lpCmdLine, int nShowCmd) {
    (void)hInst; (void)hPrev; (void)lpCmdLine; (void)nShowCmd;

    wchar_t exePath[32768];
    DWORD len = GetModuleFileNameW(NULL, exePath, 32760);
    if (len == 0 || len >= 32760) {
        MessageBoxW(NULL, L"无法获取程序所在路径。", L"ExcelSQL Studio", MB_ICONERROR);
        return 1;
    }

    /* Strip filename to obtain application root directory */
    wchar_t *lastSlash = wcsrchr(exePath, L'\\');
    if (lastSlash) {
        *lastSlash = L'\0';
    }

    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");
    SetEnvironmentVariableW(L"PYTHONDONTWRITEBYTECODE", L"1");

    wchar_t pywPath[32768];
    wchar_t mainPy[32768];
    _snwprintf(pywPath, 32760, L"%s\\runtime\\pythonw.exe", exePath);
    _snwprintf(mainPy, 32760, L"%s\\main.py", exePath);

    if (GetFileAttributesW(pywPath) == INVALID_FILE_ATTRIBUTES) {
        wchar_t msg[32768];
        _snwprintf(msg, 32760, L"未找到内置运行环境：\n%s\n\n请确认已完整解压整个压缩包，不要只单独拖出 exe 文件。", pywPath);
        MessageBoxW(NULL, msg, L"ExcelSQL Studio 启动提示", MB_ICONWARNING);
        return 2;
    }

    /* Build command line forwarding any drag-and-dropped .xlsx / .esql files */
    int argc = 0;
    LPWSTR *argv = CommandLineToArgvW(GetCommandLineW(), &argc);

    wchar_t cmdLine[32768];
    _snwprintf(cmdLine, 32760, L"\"%s\" \"%s\"", pywPath, mainPy);
    for (int i = 1; i < argc; ++i) {
        wcsncat(cmdLine, L" \"", 32760 - wcslen(cmdLine));
        wcsncat(cmdLine, argv[i], 32760 - wcslen(cmdLine));
        wcsncat(cmdLine, L"\"", 32760 - wcslen(cmdLine));
    }
    if (argv) {
        LocalFree(argv);
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));

    BOOL ok = CreateProcessW(
        pywPath,
        cmdLine,
        NULL,
        NULL,
        FALSE,
        0,
        NULL,
        exePath,
        &si,
        &pi
    );

    if (!ok) {
        MessageBoxW(NULL, L"启动内置 Python 运行时失败，请尝试运行同目录下的“启动_故障排查模式.bat”查看详细原因。", L"ExcelSQL Studio", MB_ICONERROR);
        return 3;
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}
