"""Look & feel: Windows 11 native style, fonts, palette helpers."""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QIcon, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QStyleFactory

UI_FONTS = ["Microsoft YaHei UI", "Segoe UI", "PingFang SC", "Noto Sans CJK SC", "sans-serif"]
CODE_FONTS = ["Cascadia Mono", "Consolas", "Microsoft YaHei UI", "Noto Sans Mono CJK SC", "monospace"]


def resource_path(*parts: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, *parts)


def is_dark() -> bool:
    try:
        return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except Exception:  # noqa: BLE001
        return QApplication.palette().color(QPalette.Window).lightness() < 128


def code_font(size: int = 11) -> QFont:
    f = QFont()
    f.setFamilies(CODE_FONTS)
    f.setPointSize(size)
    f.setStyleHint(QFont.Monospace)
    f.setFixedPitch(True)
    return f


def apply_theme(app: QApplication) -> None:
    keys = [k.lower() for k in QStyleFactory.keys()]
    if "windows11" in keys:
        app.setStyle("windows11")
    elif "windowsvista" in keys:
        app.setStyle("windowsvista")
    else:
        app.setStyle("Fusion")
    f = QFont()
    f.setFamilies(UI_FONTS)
    f.setPointSize(9 if sys.platform == "win32" else 10)
    app.setFont(f)
    icon = resource_path("assets", "app.ico") if sys.platform == "win32" else resource_path("assets", "app.png")
    if os.path.exists(icon):
        app.setWindowIcon(QIcon(icon))
    app.setStyleSheet(STYLE)


STYLE = """
QTabWidget#editorTabs::pane, QTabWidget#resultTabs::pane { border-top: 1px solid palette(mid); }
QLabel#hint { color: gray; }
QLabel#summaryChip { padding: 2px 8px; border-radius: 9px; }
QToolBar { spacing: 4px; padding: 3px; }
QTreeWidget#sourceTree { border: none; }
QStatusBar QLabel { padding: 0 6px; }
"""


class Colors:
    @staticmethod
    def get():
        d = is_dark()
        return {
            "keyword": QColor("#569CD6") if d else QColor("#0033B3"),
            "function": QColor("#DCDCAA") if d else QColor("#795E26"),
            "string": QColor("#CE9178") if d else QColor("#067D17"),
            "number": QColor("#B5CEA8") if d else QColor("#1750EB"),
            "comment": QColor("#6A9955") if d else QColor("#8C8C8C"),
            "operator": QColor("#D4D4D4") if d else QColor("#000000"),
            "current_line": QColor(255, 255, 255, 14) if d else QColor(0, 90, 200, 14),
            "error_line": QColor(255, 80, 80, 60) if d else QColor(255, 0, 0, 40),
            "stmt": QColor(255, 255, 255, 10) if d else QColor(0, 120, 215, 10),
            "gutter_fg": QColor("#858585") if d else QColor("#9A9A9A"),
            "diff_bg": QColor("#5A1D1D") if d else QColor("#FFC7CE"),
            "diff_fg": QColor("#FFB3B3") if d else QColor("#9C0006"),
            "null_fg": QColor("#6E6E6E") if d else QColor("#B0B0B0"),
            "status": {
                "一致": (QColor("#1E4620") if d else QColor("#C6EFCE"), QColor("#9EE6A8") if d else QColor("#006100")),
                "不一致": (QColor("#5A1D1D") if d else QColor("#FFC7CE"), QColor("#FFB3B3") if d else QColor("#9C0006")),
                "仅左表": (QColor("#4D3B00") if d else QColor("#FFEB9C"), QColor("#FFD866") if d else QColor("#9C5700")),
                "仅右表": (QColor("#1C3A57") if d else QColor("#BDD7EE"), QColor("#9CCBFF") if d else QColor("#1F4E78")),
            },
        }


def theme_icon(name: str) -> QIcon:
    """Map to Qt 6.7+ theme icons (Segoe Fluent Icons on Windows 11)."""
    ti = getattr(QIcon, "ThemeIcon", None)
    if ti is not None and hasattr(ti, name):
        try:
            return QIcon.fromTheme(getattr(ti, name))
        except Exception:  # noqa: BLE001
            pass
    return QIcon()
