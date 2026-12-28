"""Field type management dialog: change several column types of one loaded table at once.

Also hosts `format_type_report`, shared with the column right-click quick action in
`source_panel.py`.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core import coltypes
from ..core.engine import ColumnTypeReport, Engine, qi

_WARN_COLOR = QColor("#D83B01")


def format_type_report(rep: ColumnTypeReport) -> str:
    """Multi-line human readable summary of a ColumnTypeReport (used in confirm dialogs)."""
    lines = [
        f"字段：{rep.table}.{rep.column}",
        f"类型：{coltypes.friendly_type(rep.old_type)}  →  {coltypes.friendly_type(rep.new_type)}",
        f"数据：共 {rep.total:,} 行，其中 {rep.converted:,} 行可成功转换"
        + (f"，{rep.failed:,} 行无法转换" if rep.failed else ""),
    ]
    if rep.failed:
        sample_txt = f"（示例：{'、'.join(repr(x) for x in rep.samples[:5])}）" if rep.samples else ""
        lines.append(f"  · 无法转换的值将被置为 NULL{sample_txt}")
    if rep.leading_zero:
        lines.append(
            f"  · 有 {rep.leading_zero:,} 个值以 0 开头（如 '{rep.leading_zero_sample}'），转为数值后将丢失前导 0"
        )
    for note in rep.notes:
        lines.append(f"  · {note}")
    return "\n".join(lines)


class ColumnTypeDialog(QDialog):
    """Table of all columns with a target-type combo box, sample values and live preview."""

    def __init__(self, engine: Engine, table: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.engine = engine
        self.table = table
        self.reports: list[ColumnTypeReport] = []
        self._combos: list[QComboBox] = []
        self._col_names: list[str] = []
        self._cur_types: list[str] = []

        self.setWindowTitle(f"字段类型管理 — {table}")
        self.resize(920, 500)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        tip = QLabel(
            "把 Excel 里以文本存储的数字 / 日期列改为对应类型后，SUM、AVG、日期比较等即可直接计算。\n"
            "只需在「目标类型」列为要修改的字段选择类型，其余保持“保持不变”。"
            "修改仅作用于当前内存表（表名会出现 *），可右键写回原文件或另存为。"
        )
        tip.setWordWrap(True)
        root.addWidget(tip)

        ti = next((t for t in engine.tables() if t.name.upper() == table.upper()), None)
        cols = list(ti.columns) if ti else []
        samples = self._sample_values(cols)

        self.grid = QTableWidget(len(cols), 5, self)
        self.grid.setHorizontalHeaderLabels(["字段名", "当前类型", "目标类型", "示例值（前 200 行）", "转换预览"])
        self.grid.verticalHeader().setVisible(False)
        self.grid.setSelectionMode(QAbstractItemView.NoSelection)
        self.grid.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.grid.setAlternatingRowColors(True)
        hh = self.grid.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Interactive)
        hh.setSectionResizeMode(4, QHeaderView.Stretch)
        self.grid.setColumnWidth(3, 210)

        for r, (cname, ctype) in enumerate(cols):
            self._col_names.append(cname)
            self._cur_types.append(ctype)
            self.grid.setItem(r, 0, QTableWidgetItem(cname))
            cur_item = QTableWidgetItem(coltypes.friendly_type(ctype))
            cur_item.setToolTip(ctype)
            self.grid.setItem(r, 1, cur_item)

            combo = QComboBox()
            combo.addItem("保持不变", None)
            for kind in coltypes.TARGET_ORDER:
                combo.addItem(coltypes.TARGETS[kind], kind)
            combo.currentIndexChanged.connect(lambda _i, row=r: self._on_combo_changed(row))
            self.grid.setCellWidget(r, 2, combo)
            self._combos.append(combo)

            sample_item = QTableWidgetItem(samples.get(r, ""))
            sample_item.setToolTip(samples.get(r, ""))
            self.grid.setItem(r, 3, sample_item)
            self.grid.setItem(r, 4, QTableWidgetItem(""))
        self.grid.resizeRowsToContents()
        root.addWidget(self.grid, 1)

        self.summary_label = QLabel("尚未选择要更改的字段。")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.button(QDialogButtonBox.Ok).setText("应用更改")
        buttons.button(QDialogButtonBox.Cancel).setText("关闭")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    # ---------------------------------------------------------------- helpers
    def _sample_values(self, cols) -> dict[int, str]:
        out: dict[int, str] = {}
        try:
            tbl = self.engine.query_arrow(f"SELECT * FROM {qi(self.table)} LIMIT 200")
        except Exception:  # noqa: BLE001
            return out
        data = tbl.to_pydict()
        for r, (cname, _ctype) in enumerate(cols):
            if cname not in data:
                continue
            vals: list[str] = []
            seen: set[str] = set()
            for v in data[cname]:
                if v is None:
                    continue
                s = str(v)
                if s in seen:
                    continue
                seen.add(s)
                vals.append(s if len(s) <= 24 else s[:23] + "…")
                if len(vals) >= 3:
                    break
            out[r] = "、".join(vals)
        return out

    def _selected_rows(self) -> list[tuple[int, str, str]]:
        pending: list[tuple[int, str, str]] = []
        for r, combo in enumerate(self._combos):
            kind = combo.currentData()
            if kind:
                pending.append((r, self._col_names[r], kind))
        return pending

    def _set_preview(self, row: int, text: str, warn: bool = False) -> None:
        item = self.grid.item(row, 4)
        if item is None:
            return
        item.setText(text)
        item.setToolTip(text)
        if warn:
            item.setForeground(_WARN_COLOR)
        else:
            item.setData(Qt.ForegroundRole, None)

    def _update_summary(self) -> None:
        pending = self._selected_rows()
        if not pending:
            self.summary_label.setText("尚未选择要更改的字段。")
            return
        names = "、".join(c for _, c, _ in pending)
        self.summary_label.setText(f"已选择 {len(pending)} 个字段将更改类型：{names}")

    def _on_combo_changed(self, row: int) -> None:
        kind = self._combos[row].currentData()
        self._update_summary()
        if not kind:
            self._set_preview(row, "")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            rep = self.engine.analyze_column_type(self.table, self._col_names[row], kind)
        except Exception as exc:  # noqa: BLE001
            self._set_preview(row, f"✖ {exc}", warn=True)
            return
        finally:
            QApplication.restoreOverrideCursor()
        if coltypes.same_type(rep.old_type, rep.new_type):
            self._set_preview(row, f"当前已是 {coltypes.friendly_type(rep.new_type)}，无需更改")
            return
        parts = [f"{rep.converted:,} 行可转换"]
        warn = False
        if rep.failed:
            warn = True
            sample_txt = f"（如 {'、'.join(repr(x) for x in rep.samples[:3])}）" if rep.samples else ""
            parts.append(f"⚠ {rep.failed:,} 个值无法转换将置 NULL{sample_txt}")
        if rep.leading_zero:
            warn = True
            parts.append(f"⚠ {rep.leading_zero:,} 个值带前导 0（如 '{rep.leading_zero_sample}'）将丢失")
        for note in rep.notes:
            warn = True
            parts.append(f"⚠ {note}")
        self._set_preview(row, "；".join(parts), warn=warn)

    # ---------------------------------------------------------------- apply
    def _on_accept(self) -> None:
        pending = self._selected_rows()
        if not pending:
            QMessageBox.information(self, "未选择字段", "请先在「目标类型」列为要修改的字段选择目标类型。")
            return

        warnings: list[str] = []
        for _r, cname, kind in pending:
            try:
                rep = self.engine.analyze_column_type(self.table, cname, kind)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, "无法转换", f"字段「{cname}」：{exc}")
                return
            if coltypes.same_type(rep.old_type, rep.new_type):
                continue
            if rep.failed or rep.leading_zero or rep.notes:
                warnings.append(format_type_report(rep))
        if warnings:
            ans = QMessageBox.question(
                self,
                "确认更改字段类型",
                "以下字段在转换时存在需要注意的情况：\n\n"
                + "\n\n".join(warnings)
                + "\n\n确定继续应用吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return

        errors: list[str] = []
        view_warns: list[str] = []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for _r, cname, kind in pending:
                try:
                    rep = self.engine.change_column_type(self.table, cname, kind)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{cname}: {exc}")
                    continue
                view_warns.extend(self.engine.last_view_sync_warnings)
                if not coltypes.same_type(rep.old_type, rep.new_type):
                    self.reports.append(rep)
        finally:
            QApplication.restoreOverrideCursor()
        # Accumulate warnings from every column so an earlier column breaking a view is
        # not overwritten by a later column's empty warning list.
        self.engine.last_view_sync_warnings = list(dict.fromkeys(view_warns))
        if errors:
            QMessageBox.critical(self, "部分字段更改失败", "\n".join(errors))
        self.accept()
