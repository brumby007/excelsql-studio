"""High-performance Arrow-backed result table view, comparison report tab and log/history tabs."""
from __future__ import annotations

import datetime as _dt
import decimal
import os
from typing import Callable

import pyarrow as pa
from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QAction, QBrush, QFont, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core.compare import STATUS_COL, STATUSES, CompareResult
from ..core.engine import Engine, EngineError, qi
from ..core.exporter import SheetSpec, export_xlsx, save_table
from ..core.progress import OperationCancelled
from .progress_dialog import run_task
from .theme import Colors, code_font


def _is_arrow_numeric(t: pa.DataType) -> bool:
    return (
        pa.types.is_integer(t)
        or pa.types.is_floating(t)
        or pa.types.is_decimal(t)
    )


def format_cell(v) -> str:
    if v is None:
        return "(NULL)"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e16:
            return f"{int(v)}"
        return f"{v:.15g}"
    if isinstance(v, decimal.Decimal):
        s = format(v, "f")
        return s.rstrip("0").rstrip(".") if "." in s else s
    if isinstance(v, _dt.datetime):
        if v.hour == 0 and v.minute == 0 and v.second == 0 and v.microsecond == 0:
            return v.strftime("%Y-%m-%d")
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, _dt.date):
        return v.isoformat()
    return str(v)


def raw_text_for_copy(v) -> str:
    if v is None:
        return ""
    return format_cell(v)


class ArrowTableModel(QAbstractTableModel):
    """Virtual table model reading cells directly from a `pyarrow.Table` on paint."""

    def __init__(
        self,
        table: pa.Table,
        highlight: dict[str, str] | None = None,
        hidden: set[str] | None = None,
        status_col: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._highlight = highlight or {}
        self._hidden = hidden or set()
        self._status_col = status_col
        self._null_font = QFont()
        self._null_font.setItalic(True)
        self._bold_font = QFont()
        self._bold_font.setBold(True)
        self.set_table(table)

    def set_table(self, table: pa.Table) -> None:
        self.beginResetModel()
        self._full_table = table
        names = table.column_names
        self._vis_indices = [i for i, n in enumerate(names) if n not in self._hidden]
        self._vis_names = [names[i] for i in self._vis_indices]
        self._cols = [table.column(i) for i in self._vis_indices]
        self._numeric = [_is_arrow_numeric(table.schema.field(i).type) for i in self._vis_indices]
        self._flag_cols: dict[int, pa.ChunkedArray] = {}
        for vis_pos, name in enumerate(self._vis_names):
            flag_name = self._highlight.get(name)
            if flag_name and flag_name in names:
                self._flag_cols[vis_pos] = table.column(flag_name)
        self._status_vis_pos = (
            self._vis_names.index(self._status_col)
            if (self._status_col and self._status_col in self._vis_names)
            else -1
        )
        self._colors = Colors.get()
        self.endResetModel()

    @property
    def full_table(self) -> pa.Table:
        return self._full_table

    def visible_table(self) -> pa.Table:
        if not self._hidden:
            return self._full_table
        return self._full_table.select(self._vis_names)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else self._full_table.num_rows

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._vis_indices)

    def raw_value(self, row: int, col: int):
        return self._cols[col][row].as_py()

    def is_numeric_col(self, col: int) -> bool:
        return 0 <= col < len(self._numeric) and self._numeric[col]

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        r, c = index.row(), index.column()
        if role == Qt.DisplayRole:
            return format_cell(self._cols[c][r].as_py())
        if role == Qt.TextAlignmentRole:
            if self._numeric[c]:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            if c == self._status_vis_pos:
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            v = self._cols[c][r].as_py()
            if c in self._flag_cols and self._flag_cols[c][r].as_py():
                return QBrush(self._colors["diff_fg"])
            if c == self._status_vis_pos and v in self._colors["status"]:
                return QBrush(self._colors["status"][v][1])
            if v is None:
                return QBrush(self._colors["null_fg"])
            return None
        if role == Qt.BackgroundRole:
            if c in self._flag_cols and self._flag_cols[c][r].as_py():
                return QBrush(self._colors["diff_bg"])
            if c == self._status_vis_pos:
                v = self._cols[c][r].as_py()
                if v in self._colors["status"]:
                    return QBrush(self._colors["status"][v][0])
            return None
        if role == Qt.FontRole:
            v = self._cols[c][r].as_py()
            if v is None:
                return self._null_font
            if c == self._status_vis_pos or (c in self._flag_cols and self._flag_cols[c][r].as_py()):
                return self._bold_font
            return None
        return None

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if role != Qt.DisplayRole:
            return None
        if orientation == Qt.Horizontal:
            return self._vis_names[section] if 0 <= section < len(self._vis_names) else ""
        return str(section + 1)


