"""Excel / CSV import options and multi-sheet selection dialog with live preview."""
from __future__ import annotations

import os
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.loader import LoadError, LoadOptions, list_sheets, load_sheet, table_name_for
from .progress_dialog import run_task
from .result_view import ArrowTableModel


@dataclass
class ImportItem:
    path: str
    sheet: str
    table_name: str
    options: LoadOptions


class ImportDialog(QDialog):
    """Let user pick sheets, customize table names, choose type mode & preview data."""

    def __init__(
        self,
        paths: list[str],
        preset_options: LoadOptions | None = None,
        preset_sheet: str | None = None,
        preset_table_name: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("导入 Excel / CSV 数据源")
        self.resize(860, 560)
        self._entries: list[tuple[str, str]] = []  # (path, sheet)

        opts = preset_options or LoadOptions()

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Top options box
        opt_box = QGroupBox("读取选项（比对工号/身份证/长编码建议选“全部按文本读取”，防止丢失前导 0）", self)
        form = QFormLayout(opt_box)
        row1 = QHBoxLayout()

        self.spin_header = QSpinBox()
        self.spin_header.setRange(1, 100)
        self.spin_header.setValue(opts.header_row)
        self.spin_header.valueChanged.connect(self._refresh_preview)
        row1.addWidget(QLabel("表头所在行："))
        row1.addWidget(self.spin_header)
        row1.addSpacing(16)

        self.combo_type = QComboBox()
        self.combo_type.addItem("自动识别数值与日期（推荐汇总计算）", "auto")
        self.combo_type.addItem("全部按文本读取（保留前导 0 / 长数字编码）", "text")
        self.combo_type.setCurrentIndex(1 if opts.type_mode == "text" else 0)
        self.combo_type.currentIndexChanged.connect(self._refresh_preview)
        row1.addWidget(QLabel("列类型策略："))
        row1.addWidget(self.combo_type, 1)
        form.addRow(row1)

        row2 = QHBoxLayout()
        self.chk_trim = QCheckBox("自动去除文本首尾空格")
        self.chk_trim.setChecked(opts.trim)
        self.chk_trim.toggled.connect(self._refresh_preview)
        row2.addWidget(self.chk_trim)

        self.chk_empty_null = QCheckBox("空字符串视同 NULL（与 Oracle 一致）")
        self.chk_empty_null.setChecked(opts.empty_as_null)
        self.chk_empty_null.toggled.connect(self._refresh_preview)
        row2.addWidget(self.chk_empty_null)

        self.chk_norm = QCheckBox("规范化特殊列名（把空格/括号转为下划线）")
        self.chk_norm.setChecked(opts.normalize_names)
        self.chk_norm.toggled.connect(self._refresh_preview)
        row2.addWidget(self.chk_norm)

        self.chk_skip_empty = QCheckBox("跳过数据区全空行")
        self.chk_skip_empty.setChecked(opts.skip_empty_rows)
        self.chk_skip_empty.toggled.connect(self._refresh_preview)
        row2.addWidget(self.chk_skip_empty)

        self.chk_ignore_trailing = QCheckBox("忽略表头右侧无名残留列")
        self.chk_ignore_trailing.setChecked(opts.ignore_nameless_trailing_cols)
        self.chk_ignore_trailing.setToolTip(
            "自动忽略表头右侧无表头文字的零星残留格，以及表下方隔着空行的孤立单格备注"
        )
        self.chk_ignore_trailing.toggled.connect(self._on_ignore_trailing_toggled)
        row2.addWidget(self.chk_ignore_trailing)

        self.chk_keep_named_empty = QCheckBox("保留隔空列的命名空列")
        self.chk_keep_named_empty.setChecked(opts.preserve_named_empty_cols)
        self.chk_keep_named_empty.setEnabled(opts.ignore_nameless_trailing_cols)
        self.chk_keep_named_empty.setToolTip(
            "默认开启：带表头文字的列一律保留（如模板预留但尚未填数据的‘备注’列，绝不删表头）；\n"
            "若老台账在表头行右侧隔着空列写有游离说明文字且整列无数据，取消勾选即可自动忽略"
        )
        self.chk_keep_named_empty.toggled.connect(self._refresh_preview)
        row2.addWidget(self.chk_keep_named_empty)
        row2.addStretch(1)
        form.addRow(row2)
        root.addWidget(opt_box)

        # Middle splitter: sheet list + 30-row preview
        splitter = QSplitter(Qt.Vertical, self)

        top_w = QWidget()
        tl = QVBoxLayout(top_w)
        tl.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("勾选要导入的工作表（双击“目标表名”可改名，例如改成 A、B、C、D）："))
        bar.addStretch(1)
        btn_all = QPushButton("全选")
        btn_all.clicked.connect(lambda: self._set_all_checked(True))
        btn_none = QPushButton("全不选")
        btn_none.clicked.connect(lambda: self._set_all_checked(False))
        bar.addWidget(btn_all)
        bar.addWidget(btn_none)
        tl.addLayout(bar)

        self.sheet_table = QTableWidget(0, 3, top_w)
        self.sheet_table.setHorizontalHeaderLabels(["导入 / 文件名", "工作表 (Sheet)", "SQL 中的目标表名（可编辑）"])
        self.sheet_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sheet_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.sheet_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.sheet_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.sheet_table.currentCellChanged.connect(lambda *_: self._refresh_preview())
        tl.addWidget(self.sheet_table, 1)
        splitter.addWidget(top_w)

        bot_w = QWidget()
        bl = QVBoxLayout(bot_w)
        bl.setContentsMargins(0, 4, 0, 0)
        self.preview_label = QLabel("数据预览（前 30 行）：")
        bl.addWidget(self.preview_label)
        self.preview_view = QTableView(bot_w)
        self.preview_view.setAlternatingRowColors(True)
        self.preview_view.verticalHeader().setDefaultSectionSize(24)
        bl.addWidget(self.preview_view, 1)
        splitter.addWidget(bot_w)
        splitter.setSizes([240, 220])
        root.addWidget(splitter, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.button(QDialogButtonBox.Ok).setText("确定导入")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._populate(paths, preset_sheet, preset_table_name)
        if self.sheet_table.rowCount() > 0:
            self.sheet_table.selectRow(0)
            self._refresh_preview()

    def _on_ignore_trailing_toggled(self, checked: bool) -> None:
        self.chk_keep_named_empty.setEnabled(checked)
        self._refresh_preview()

    def _populate(self, paths: list[str], preset_sheet: str | None, preset_table_name: str | None) -> None:
        entries: list[tuple[str, list[str]]] = []
        errors: list[str] = []
        n = len(paths)

        def work(prog) -> None:
            for i, p in enumerate(paths):
                prog.report(
                    0.02 + 0.96 * i / max(1, n),
                    f"正在读取工作簿信息（{i + 1}/{n}）：{os.path.basename(p)}",
                )
                prog.check()
                try:
                    entries.append((p, list_sheets(p)))
                except LoadError as exc:
                    errors.append(str(exc))
            prog.report(1.0, "工作簿信息读取完成")

        res = run_task(self, "正在读取 Excel 工作簿信息", work, grace_ms=200)
        if res.cancelled:
            # Do not populate a half-read sheet list that the user could mistake for complete.
            self.preview_label.setText("已取消读取工作簿信息，未列出任何工作表；请重新打开导入对话框。")
            return
        if res.error is not None:
            QMessageBox.warning(self, "读取文件失败", str(res.error))
            return
        for msg in errors:
            QMessageBox.warning(self, "读取文件失败", msg)
        for p, sheets in entries:
            multi = len(sheets) > 1
            for s in sheets:
                if preset_sheet is not None and s != preset_sheet:
                    continue
                r = self.sheet_table.rowCount()
                self.sheet_table.insertRow(r)
                self._entries.append((p, s))

                it_file = QTableWidgetItem(os.path.basename(p))
                it_file.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                it_file.setCheckState(Qt.Checked)
                it_file.setToolTip(p)

                it_sheet = QTableWidgetItem(s or "(CSV)")
                it_sheet.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)

                tname = preset_table_name or table_name_for(p, s, multi)
                it_name = QTableWidgetItem(tname)
                it_name.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)

                self.sheet_table.setItem(r, 0, it_file)
                self.sheet_table.setItem(r, 1, it_sheet)
                self.sheet_table.setItem(r, 2, it_name)

    def _set_all_checked(self, checked: bool) -> None:
        state = Qt.Checked if checked else Qt.Unchecked
        for r in range(self.sheet_table.rowCount()):
            it = self.sheet_table.item(r, 0)
            if it:
                it.setCheckState(state)

    def current_options(self) -> LoadOptions:
        return LoadOptions(
            header_row=self.spin_header.value(),
            type_mode=self.combo_type.currentData(),
            normalize_names=self.chk_norm.isChecked(),
            empty_as_null=self.chk_empty_null.isChecked(),
            trim=self.chk_trim.isChecked(),
            skip_empty_rows=self.chk_skip_empty.isChecked(),
            ignore_nameless_trailing_cols=self.chk_ignore_trailing.isChecked(),
            preserve_named_empty_cols=self.chk_keep_named_empty.isChecked(),
        )

    def _refresh_preview(self) -> None:
        row = self.sheet_table.currentRow()
        if row < 0 or row >= len(self._entries):
            return
        path, sheet = self._entries[row]
        opts = self.current_options()
        res = run_task(
            self,
            f"正在读取工作表预览：{os.path.basename(path)} {sheet}",
            lambda prog: load_sheet(path, sheet, opts, use_cache=False, progress=prog),
            grace_ms=150,
        )
        if res.cancelled:
            self.preview_label.setText("已取消预览（可重新选择工作表或调整选项刷新）")
            return
        if res.error is not None:
            self.preview_label.setText(f"预览失败：{res.error}")
            return
        ls = res.value
        sub = ls.table.slice(0, 30)
        model = ArrowTableModel(sub, parent=self.preview_view)
        self.preview_view.setModel(model)
        types_str = "，".join(f"{f.name}:{f.type}" for f in list(ls.table.schema)[:6])
        if ls.table.num_columns > 6:
            types_str += " …"
        notes: list[str] = []
        if ls.ignored_trailing_cols:
            notes.append(f"已自动忽略 {ls.ignored_trailing_cols} 列表外残留")
        if ls.ignored_stray_rows:
            notes.append(f"已忽略 {ls.ignored_stray_rows} 行尾部孤立残留")
        if ls.skipped_empty_rows:
            notes.append(f"已跳过 {ls.skipped_empty_rows} 行内部空行")
        ignored_note = (" · " + "，".join(notes)) if notes else ""
        self.preview_label.setText(
            f"数据预览（{os.path.basename(path)} {sheet} — 共 {ls.table.num_rows:,} 行，{ls.table.num_columns} 列{ignored_note} | {types_str}）："
        )

    def selected_items(self) -> list[ImportItem]:
        opts = self.current_options()
        items: list[ImportItem] = []
        for r, (path, sheet) in enumerate(self._entries):
            it_chk = self.sheet_table.item(r, 0)
            it_name = self.sheet_table.item(r, 2)
            if it_chk and it_chk.checkState() == Qt.Checked:
                tname = (it_name.text().strip() if it_name else "") or table_name_for(path, sheet, False)
                items.append(ImportItem(path=path, sheet=sheet, table_name=tname, options=opts))
        return items

    def _on_accept(self) -> None:
        if not self.selected_items():
            QMessageBox.information(self, "未选择工作表", "请至少勾选一个要导入的工作表。")
            return
        self.accept()
