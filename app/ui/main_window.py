"""Main window of ExcelSQL Studio: integrates data sources, Oracle SQL editor, async execution & comparison wizard."""
from __future__ import annotations

import datetime as _dt
import os
import tempfile

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QStatusBar,
    QTextBrowser,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..core.compare import CompareSpec
from ..core.engine import Engine, EngineError, ExecResult, qi
from ..core.exporter import SheetSpec, export_xlsx
from ..core.loader import CSV_EXT, LoadOptions, SUPPORTED_EXT
from ..core.progress import OperationCancelled
from ..core.workspace import Workspace, WorkspaceSource, decode_arrow_table, encode_arrow_table
from .compare_wizard import CompareWizardDialog
from .import_dialog import ImportDialog
from .progress_dialog import run_task
from .result_view import ResultArea
from .source_panel import SourcePanel
from .sql_editor import SqlEditorArea
from .theme import resource_path


class _QueryWorker(QThread):
    """Background worker executing one or more SQL statements without freezing the UI."""

    statementFinished = Signal(int, object)          # (index_1based, ExecResult)
    failed = Signal(int, str, object, object)        # (stmt_start_line, message, err_line, err_col)
    allDone = Signal(float)

    def __init__(self, engine: Engine, statements: list[tuple[int, str]], parent=None) -> None:
        super().__init__(parent)
        self.engine = engine
        self.statements = statements

    def run(self) -> None:
        import time
        t0 = time.perf_counter()
        for idx, (base_line, sql) in enumerate(self.statements, start=1):
            try:
                res = self.engine.execute(sql)
                self.statementFinished.emit(idx, res)
            except EngineError as exc:
                err_line = (base_line + exc.line - 1) if exc.line else base_line
                self.failed.emit(base_line, str(exc), err_line, exc.col)
                return
            except Exception as exc:  # noqa: BLE001
                self.failed.emit(base_line, str(exc), base_line, None)
                return
        self.allDone.emit(time.perf_counter() - t0)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.engine = Engine()
        self.workspace_path: str | None = None
        self.saved_compares: list[CompareSpec] = []
        self._worker: _QueryWorker | None = None
        self._stop_requested = False

        self.setWindowTitle(f"ExcelSQL Studio v{__version__} — 离线 Excel 多表 SQL 比对与增删改工具 (Oracle 兼容)")
        self.resize(1360, 840)
        self.setAcceptDrops(True)

        self._build_ui()
        self._build_toolbar()
        self._build_statusbar()
        self._sync_catalog()

    # ---------------------------------------------------------------- UI layout
    def _build_ui(self) -> None:
        main_split = QSplitter(Qt.Horizontal, self)

        self.source_panel = SourcePanel(self.engine, main_split)
        self.source_panel.addFilesRequested.connect(self.open_import_files_dialog)
        self.source_panel.filesDropped.connect(self.import_paths_with_dialog)
        self.source_panel.previewTableRequested.connect(self.preview_table)
        self.source_panel.insertSqlRequested.connect(self._insert_into_editor)
        self.source_panel.runSqlTemplateRequested.connect(self._open_and_run_sql)
        self.source_panel.catalogChanged.connect(self._sync_catalog)
        self.source_panel.statusMessage.connect(lambda msg: self.status_msg.setText(msg))
        main_split.addWidget(self.source_panel)

        right_split = QSplitter(Qt.Vertical, main_split)
        self.editor_area = SqlEditorArea(right_split)
        self.editor_area.executeStatementRequested.connect(lambda: self.execute_from_editor(run_all=False))
        self.editor_area.executeAllRequested.connect(lambda: self.execute_from_editor(run_all=True))
        right_split.addWidget(self.editor_area)

        self.result_area = ResultArea(self.engine, right_split)
        self.result_area.historyActivated.connect(self._insert_into_editor)
        self.result_area.catalogChanged.connect(self._sync_catalog)
        right_split.addWidget(self.result_area)
        right_split.setSizes([360, 420])

        main_split.addWidget(right_split)
        main_split.setSizes([290, 1050])
        self.setCentralWidget(main_split)

    def _build_toolbar(self) -> None:
        tb = QToolBar("主工具栏", self)
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(tb)

        # Workspace menu button
        ws_btn = QToolButton(self)
        ws_btn.setText("📂 工作区 / 示例 ▾")
        ws_btn.setPopupMode(QToolButton.InstantPopup)
        ws_menu = QMenu(ws_btn)
        ws_menu.addAction("打开工作区 (.esql)…", self.open_workspace)
        ws_menu.addAction("保存工作区 (.esql)…", self.save_workspace)
        ws_menu.addAction("工作区另存为…", lambda: self.save_workspace(save_as=True))
        ws_menu.addSeparator()
        ws_menu.addAction("导入外部 .sql 脚本…", self.import_sql_file)
        ws_menu.addAction("保存当前 .sql 脚本…", self.export_sql_file)
        ws_menu.addSeparator()
        ws_menu.addAction("✨ 一键加载四表对账演示数据 (A/B/C/D)", self.load_demo_dataset)
        ws_btn.setMenu(ws_menu)
        tb.addWidget(ws_btn)

        act_import = QAction("＋ 添加 Excel / CSV", self)
        act_import.setShortcut(QKeySequence("Ctrl+O"))
        act_import.triggered.connect(self.open_import_files_dialog)
        tb.addAction(act_import)

        act_folder = QAction("📁 批量导入文件夹", self)
        act_folder.triggered.connect(self.open_import_folder_dialog)
        tb.addAction(act_folder)

        tb.addSeparator()

        self.act_run = QAction("▶ 执行 (F8)", self)
        self.act_run.setToolTip("执行选中的 SQL，或光标所在的那一条语句 (F8 / Ctrl+Enter)")
        self.act_run.triggered.connect(lambda: self.execute_from_editor(run_all=False))
        tb.addAction(self.act_run)

        self.act_run_all = QAction("▶▶ 全部执行", self)
        self.act_run_all.setToolTip("依次执行当前脚本页中的所有语句 (Ctrl+Shift+Enter)")
        self.act_run_all.triggered.connect(lambda: self.execute_from_editor(run_all=True))
        tb.addAction(self.act_run_all)

        self.act_stop = QAction("⏹ 停止", self)
        self.act_stop.setShortcut(QKeySequence("Esc"))
        self.act_stop.setEnabled(False)
        self.act_stop.triggered.connect(self.stop_running_query)
        tb.addAction(self.act_stop)

        tb.addSeparator()

        act_cmp = QAction("⚡ 数据比对向导", self)
        act_cmp.setToolTip("可视化配置两表或汇总 SQL 的关联比对，差异自动标红并支持一键导出报告")
        act_cmp.triggered.connect(self.open_compare_wizard)
        tb.addAction(act_cmp)

        # Save / Write-back table menu right on the toolbar
        save_tbl_btn = QToolButton(self)
        save_tbl_btn.setText("💾 保存/写回表 ▾")
        save_tbl_btn.setToolTip("将增删改后的表写回原 Excel 文件，或另存为新 Excel 文件")
        save_tbl_btn.setPopupMode(QToolButton.InstantPopup)
        self._save_tbl_menu = QMenu(save_tbl_btn)
        self._save_tbl_menu.aboutToShow.connect(self._populate_save_table_menu)
        save_tbl_btn.setMenu(self._save_tbl_menu)
        tb.addWidget(save_tbl_btn)

        act_export = QAction("📤 导出当前结果", self)
        act_export.triggered.connect(self.export_active_result)
        tb.addAction(act_export)

        tb.addSeparator()

        tb.addWidget(QLabel(" 语法模式："))
        self.mode_combo = QComboBox(self)
        self.mode_combo.addItem("Oracle 兼容模式", "oracle")
        self.mode_combo.addItem("DuckDB 原生模式", "duckdb")
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        tb.addWidget(self.mode_combo)

        tb.addSeparator()
        act_help = QAction("❓ Oracle 语法速查", self)
        act_help.setShortcut(QKeySequence("F1"))
        act_help.triggered.connect(self.show_oracle_help)
        tb.addAction(act_help)

    def _build_statusbar(self) -> None:
        sb = QStatusBar(self)
        self.setStatusBar(sb)
        self.status_msg = QLabel("就绪 · 默认兼容 Oracle SQL 语法")
        self.status_tables = QLabel("已加载 0 张表")
        self.status_mode = QLabel("模式：Oracle 兼容")
        sb.addWidget(self.status_msg, 1)
        self.run_bar = QProgressBar(self)
        self.run_bar.setFixedWidth(170)
        self.run_bar.setFixedHeight(14)
        self.run_bar.setTextVisible(False)
        self.run_bar.setRange(0, 0)   # indeterminate busy animation while SQL is running
        self.run_bar.setToolTip("SQL 正在执行中…（按 Esc 可取消）")
        self.run_bar.setVisible(False)
        sb.addPermanentWidget(self.run_bar)
        sb.addPermanentWidget(self.status_tables)
        sb.addPermanentWidget(self.status_mode)

        self._run_timer = QTimer(self)
        self._run_timer.setInterval(120)
        self._run_timer.timeout.connect(self._tick_running_timer)
        self._run_t0 = 0.0

    # ---------------------------------------------------------------- drag & drop on window
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event) -> None:
        paths: list[str] = []
        for url in event.mimeData().urls():
            local = url.toLocalFile()
            if not local:
                continue
            if local.lower().endswith(".esql"):
                self.open_workspace_file(local)
                event.acceptProposedAction()
                return
            if os.path.isdir(local):
                for fn in sorted(os.listdir(local)):
                    full = os.path.join(local, fn)
                    if os.path.isfile(full) and os.path.splitext(fn)[1].lower() in SUPPORTED_EXT and not fn.startswith("~$"):
                        paths.append(full)
            elif os.path.splitext(local)[1].lower() in SUPPORTED_EXT:
                paths.append(local)
        if paths:
            self.import_paths_with_dialog(paths)
            event.acceptProposedAction()

    # ---------------------------------------------------------------- importing files
    def open_import_files_dialog(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "选择 Excel 或 CSV 数据文件（可多选）",
            "",
            "表格文件 (*.xlsx *.xlsm *.xls *.xlsb *.ods *.csv *.tsv *.txt);;所有文件 (*.*)",
        )
        if paths:
            self.import_paths_with_dialog(paths)

    def open_import_folder_dialog(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择包含 Excel / CSV 的文件夹")
        if not folder:
            return
        paths = [
            os.path.join(folder, fn)
            for fn in sorted(os.listdir(folder))
            if os.path.isfile(os.path.join(folder, fn))
            and os.path.splitext(fn)[1].lower() in SUPPORTED_EXT
            and not fn.startswith("~$")
        ]
        if not paths:
            QMessageBox.information(self, "未找到表格", "该文件夹下没有找到支持的 Excel 或 CSV 文件。")
            return
        self.import_paths_with_dialog(paths)

    def import_paths_with_dialog(self, paths: list[str]) -> None:
        dlg = ImportDialog(paths, parent=self)
        if dlg.exec() != ImportDialog.Accepted:
            return
        items = dlg.selected_items()
        if not items:
            return
        n = len(items)
        imported: list = []
        errors: list[str] = []

        def work(prog) -> None:
            for i, it in enumerate(items):
                sub = prog.slice(i / n, (i + 1) / n, prefix=f"[{i + 1}/{n}] {os.path.basename(it.path)} · ")
                try:
                    info = self.engine.add_source(
                        it.path, it.sheet, it.table_name, it.options, progress=sub
                    )
                    imported.append(info)
                except OperationCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{os.path.basename(it.path)} {it.sheet}：\n{exc}")

        res = run_task(self, f"正在导入 Excel → 写入 DuckDB（共 {n} 张表）", work)
        self._sync_catalog()
        for info in imported:
            self.result_area.append_log(f"已导入表「{info.name}」← {info.display_file}")
        for err in errors:
            QMessageBox.warning(self, "导入失败", err)
        if res.cancelled:
            self.status_msg.setText(f"已取消导入（已完成 {len(imported)}/{n} 张表）")
            return
        if res.error is not None:
            QMessageBox.critical(self, "导入失败", str(res.error))
            return
        if imported:
            self.status_msg.setText(f"✔ 成功导入 {len(imported)} 张表")

    def _sync_catalog(self) -> None:
        self.source_panel.refresh()
        tables = self.engine.tables()
        views = self.engine.views()
        schema_cols = {ti.name: [c for c, _ in ti.columns] for ti in (tables + views)}
        self.editor_area.set_schema(schema_cols)
        dirty_n = sum(1 for ti in tables if ti.source and ti.source.dirty)
        view_txt = f"、{len(views)} 个视图" if views else ""
        dirty_txt = f"（{dirty_n} 张已修改未保存 *）" if dirty_n else ""
        self.status_tables.setText(f"已加载 {len(tables)} 张表{view_txt}{dirty_txt}")

    # ---------------------------------------------------------------- query execution
    def _insert_into_editor(self, text: str) -> None:
        self.editor_area.insert_text_at_cursor(text)

    def _open_and_run_sql(self, sql: str) -> None:
        self.editor_area.add_script_tab("快捷查询", sql)
        self.execute_from_editor(run_all=False)

    def preview_table(self, tname: str) -> None:
        task = run_task(
            self,
            f"正在读取表「{tname}」的前 200 行…",
            lambda prog: self.engine.execute(f"SELECT * FROM {qi(tname)}", max_rows=200),
            on_cancel=self.engine.interrupt,
        )
        if task.cancelled:
            self.status_msg.setText(f"已取消预览表「{tname}」")
            return
        if task.error is not None:
            QMessageBox.warning(self, "预览失败", str(task.error))
            return
        res = task.value
        if res.table is not None:
            total = self.engine.row_count(tname)
            title = f"预览:{tname}" if total <= 200 else f"预览:{tname}(前200/{total:,})"
            self.result_area.add_query_result(title, res.table, res.sql, res.duck_sql, res.elapsed)
            self.status_msg.setText(f"✔ 预览表「{tname}」（共 {total:,} 行，显示前 {res.table.num_rows:,} 行）")

    def execute_from_editor(self, run_all: bool = False) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        stmts, _ = self.editor_area.sql_to_execute(run_all=run_all)
        if not stmts:
            self.status_msg.setText("没有可执行的 SQL 语句")
            return
        if len(stmts) == 1:
            self.result_area.clear_result_tabs()
        else:
            self.result_area.clear_result_tabs()

        import time
        self._run_t0 = time.perf_counter()
        self._set_running_ui(True)

        self._worker = _QueryWorker(self.engine, stmts, self)
        self._worker.statementFinished.connect(self._on_statement_finished)
        self._worker.failed.connect(self._on_query_failed)
        self._worker.allDone.connect(self._on_all_queries_done)
        self._stop_requested = False
        self._worker.start()

    def _set_running_ui(self, running: bool) -> None:
        self.act_run.setEnabled(not running)
        self.act_run_all.setEnabled(not running)
        self.act_stop.setEnabled(running)
        self.run_bar.setVisible(running)
        if running:
            self._run_timer.start()
            self.status_msg.setText("⏳ 正在执行 SQL… (按 Esc 可随时取消)")
        else:
            self._run_timer.stop()

    def _tick_running_timer(self) -> None:
        import time
        el = time.perf_counter() - self._run_t0
        self.status_msg.setText(f"⏳ 正在执行 SQL… 已耗时 {el:.1f}s (按 Esc 取消)")

    def stop_running_query(self) -> None:
        self._stop_requested = True
        self.engine.interrupt()
        self.status_msg.setText("⏹ 正在取消查询…")

    def _on_statement_finished(self, idx: int, res: ExecResult) -> None:
        if res.kind == "rows" and res.table is not None:
            self.result_area.add_query_result(
                f"结果 {idx}",
                res.table,
                sql=res.sql,
                duck_sql=res.duck_sql,
                elapsed=res.elapsed,
            )
            status_str = f"{res.table.num_rows:,} 行"
            self.result_area.append_log(
                f"查询成功：{status_str}（{res.elapsed:.3f}s）\n  原 SQL: {' '.join(res.sql.split())}\n  执行 SQL: {res.duck_sql}"
            )
        else:
            status_str = res.message or "执行成功"
            self.result_area.append_log(
                f"{status_str}（{res.elapsed:.3f}s）\n  原 SQL: {' '.join(res.sql.split())}\n  执行 SQL: {res.duck_sql}"
            )
            if self.result_area.count() == 2:
                self.result_area.setCurrentIndex(0)
            self._sync_catalog()

        if res.catalog_changed:
            self._sync_catalog()
        self.result_area.record_history(res.sql, status_str, res.elapsed)
        self.status_msg.setText(f"✔ {status_str} · 耗时 {res.elapsed:.3f}s")

    def _on_query_failed(self, _base_line: int, msg: str, err_line: object, _err_col: object) -> None:
        self._set_running_ui(False)
        ed = self.editor_area.current_editor()
        if ed and isinstance(err_line, int):
            ed.set_error_line(err_line)
        stopped = self._stop_requested
        self._stop_requested = False
        if stopped and "取消" in msg:
            # User pressed Esc / clicked stop: this is a deliberate cancellation, not an error.
            self.result_area.append_log("⏹ 查询已取消（用户主动停止）")
            self.status_msg.setText("⏹ 已取消查询")
            return
        self.result_area.append_log(f"❌ 执行出错：{msg}")
        self.result_area.setCurrentIndex(0)
        self.status_msg.setText("❌ SQL 执行出错，请查看错误提示")
        QMessageBox.warning(self, "SQL 执行错误", msg)

    def _on_all_queries_done(self, total_elapsed: float) -> None:
        self._stop_requested = False
        self._set_running_ui(False)
        self._sync_catalog()
        if self._worker and len(self._worker.statements) > 1:
            self.status_msg.setText(f"✔ 全部 {len(self._worker.statements)} 条语句执行完成 · 总耗时 {total_elapsed:.3f}s")

    # ---------------------------------------------------------------- comparison wizard & save menu
    def open_compare_wizard(self) -> None:
        if not self.engine.table_names() and not self.engine.user_views():
            ans = QMessageBox.question(
                self,
                "尚未导入表格",
                "当前还没有导入任何 Excel 数据表。需要先加载内置的「四表对账演示数据 (A/B/C/D)」立即体验吗？",
            )
            if ans == QMessageBox.Yes:
                self.load_demo_dataset()
            else:
                return
        preset = self.saved_compares[-1] if self.saved_compares else None
        dlg = CompareWizardDialog(self.engine, preset=preset, parent=self)
        if dlg.exec() != CompareWizardDialog.Accepted:
            return
        if dlg.generated_sql_only:
            self.editor_area.add_script_tab("比对向导SQL", dlg.generated_sql_only + ";\n")
            return
        if dlg.result_data is not None:
            cr = dlg.result_data
            self.saved_compares.append(cr.spec)
            self.result_area.add_compare_result(cr)
            self.result_area.append_log(
                f"比对完成「{cr.spec.title}」（{cr.elapsed:.3f}s）："
                f"不一致 {cr.summary.get('不一致', 0)}，仅左表 {cr.summary.get('仅左表', 0)}，"
                f"仅右表 {cr.summary.get('仅右表', 0)}，一致 {cr.summary.get('一致', 0)}"
            )
            self.status_msg.setText(
                f"✔ 比对完成：不一致 {cr.summary.get('不一致', 0):,} 条 · 仅左表 {cr.summary.get('仅左表', 0):,} 条 · "
                f"仅右表 {cr.summary.get('仅右表', 0):,} 条 · 一致 {cr.summary.get('一致', 0):,} 条"
            )

    def _populate_save_table_menu(self) -> None:
        self._save_tbl_menu.clear()
        tables = self.engine.tables() + self.engine.views()
        if not tables:
            act = self._save_tbl_menu.addAction("（当前尚未加载任何表）")
            act.setEnabled(False)
        else:
            for ti in tables:
                mark = " *" if (ti.source and ti.source.dirty) else ""
                prefix = "👁 " if ti.kind == "view" else ""
                sub = self._save_tbl_menu.addMenu(f"{prefix}{ti.name}{mark}")
                sub.addAction("💾 另存为新 Excel / CSV…", lambda t=ti.name: self.source_panel.save_table_as_new_file(t))
                if ti.source:
                    ext = os.path.splitext(ti.source.path)[1].lower()
                    if ext in (".xlsx", ".xlsm") or ext in CSV_EXT:
                        sub.addAction(
                            "📝 写回原文件（自动备份原文件）",
                            lambda t=ti.name: self.source_panel.write_back_to_source(t),
                        )
                    else:
                        act_na = sub.addAction(f"📝 写回原文件不可用（{ext or '未知'} 格式请用“另存为”）")
                        act_na.setEnabled(False)
                        act_na.setToolTip(
                            f"{ext or '该'} 格式不支持原地写回（仅支持 .xlsx / .xlsm / CSV），请使用“另存为新 Excel / CSV”"
                        )
        self._save_tbl_menu.addSeparator()
        act_esc_save = self._save_tbl_menu.addAction("CSV 另存为时防公式注入 (= + - @ / 制表符 / 换行，含表头)")
        act_esc_save.setCheckable(True)
        act_esc_save.setChecked(self.source_panel.escape_csv_formulas)
        act_esc_save.toggled.connect(lambda v: setattr(self.source_panel, "escape_csv_formulas", bool(v)))

        act_esc_wb = self._save_tbl_menu.addAction("CSV 写回原文件时也防公式注入（含表头与前导行）")
        act_esc_wb.setCheckable(True)
        act_esc_wb.setChecked(self.source_panel.escape_csv_on_write_back)
        act_esc_wb.toggled.connect(lambda v: setattr(self.source_panel, "escape_csv_on_write_back", bool(v)))

    def export_active_result(self) -> None:
        grid = self.result_area.current_result_grid()
        if grid is None:
            QMessageBox.information(self, "导出结果", "当前没有选中的查询结果页。请先按 F8 执行一条 SELECT 查询或运行比对向导。")
            return
        grid.export_to_file()

    def _on_mode_changed(self) -> None:
        mode = self.mode_combo.currentData()
        self.engine.mode = mode
        self.status_mode.setText("模式：Oracle 兼容" if mode == "oracle" else "模式：DuckDB 原生")

    # ---------------------------------------------------------------- workspace & SQL files
    def save_workspace(self, save_as: bool = False) -> None:
        path = None if save_as else self.workspace_path
        if not path:
            path, _ = QFileDialog.getSaveFileName(self, "保存工作区", "我的对账工作区.esql", "ExcelSQL 工作区 (*.esql)")
            if not path:
                return
            if not path.lower().endswith(".esql"):
                path += ".esql"

        all_tables = self.engine.tables()
        scripts = self.editor_area.export_scripts()
        compares = [c.to_dict() for c in self.saved_compares]
        mode = self.engine.mode
        views_list = [{"name": vname, "sql": vsql} for vname, vsql in self.engine.user_views()]
        n_t = len(all_tables)

        def work(prog) -> tuple[list[dict], dict[str, str]]:
            derived_list: list[dict] = []
            dirty_overrides: dict[str, str] = {}
            for i, ti in enumerate(all_tables):
                sub = prog.slice(i / max(1, n_t), (i + 1) / max(1, n_t), prefix=f"表「{ti.name}」 · ")
                if ti.source is None:
                    sub.report(0.05, f"正在读取中间表「{ti.name}」…")
                    tbl = self.engine.query_arrow(f"SELECT * FROM {qi(ti.name)}")
                    sub.report(0.45, f"正在打包中间表「{ti.name}」（{tbl.num_rows:,} 行）…")
                    sub.check()
                    derived_list.append({"name": ti.name, "parquet_b64": encode_arrow_table(tbl)})
                elif ti.source.dirty:
                    sub.report(0.05, f"正在读取表「{ti.name}」的内存修改…")
                    tbl = self.engine.query_arrow(f"SELECT * FROM {qi(ti.name)}")
                    sub.report(0.45, f"正在打包表「{ti.name}」（{tbl.num_rows:,} 行）…")
                    sub.check()
                    dirty_overrides[ti.name] = encode_arrow_table(tbl)
            prog.report(0.9, "正在写入工作区文件…")
            prog.check()
            ws = Workspace(
                sources=[
                    WorkspaceSource(
                        path=ti.source.path,
                        sheet=ti.source.sheet,
                        name=ti.name,
                        options=ti.source.options.to_dict(),
                        col_overrides=dict(ti.source.col_overrides),
                    )
                    for ti in all_tables
                    if ti.source is not None
                ],
                scripts=scripts,
                compares=compares,
                mode=mode,
                derived_tables=derived_list,
                dirty_overrides=dirty_overrides,
                views=views_list,
            )
            ws.save(path)
            prog.report(1.0, "工作区已写入磁盘")
            return derived_list, dirty_overrides

        res = run_task(self, "正在保存工作区", work, on_cancel=self.engine.interrupt)
        if res.cancelled:
            self.status_msg.setText("已取消保存工作区（未写入文件）")
            return
        if res.error is not None:
            QMessageBox.critical(self, "保存工作区失败", str(res.error))
            return
        derived_list, dirty_overrides = res.value
        self.workspace_path = path
        note = (
            "（已一并保存中间表、视图与内存修改快照；原 Excel 文件未改动）"
            if (derived_list or dirty_overrides or views_list)
            else ""
        )
        self.status_msg.setText(f"✔ 工作区已保存：{path}{note}")

    def _confirm_workspace_discard(self) -> bool:
        """Ask before replacing the current in-memory workspace when it has unsaved table edits."""
        dirty = [ti.name for ti in self.engine.tables() if ti.source and ti.source.dirty]
        if not dirty:
            return True
        ans = QMessageBox.question(
            self,
            "有未保存的表修改",
            "当前工作区中以下表在内存中有未写回原文件的修改：\n\n"
            + "、".join(dirty)
            + "\n\n打开新工作区将替换当前内存表。确定继续吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return ans == QMessageBox.Yes

    def open_workspace_file(self, path: str) -> bool:
        """Open a specific .esql path (menu / drag-and-drop) with the same dirty confirmation."""
        if not self._confirm_workspace_discard():
            return False
        self._load_workspace_file(path)
        return True

    def open_workspace(self) -> None:
        if not self._confirm_workspace_discard():
            return
        path, _ = QFileDialog.getOpenFileName(self, "打开工作区", "", "ExcelSQL 工作区 (*.esql)")
        if path:
            self._load_workspace_file(path)

    def _load_workspace_file(self, path: str) -> None:
        try:
            ws = Workspace.load(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "打开工作区失败", str(exc))
            return
        for vname, _ in list(self.engine.user_views()):
            self.engine.remove_view(vname)
        for t in list(self.engine.table_names()):
            self.engine.remove_table(t)
        self.engine.last_view_sync_warnings = []
        missing: list[str] = []
        override_warns: list[str] = []
        loaded_src: list[str] = []
        n_src = len(ws.sources)
        n_der = len(ws.derived_tables)
        src_span = 0.72 if n_der else 0.92
        der_span = 0.20 if n_der else 0.0

        def work(prog) -> None:
            for i, s in enumerate(ws.sources):
                sub = prog.slice(
                    src_span * i / max(1, n_src),
                    src_span * (i + 1) / max(1, n_src),
                    prefix=f"[{i + 1}/{max(1, n_src)}] {os.path.basename(s.path)} · ",
                )
                if not os.path.exists(s.path):
                    missing.append(s.path)
                    continue
                try:
                    info = self.engine.add_source(
                        s.path,
                        s.sheet,
                        s.name,
                        LoadOptions.from_dict(s.options),
                        replace=True,
                        col_overrides=s.col_overrides,
                        progress=sub,
                    )
                    if info.name in ws.dirty_overrides:
                        sub.report(0.95, f"正在恢复表「{info.name}」的内存修改快照…")
                        self.engine.put_arrow_table(info.name, decode_arrow_table(ws.dirty_overrides[info.name]))
                        info.dirty = True
                    else:
                        override_warns.extend(self.engine.last_override_warnings)
                    loaded_src.append(info.name)
                except OperationCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    missing.append(f"{s.path} ({exc})")

            for j, dt_item in enumerate(ws.derived_tables):
                dname = dt_item.get("name")
                b64 = dt_item.get("parquet_b64")
                if not (dname and b64):
                    continue
                sub = prog.slice(
                    src_span + der_span * j / max(1, n_der),
                    src_span + der_span * (j + 1) / max(1, n_der),
                    prefix=f"中间表「{dname}」 · ",
                )
                try:
                    sub.report(0.05, f"正在解码中间表「{dname}」…")
                    tbl = decode_arrow_table(b64)
                    sub.report(0.55, f"正在写入 DuckDB 表「{dname}」（{tbl.num_rows:,} 行）…")
                    self.engine.put_arrow_table(dname, tbl)
                except OperationCancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    missing.append(f"中间表 {dname} ({exc})")

            pending_views = [v for v in ws.views if v.get("name") and v.get("sql")]
            prog.report(0.94, f"正在重建 {len(pending_views)} 个视图…")
            for _pass in range(max(1, len(pending_views))):
                if not pending_views:
                    break
                next_pending: list[dict] = []
                progressed = False
                for v_item in pending_views:
                    try:
                        with self.engine.lock:
                            self.engine.con.execute(v_item["sql"])
                        progressed = True
                    except Exception:  # noqa: BLE001
                        next_pending.append(v_item)
                pending_views = next_pending
                if not progressed:
                    break
            for v_item in pending_views:
                missing.append(f"视图 {v_item.get('name')}（依赖对象不存在）")
            prog.report(1.0, "工作区数据加载完成")

        res = run_task(self, "正在打开工作区", work, on_cancel=self.engine.interrupt)
        self._sync_catalog()
        if res.cancelled or res.error is not None:
            # The workspace was only partially loaded: never associate it with the target
            # .esql file (otherwise a later Ctrl+S would overwrite the intact original with
            # the incomplete state).  Scripts / compares / mode are kept as they were.
            self.workspace_path = None
            if res.cancelled:
                self.status_msg.setText(
                    f"已取消打开工作区（已加载 {len(loaded_src)}/{n_src} 个数据源；未与原文件关联，原文件未被修改）"
                )
                QMessageBox.warning(
                    self,
                    "工作区打开已取消",
                    f"已取消打开工作区：仅加载了 {len(loaded_src)}/{n_src} 个数据源，"
                    "当前工作区内容不完整且未与原工作区文件关联。\n\n"
                    "原 .esql 文件未被修改；如需保存当前内容，将提示另存为新文件。"
                    "建议重新打开原工作区以恢复完整状态。",
                )
            else:
                self.status_msg.setText("打开工作区失败（未与原文件关联）")
                QMessageBox.critical(self, "打开工作区失败", str(res.error))
            return
        self.editor_area.load_scripts(ws.scripts)
        self.saved_compares = [CompareSpec.from_dict(d) for d in ws.compares]
        idx = 0 if ws.mode == "oracle" else 1
        self.mode_combo.setCurrentIndex(idx)
        self.workspace_path = path
        if missing:
            QMessageBox.warning(self, "部分数据源未找到", "以下文件或表未能加载：\n" + "\n".join(missing))
        override_warns = list(dict.fromkeys(override_warns))
        if override_warns:
            QMessageBox.warning(
                self,
                "字段类型记忆提示",
                "重新打开工作区时已按保存的字段类型重新转换数据，以下值无法转换并已置为 NULL：\n"
                + "\n".join(override_warns),
            )
        self.status_msg.setText(f"✔ 已加载工作区：{os.path.basename(path)}")

    def import_sql_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入 SQL 文件", "", "SQL 脚本 (*.sql *.txt);;所有文件 (*.*)")
        if not path:
            return
        with open(path, "rb") as f:
            raw = f.read()
        text = raw.decode("utf-8-sig", errors="ignore")
        self.editor_area.add_script_tab(os.path.splitext(os.path.basename(path))[0], text)

    def export_sql_file(self) -> None:
        ed = self.editor_area.current_editor()
        if not ed:
            return
        title = self.editor_area.tabs.tabText(self.editor_area.tabs.currentIndex())
        path, _ = QFileDialog.getSaveFileName(self, "保存 SQL 脚本", f"{title}.sql", "SQL 脚本 (*.sql)")
        if not path:
            return
        if not path.lower().endswith(".sql"):
            path += ".sql"
        with open(path, "w", encoding="utf-8") as f:
            f.write(ed.toPlainText())
        self.status_msg.setText(f"✔ 脚本已保存：{path}")

    # ---------------------------------------------------------------- built-in demo & help
    def load_demo_dataset(self) -> None:
        """Generate 4 realistic Excel files (A, B, C, D) in a demo folder and load sample Oracle comparison scripts."""
        import pyarrow as pa

        demo_dir = os.path.join(tempfile.gettempdir(), "ExcelSQL_演示数据")
        os.makedirs(demo_dir, exist_ok=True)

        files_data = {
            ("A_线上订单.xlsx", "A"): pa.table({
                "客户号": ["C001", "C001", "C002", "C003", "C005"],
                "客户名称": ["华东实业", "华东实业", "星海科技", "远航贸易", "新锐电子"],
                "订单号": ["ON-101", "ON-102", "ON-103", "ON-104", "ON-105"],
                "金额": [1200.50, 800.00, 3500.00, 600.00, 999.00],
                "下单日期": [_dt.date(2026, 3, 5), _dt.date(2026, 3, 12), _dt.date(2026, 3, 15), _dt.date(2026, 3, 18), _dt.date(2026, 3, 25)],
            }),
            ("B_线下订单.xlsx", "B"): pa.table({
                "客户号": ["C001", "C002", "C004"],
                "客户名称": ["华东实业", "星海科技", "北辰集团"],
                "订单号": ["OF-201", "OF-202", "OF-203"],
                "金额": [500.00, 1500.00, 2000.00],
                "下单日期": [_dt.date(2026, 3, 8), _dt.date(2026, 3, 16), _dt.date(2026, 3, 20)],
            }),
            ("C_手工补单.xlsx", "C"): pa.table({
                "客户号": ["C003"],
                "客户名称": ["远航贸易"],
                "订单号": ["MN-301"],
                "金额": [400.00],
                "下单日期": [_dt.date(2026, 3, 22)],
            }),
            ("D_财务总账汇总.xlsx", "D"): pa.table({
                "客户号": ["C001", "C002", "C003", "C004", "C006"],
                "客户名称": ["华东实业", "星海科技", "远航贸易", "北辰集团", "未知往来户"],
                "入账总金额": [2500.50, 4800.00, 1000.00, 2000.00, 320.00],
                "账期": ["2026-03", "2026-03", "2026-03", "2026-03", "2026-03"],
            }),
        }

        opts = LoadOptions()
        demo_view_warnings: list[str] = []
        for (fname, alias), tbl in files_data.items():
            fpath = os.path.join(demo_dir, fname)
            export_xlsx(fpath, [SheetSpec("Sheet1", tbl)])
            self.engine.add_source(fpath, "Sheet1", alias, opts, replace=True)
            demo_view_warnings.extend(self.engine.last_view_sync_warnings)
        demo_view_warnings = list(dict.fromkeys(demo_view_warnings))
        if demo_view_warnings:
            QMessageBox.warning(
                self,
                "依赖视图失效提示",
                f"演示数据覆盖了同名表，以下 {len(demo_view_warnings)} 个依赖视图因列结构变化当前已失效：\n"
                + "、".join(demo_view_warnings),
            )

        demo_sql = (
            "-- 【演示1】A表(线上) + B表(线下) + C表(补单) 按客户号汇总金额，与 D表(财务总账) 核对差异（按 F8 执行）\n"
            "WITH abc AS (\n"
            "    SELECT 客户号, MAX(客户名称) AS 客户名称, COUNT(*) AS 订单笔数, SUM(金额) AS 业务合计\n"
            "    FROM (\n"
            "        SELECT 客户号, 客户名称, 金额 FROM A\n"
            "        UNION ALL\n"
            "        SELECT 客户号, 客户名称, 金额 FROM B\n"
            "        UNION ALL\n"
            "        SELECT 客户号, 客户名称, 金额 FROM C\n"
            "    )\n"
            "    GROUP BY 客户号\n"
            ")\n"
            "SELECT\n"
            "    NVL(abc.客户号, d.客户号) AS 客户号,\n"
            "    NVL(abc.客户名称, d.客户名称) AS 客户名称,\n"
            "    NVL(abc.订单笔数, 0) AS 业务笔数,\n"
            "    abc.业务合计,\n"
            "    d.入账总金额 AS 财务总账,\n"
            "    NVL(abc.业务合计, 0) - NVL(d.入账总金额, 0) AS 差异金额,\n"
            "    CASE\n"
            "        WHEN abc.客户号 IS NULL THEN '仅财务D表有'\n"
            "        WHEN d.客户号 IS NULL THEN '仅业务ABC有'\n"
            "        WHEN abc.业务合计 <> d.入账总金额 THEN '金额不一致'\n"
            "        ELSE '完全一致'\n"
            "    END AS 对账结果\n"
            "FROM abc\n"
            "FULL OUTER JOIN D d ON abc.客户号 = d.客户号\n"
            "ORDER BY DECODE(对账结果, '金额不一致', 1, '仅业务ABC有', 2, '仅财务D表有', 3, 4), 客户号;\n\n"
            "-- 【演示2】使用 Oracle MINUS 找出业务表有、但财务 D 表没有的客户号（把光标放到下面语句按 F8）\n"
            "SELECT 客户号 FROM A UNION SELECT 客户号 FROM B UNION SELECT 客户号 FROM C\n"
            "MINUS\n"
            "SELECT 客户号 FROM D;\n"
        )
        self.editor_area.add_script_tab("四表对账演示 (A+B+C对比D)", demo_sql)
        self._sync_catalog()
        self.execute_from_editor(run_all=False)

    def show_oracle_help(self) -> None:
        doc_path = resource_path("docs", "oracle_compat.md")
        md = ""
        if os.path.exists(doc_path):
            with open(doc_path, "r", encoding="utf-8") as f:
                md = f.read()
        dlg = QDialog(self)
        dlg.setWindowTitle("Oracle SQL 兼容语法与内置函数速查手册")
        dlg.resize(860, 620)
        lay = QVBoxLayout(dlg)
        browser = QTextBrowser(dlg)
        browser.setMarkdown(md or "未找到文档文件。")
        lay.addWidget(browser)
        dlg.exec()

    def closeEvent(self, event: QCloseEvent) -> None:
        dirty = [ti.name for ti in self.engine.tables() if ti.source and ti.source.dirty]
        if dirty:
            ans = QMessageBox.question(
                self,
                "有未保存的表修改",
                "以下表在内存中有增删改修改，尚未“写回原文件”或“另存为新文件”：\n\n"
                + "、".join(dirty)
                + "\n\n直接退出将保留原 Excel 文件不变、放弃内存修改。确定直接退出吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                event.ignore()
                return
        super().closeEvent(event)
