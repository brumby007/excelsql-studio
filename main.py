"""ExcelSQL Studio entry point."""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from app.ui.main_window import MainWindow
from app.ui.theme import apply_theme


def main() -> int:
    # Crisp High-DPI scaling on Windows 11 (125% / 150% / 200% displays)
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("ExcelSQL Studio")
    app.setOrganizationName("ExcelSQL")
    apply_theme(app)

    win = MainWindow()
    if "--self-test" in sys.argv:
        import openpyxl  # noqa: F401
        import PIL.Image  # noqa: F401

        win.load_demo_dataset()
        if win._worker is not None:
            win._worker.wait(10000)
        app.processEvents()
        grid = win.result_area.current_result_grid()
        assert grid is not None and grid.model.rowCount() == 6
        win.close()
        return 0

    win.show()

    # Optional CLI argument: open .esql workspace or import Excel files passed on command line
    args = [a for a in sys.argv[1:] if os.path.exists(a)]
    if len(args) == 1 and args[0].lower().endswith(".esql"):
        win._load_workspace_file(args[0])
    elif args:
        win.import_paths_with_dialog(args)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