class ResultGridWidget(QWidget):
    """One query result tab: quick filter, sortable Arrow grid, Excel-style selection stats & export."""

    tableCreated = Signal()

    def __init__(
        self,
        engine: Engine,
        table: pa.Table,
        sql: str = "",
        duck_sql: str = "",
        elapsed: float = 0.0,
        highlight: dict[str, str] | None = None,
        hidden: set[str] | None = None,
        status_col: str | None = None,
        compare_result: CompareResult | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.engine = engine
        self.base_table = table
        self.sql = sql
        self.duck_sql = duck_sql
        self.elapsed = elapsed
        self.highlight = highlight or {}
        self.hidden = hidden or set()
        self.status_col = status_col
        self.compare_result = compare_result
        self._status_filter: str | None = None
        self._sort_col: str | None = None
        self._sort_asc: bool = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 4)
        layout.setSpacing(5)

        # Optional comparison summary bar (chips + warning banner + colored Excel report button)
        if compare_result is not None:
            layout.addLayout(self._build_compare_header(compare_result))
            if compare_result.warnings:
                warn_lbl = QLabel("⚠️ " + "  ".join(compare_result.warnings))
                warn_lbl.setWordWrap(True)
                warn_lbl.setStyleSheet(
                    "background: #FFF4CE; color: #7A4F01; padding: 5px 8px; border-radius: 4px;"
                )
                layout.addWidget(warn_lbl)

        # Toolbar row: filter input + export / save-as-table buttons
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("🔍 在当前结果中快速筛选（输入关键字回车，或输入 DuckDB 条件如：金额 > 1000）…")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.returnPressed.connect(self._apply_filter_and_sort)
        self.filter_edit.textChanged.connect(lambda txt: self._apply_filter_and_sort() if txt == "" else None)
        bar.addWidget(self.filter_edit, 1)

        btn_filter = QPushButton("筛选")
        btn_filter.clicked.connect(self._apply_filter_and_sort)
        bar.addWidget(btn_filter)

        btn_copy = QPushButton("复制全部(含表头)")
        btn_copy.clicked.connect(lambda: self.copy_all(with_headers=True))
        bar.addWidget(btn_copy)

        btn_save_tbl = QPushButton("存为中间表…")
        btn_save_tbl.setToolTip("将当前结果保存为左侧中间表，可继续用 SQL 二次查询")
        btn_save_tbl.clicked.connect(self.save_as_derived_table)
        bar.addWidget(btn_save_tbl)

        self.chk_csv_safe = QCheckBox("CSV防公式")
        self.chk_csv_safe.setChecked(True)
        self.chk_csv_safe.setToolTip(
            "导出 CSV 时自动为 =、+、-、@ 及制表符/回车换行(\\t/\\r/\\n)开头的非数字单元格（含表头与前导行）加单引号前缀，防止 Excel 打开时误执行公式"
        )
        bar.addWidget(self.chk_csv_safe)

        btn_xlsx = QPushButton("导出 Excel / CSV…")
        btn_xlsx.clicked.connect(self.export_to_file)
        bar.addWidget(btn_xlsx)

        layout.addLayout(bar)

        # Table view
        self.model = ArrowTableModel(
            table, highlight=self.highlight, hidden=self.hidden, status_col=self.status_col, parent=self
        )
        self.view = QTableView(self)
        self.view.setModel(self.model)
        self.view.setAlternatingRowColors(True)
        self.view.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.verticalHeader().setDefaultSectionSize(25)
        hh = self.view.horizontalHeader()
        hh.setSectionsClickable(True)
        hh.setSortIndicatorShown(True)
        hh.sectionClicked.connect(self._on_header_clicked)
        hh.setStretchLastSection(False)
        self._auto_size_columns()

        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._show_context_menu)
        self.view.selectionModel().selectionChanged.connect(self._update_selection_stats)

        act_copy = QAction("复制选中单元格", self.view)
        act_copy.setShortcut(QKeySequence.Copy)
        act_copy.setShortcutContext(Qt.WidgetShortcut)
        act_copy.triggered.connect(lambda: self.copy_selection(with_headers=False))
        self.view.addAction(act_copy)

        layout.addWidget(self.view, 1)

        # Footer info bar (row count, elapsed, Excel-style selection Sum / Avg / Count)
        foot = QHBoxLayout()
        self.info_label = QLabel()
        self._refresh_info_label()
        foot.addWidget(self.info_label)
        foot.addStretch(1)
        self.sel_label = QLabel("")
        self.sel_label.setObjectName("hint")
        foot.addWidget(self.sel_label)
        layout.addLayout(foot)

    # ---------------------------------------------------------------- compare chips
    def _build_compare_header(self, cr: CompareResult) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)
        self._chip_buttons: list[QPushButton] = []
        total = cr.table.num_rows
        items = [
            (None, f"全部 ({total:,})"),
            ("不一致", f"⚠️ 值不一致 ({cr.summary.get('不一致', 0):,})"),
            ("仅左表", f"◀ 仅左表有 ({cr.summary.get('仅左表', 0):,})"),
            ("仅右表", f"▶ 仅右表有 ({cr.summary.get('仅右表', 0):,})"),
            ("一致", f"✅ 完全一致 ({cr.summary.get('一致', 0):,})"),
        ]
        for key, label in items:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setChecked(key is None)
            b.clicked.connect(lambda _=False, k=key, btn=b: self._set_status_filter(k, btn))
            self._chip_buttons.append(b)
            row.addWidget(b)
        row.addStretch(1)
        btn_report = QPushButton("📗 导出彩色比对报告 (Excel)…")
        btn_report.setStyleSheet("font-weight: bold;")
        btn_report.clicked.connect(self.export_compare_report)
        row.addWidget(btn_report)
        return row

    def _set_status_filter(self, status_key: str | None, clicked_btn: QPushButton) -> None:
        for b in getattr(self, "_chip_buttons", []):
            b.setChecked(b is clicked_btn)
        self._status_filter = status_key
        self._apply_filter_and_sort()

    # ---------------------------------------------------------------- filter & sort
    def _on_header_clicked(self, vis_col: int) -> None:
        col_name = self.model.headerData(vis_col, Qt.Horizontal)
        if not col_name:
            return
        if self._sort_col == col_name:
            self._sort_asc = not self._sort_asc
        else:
            self._sort_col = col_name
            self._sort_asc = True
        self.view.horizontalHeader().setSortIndicator(
            vis_col, Qt.AscendingOrder if self._sort_asc else Qt.DescendingOrder
        )
        self._apply_filter_and_sort()

    def _apply_filter_and_sort(self) -> None:
        clauses: list[str] = []
        if self._status_filter:
            clauses.append(f"{qi(STATUS_COL)} = '{self._status_filter}'")
        kw = self.filter_edit.text().strip()
        if kw:
            vis_cols = [n for n in self.base_table.column_names if n not in self.hidden]
            # First try raw WHERE predicate if user typed operators like >, <, =, LIKE, IS
            used_raw = False
            if any(op in kw.upper() for op in (">", "<", "=", " LIKE ", " IN ", " IS ", " BETWEEN ")):
                try:
                    test_where = " AND ".join(clauses + [f"({kw})"])
                    tail = f"WHERE {test_where}"
                    if self._sort_col:
                        tail += f" ORDER BY {qi(self._sort_col)} {'ASC' if self._sort_asc else 'DESC'} NULLS LAST"
                    sub = self.engine.query_on_arrow(self.base_table, tail)
                    self.model.set_table(sub)
                    self._refresh_info_label()
                    return
                except Exception:  # noqa: BLE001
                    used_raw = False
            if not used_raw and vis_cols:
                esc = kw.replace("'", "''")
                ors = " OR ".join(f"contains(lower(COALESCE(CAST({qi(c)} AS VARCHAR), '')), lower('{esc}'))" for c in vis_cols)
                clauses.append(f"({ors})")

        tail = ""
        if clauses:
            tail += "WHERE " + " AND ".join(clauses)
        if self._sort_col:
            tail += f" ORDER BY {qi(self._sort_col)} {'ASC' if self._sort_asc else 'DESC'} NULLS LAST"

        if not tail:
            self.model.set_table(self.base_table)
        else:
            try:
                sub = self.engine.query_on_arrow(self.base_table, tail)
                self.model.set_table(sub)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self, "筛选失败", str(exc))
        self._refresh_info_label()

    def _auto_size_columns(self) -> None:
        sample_rows = min(60, self.model.rowCount())
        for c in range(self.model.columnCount()):
            head = str(self.model.headerData(c, Qt.Horizontal) or "")
            max_w = len(head.encode("gbk", errors="ignore")) * 8 + 30
            for r in range(sample_rows):
                txt = format_cell(self.model.raw_value(r, c))
                w = len(txt[:50].encode("gbk", errors="ignore")) * 7 + 22
                if w > max_w:
                    max_w = w
            self.view.setColumnWidth(c, max(75, min(320, max_w)))

    def _refresh_info_label(self) -> None:
        cur = self.model.rowCount()
        tot = self.base_table.num_rows
        if cur != tot:
            self.info_label.setText(f"显示 {cur:,} / 共 {tot:,} 行 · {self.model.columnCount()} 列 · 耗时 {self.elapsed:.3f}s")
        else:
            self.info_label.setText(f"共 {tot:,} 行 · {self.model.columnCount()} 列 · 耗时 {self.elapsed:.3f}s")

    # ---------------------------------------------------------------- selection stats & copy
    def _update_selection_stats(self) -> None:
        indexes = self.view.selectionModel().selectedIndexes()
        if len(indexes) <= 1:
            self.sel_label.setText("")
            return
        if len(indexes) > 50_000:
            self.sel_label.setText(f"已选 {len(indexes):,} 个单元格")
            return
        num_count = 0
        non_null = 0
        total = 0.0
        min_v: float | None = None
        max_v: float | None = None
        for idx in indexes:
            v = self.model.raw_value(idx.row(), idx.column())
            if v is not None:
                non_null += 1
                if isinstance(v, (int, float, decimal.Decimal)) and not isinstance(v, bool):
                    fv = float(v)
                    num_count += 1
                    total += fv
                    min_v = fv if min_v is None or fv < min_v else min_v
                    max_v = fv if max_v is None or fv > max_v else max_v
        if num_count >= 2:
            avg = total / num_count
            self.sel_label.setText(
                f"计数: {non_null:,}  |  数值求和: {total:,.4g}  |  平均值: {avg:,.4g}  |  最小: {min_v:,.4g}  |  最大: {max_v:,.4g}"
            )
        else:
            self.sel_label.setText(f"已选 {len(indexes):,} 格（非空 {non_null:,}）")

    def copy_selection(self, with_headers: bool = False) -> None:
        indexes = self.view.selectionModel().selectedIndexes()
        if not indexes:
            return
        rows = sorted({i.row() for i in indexes})
        cols = sorted({i.column() for i in indexes})
        selected_set = {(i.row(), i.column()) for i in indexes}
        lines: list[str] = []
        if with_headers:
            lines.append("\t".join(str(self.model.headerData(c, Qt.Horizontal)) for c in cols))
        for r in rows:
            cells = [
                raw_text_for_copy(self.model.raw_value(r, c)) if (r, c) in selected_set else ""
                for c in cols
            ]
            lines.append("\t".join(cells))
        QGuiApplication.clipboard().setText("\n".join(lines))

    def copy_all(self, with_headers: bool = True) -> None:
        if self.model.rowCount() > 200_000:
            ans = QMessageBox.question(
                self,
                "行数较多",
                f"当前结果有 {self.model.rowCount():,} 行，复制到剪贴板可能占用较多内存，建议使用“导出 Excel/CSV”。仍要复制吗？",
            )
            if ans != QMessageBox.Yes:
                return
        cols = list(range(self.model.columnCount()))
        lines: list[str] = []
        if with_headers:
            lines.append("\t".join(str(self.model.headerData(c, Qt.Horizontal)) for c in cols))
        for r in range(self.model.rowCount()):
            lines.append("\t".join(raw_text_for_copy(self.model.raw_value(r, c)) for c in cols))
        QGuiApplication.clipboard().setText("\n".join(lines))
        self.sel_label.setText(f"已复制 {self.model.rowCount():,} 行到剪贴板，可直接粘贴至 Excel")

    def _show_context_menu(self, pos) -> None:
        menu = QMenu(self)
        menu.addAction("复制选中内容 (Ctrl+C)", lambda: self.copy_selection(False))
        menu.addAction("复制选中内容（含表头）", lambda: self.copy_selection(True))
        menu.addAction("复制全部结果（含表头）", lambda: self.copy_all(True))
        menu.addSeparator()
        menu.addAction("将当前结果保存为中间表…", self.save_as_derived_table)
        menu.addAction("导出为 Excel / CSV…", self.export_to_file)
        if self.compare_result is not None:
            menu.addAction("导出彩色比对报告 (Excel)…", self.export_compare_report)
        menu.exec(self.view.viewport().mapToGlobal(pos))

    # ---------------------------------------------------------------- export & save table
    def save_as_derived_table(self) -> None:
        default_name = self.engine.unique_name("中间表")
        name, ok = QInputDialog.getText(self, "保存为中间表", "新表名称（可直接用于后续 SQL 查询）：", text=default_name)
        if not ok or not name.strip():
            return
        tname = name.strip()
        vis = self.model.visible_table()

        def work(prog) -> None:
            prog.report(0.05, f"正在把 {vis.num_rows:,} 行写入 DuckDB 中间表「{tname}」…")
            prog.check()
            with self.engine.lock:
                self.engine.con.register("__save_res", vis)
                try:
                    self.engine.con.execute(f"CREATE OR REPLACE TABLE {qi(tname)} AS SELECT * FROM __save_res")
                finally:
                    self.engine.con.unregister("__save_res")
            if prog.cancelled:
                # Cancel arrived while the CREATE TABLE was running: roll the new table back
                # so a cancelled action never leaves a table behind.
                try:
                    self.engine.remove_table(tname)
                except Exception:  # noqa: BLE001
                    pass
                raise OperationCancelled()

        res = run_task(self, f"正在创建中间表「{tname}」", work, on_cancel=self.engine.interrupt)
        if res.cancelled:
            return
        if res.error is not None:
            QMessageBox.critical(self, "创建中间表失败", str(res.error))
            return
        self.tableCreated.emit()
        QMessageBox.information(self, "已创建中间表", f"中间表「{tname}」已创建（{vis.num_rows:,} 行），可在左侧列表中查看或用 SQL 继续查询。")

    def export_to_file(self) -> None:
        if self.compare_result is not None:
            self.export_compare_report()
            return
        path, filt = QFileDialog.getSaveFileName(
            self,
            "导出查询结果",
            "查询结果.xlsx",
            "Excel 工作簿 (*.xlsx);;CSV 逗号分隔文件 (*.csv)",
        )
        if not path:
            return
        if not path.lower().endswith((".xlsx", ".csv")):
            path += ".csv" if "csv" in filt.lower() else ".xlsx"
        base = os.path.basename(path)
        total_rows = self.model.rowCount()
        # Grab model/UI state in the main thread; the worker only touches plain data.
        full_tbl = self.model.full_table
        vis_tbl = self.model.visible_table()
        csv_safe = self.chk_csv_safe.isChecked()
        highlight, hidden, status_col = self.highlight, self.hidden, self.status_col

        def work(prog) -> int:
            prog.report(0.02, f"正在准备导出数据（{total_rows:,} 行）…")
            prog.check()
            if path.lower().endswith(".xlsx"):
                export_xlsx(
                    path,
                    [
                        SheetSpec(
                            name="查询结果",
                            table=full_tbl,
                            highlight=highlight,
                            hidden=hidden,
                            status_col=status_col,
                        )
                    ],
                    progress=lambda done, tot: (
                        prog.report(
                            0.08 + 0.88 * min(1.0, done / max(1, tot)),
                            f"正在写入 {base}：{done:,}/{max(1, tot):,} 行…",
                        ),
                        prog.check(),
                    ),
                )
            else:
                save_table(
                    vis_tbl,
                    path,
                    escape_csv_formulas=csv_safe,
                    progress=lambda done, tot: (
                        prog.report(
                            0.08 + 0.88 * min(1.0, done / max(1, tot)),
                            f"正在写入 {base}：{done:,}/{max(1, tot):,} 行…",
                        ),
                        prog.check(),
                    ),
                )
            return total_rows

        res = run_task(self, "正在导出查询结果", work, on_cancel=self.engine.interrupt)
        if res.cancelled:
            return
        if res.error is not None:
            QMessageBox.critical(self, "导出失败", str(res.error))
            return
        QMessageBox.information(self, "导出成功", f"已导出 {res.value:,} 行到：\n{path}")

    def export_compare_report(self) -> None:
        cr = self.compare_result
        if cr is None:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出彩色比对报告", f"{cr.spec.title}_比对报告.xlsx", "Excel 工作簿 (*.xlsx)"
        )
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        base = os.path.basename(path)
        total_rows = max(1, cr.table.num_rows * 2)

        def work(prog) -> None:
            prog.report(0.02, "正在整理差异明细…")
            prog.check()
            summary_tbl = pa.table(
                {
                    "比对分类": STATUSES + ["合计"],
                    "记录条数": [cr.summary.get(s, 0) for s in STATUSES] + [cr.table.num_rows],
                }
            )
            diffs_only = self.engine.query_on_arrow(cr.table, f"WHERE {qi(STATUS_COL)} <> '一致'")
            sheets = [
                SheetSpec("比对汇总", summary_tbl, status_col="比对分类"),
                SheetSpec(
                    "差异与未匹配",
                    diffs_only,
                    highlight=cr.highlight,
                    hidden=cr.hidden,
                    status_col=STATUS_COL,
                ),
                SheetSpec(
                    "全部明细",
                    cr.table,
                    highlight=cr.highlight,
                    hidden=cr.hidden,
                    status_col=STATUS_COL,
                ),
            ]
            prog.report(0.10, f"正在写入比对报告：{base}（共 {total_rows:,} 行数据）…")
            export_xlsx(
                path,
                sheets,
                progress=lambda done, tot: (
                    prog.report(
                        0.10 + 0.86 * min(1.0, done / max(1, tot)),
                        f"正在写入 {base}：{done:,}/{max(1, tot):,} 行…",
                    ),
                    prog.check(),
                ),
            )

        res = run_task(self, "正在导出彩色比对报告", work, on_cancel=self.engine.interrupt)
        if res.cancelled:
            return
        if res.error is not None:
            QMessageBox.critical(self, "导出失败", str(res.error))
            return
        QMessageBox.information(
            self,
            "比对报告已导出",
            f"已生成多页彩色标注 Excel 比对报告（含汇总、差异明细与全量明细）：\n{path}",
        )


class ResultArea(QTabWidget):
    """Bottom pane holding result tabs, execution messages/DuckDB SQL log, and SQL history."""

    historyActivated = Signal(str)
    catalogChanged = Signal()

    def __init__(self, engine: Engine, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.engine = engine
        self.setObjectName("resultTabs")
        self.setTabsClosable(True)
        self.tabCloseRequested.connect(self._close_tab)

        # Permanent tab 1: Messages / Translated SQL
        self.log_view = QPlainTextEdit(self)
        self.log_view.setReadOnly(True)
        self.log_view.setFont(code_font(10))
        self.addTab(self.log_view, "消息与转换日志")

        # Permanent tab 2: Execution History
        hist_container = QWidget(self)
        hl = QVBoxLayout(hist_container)
        hl.setContentsMargins(6, 6, 6, 6)
        self.hist_search = QLineEdit()
        self.hist_search.setPlaceholderText("🔍 搜索历史 SQL（双击任意记录可插入到编辑器）…")
        self.hist_search.setClearButtonEnabled(True)
        self.hist_search.textChanged.connect(self._filter_history)
        hl.addWidget(self.hist_search)

        self.hist_table = QTableWidget(0, 4, hist_container)
        self.hist_table.setHorizontalHeaderLabels(["时间", "状态 / 行数", "耗时", "SQL 语句"])
        self.hist_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.hist_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.hist_table.horizontalHeader().setStretchLastSection(True)
        self.hist_table.setColumnWidth(0, 145)
        self.hist_table.setColumnWidth(1, 130)
        self.hist_table.setColumnWidth(2, 80)
        self.hist_table.cellDoubleClicked.connect(self._on_history_double_click)
        hl.addWidget(self.hist_table, 1)
        self.addTab(hist_container, "执行历史")

        # Hide close button on the 2 permanent tabs
        for fixed_idx in (0, 1):
            btn = self.tabBar().tabButton(fixed_idx, self.tabBar().ButtonPosition.RightSide)
            if btn:
                btn.hide()

        clear_btn = QToolButton(self)
        clear_btn.setText("关闭所有结果页")
        clear_btn.clicked.connect(self.clear_result_tabs)
        self.setCornerWidget(clear_btn, Qt.TopRightCorner)

    def _close_tab(self, idx: int) -> None:
        if idx >= 2:
            w = self.widget(idx)
            self.removeTab(idx)
            if w:
                w.deleteLater()

    def clear_result_tabs(self) -> None:
        while self.count() > 2:
            self._close_tab(self.count() - 1)

    def append_log(self, text: str) -> None:
        ts = _dt.datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"[{ts}] {text}")

    def record_history(self, sql: str, status: str, elapsed: float) -> None:
        r = 0
        self.hist_table.insertRow(r)
        ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        one_line = " ".join(sql.split())
        items = [
            QTableWidgetItem(ts),
            QTableWidgetItem(status),
            QTableWidgetItem(f"{elapsed:.3f}s"),
            QTableWidgetItem(one_line),
        ]
        items[3].setData(Qt.UserRole, sql)
        for c, it in enumerate(items):
            self.hist_table.setItem(r, c, it)
        while self.hist_table.rowCount() > 300:
            self.hist_table.removeRow(self.hist_table.rowCount() - 1)

    def _filter_history(self, kw: str) -> None:
        k = kw.strip().lower()
        for r in range(self.hist_table.rowCount()):
            it = self.hist_table.item(r, 3)
            full = (it.data(Qt.UserRole) or "").lower() if it else ""
            self.hist_table.setRowHidden(r, bool(k and k not in full))

    def _on_history_double_click(self, row: int, _col: int) -> None:
        it = self.hist_table.item(row, 3)
        if it:
            self.historyActivated.emit(it.data(Qt.UserRole) or it.text())

    def add_query_result(
        self,
        title: str,
        table: pa.Table,
        sql: str,
        duck_sql: str,
        elapsed: float,
        replace_unpinned: bool = False,
    ) -> ResultGridWidget:
        if replace_unpinned:
            self.clear_result_tabs()
        grid = ResultGridWidget(self.engine, table, sql=sql, duck_sql=duck_sql, elapsed=elapsed, parent=self)
        grid.tableCreated.connect(self.catalogChanged.emit)
        idx = self.addTab(grid, f"{title} ({table.num_rows:,})")
        self.setCurrentIndex(idx)
        return grid

    def add_compare_result(self, cr: CompareResult) -> ResultGridWidget:
        grid = ResultGridWidget(
            self.engine,
            cr.table,
            sql=cr.sql,
            duck_sql=cr.sql,
            elapsed=cr.elapsed,
            highlight=cr.highlight,
            hidden=cr.hidden,
            status_col=STATUS_COL,
            compare_result=cr,
            parent=self,
        )
        grid.tableCreated.connect(self.catalogChanged.emit)
        diff_n = cr.summary.get("不一致", 0) + cr.summary.get("仅左表", 0) + cr.summary.get("仅右表", 0)
        idx = self.addTab(grid, f"⚡ {cr.spec.title} (差异 {diff_n:,})")
        self.setCurrentIndex(idx)
        return grid

    def current_result_grid(self) -> ResultGridWidget | None:
        w = self.currentWidget()
        return w if isinstance(w, ResultGridWidget) else None
