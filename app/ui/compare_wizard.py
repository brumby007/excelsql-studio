"""Visual Data Comparison Wizard supporting table-to-table and SQL-to-table/SQL comparisons."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.compare import CompareResult, CompareSpec, run_compare, source_sql
from ..core.engine import Engine, EngineError
from .progress_dialog import run_task
from .theme import code_font


class _SideSourceSelector(QGroupBox):
    """Picker for one side of the comparison: either a loaded table or custom Oracle SQL."""

    def __init__(self, title: str, tables: list[str], default_idx: int, parent: QWidget | None = None) -> None:
        super().__init__(title, parent)
        lay = QVBoxLayout(self)
        lay.setSpacing(6)

        mode_row = QHBoxLayout()
        self.rb_table = QRadioButton("直接选表 / 视图")
        self.rb_sql = QRadioButton("自定义 Oracle SQL（支持 GROUP BY / 多表相加）")
        self.rb_table.setChecked(True)
        mode_row.addWidget(self.rb_table)
        mode_row.addWidget(self.rb_sql)
        mode_row.addStretch(1)
        lay.addLayout(mode_row)

        self.combo_table = QComboBox()
        self.combo_table.addItems(tables)
        if 0 <= default_idx < len(tables):
            self.combo_table.setCurrentIndex(default_idx)
        lay.addWidget(self.combo_table)

        self.sql_box = QWidget()
        sl = QVBoxLayout(self.sql_box)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(4)
        helper_row = QHBoxLayout()
        btn_grp = QPushButton("填入 GROUP BY 汇总模板")
        btn_grp.clicked.connect(self._fill_group_by_template)
        btn_abc = QPushButton("填入多表同列相加模板 (A+B+C)")
        btn_abc.clicked.connect(self._fill_multi_sum_template)
        helper_row.addWidget(btn_grp)
        helper_row.addWidget(btn_abc)
        helper_row.addStretch(1)
        sl.addLayout(helper_row)

        self.sql_edit = QPlainTextEdit()
        self.sql_edit.setFont(code_font(10))
        self.sql_edit.setFixedHeight(95)
        self.sql_edit.setPlaceholderText("例如：SELECT 客户号, SUM(金额) AS 金额 FROM A GROUP BY 客户号")
        sl.addWidget(self.sql_edit)
        self.sql_box.hide()
        lay.addWidget(self.sql_box)

        self.rb_table.toggled.connect(self._on_mode_changed)

    def _on_mode_changed(self, is_table: bool) -> None:
        self.combo_table.setVisible(is_table)
        self.sql_box.setVisible(not is_table)

    def _fill_group_by_template(self) -> None:
        t = self.combo_table.currentText() or "A"
        self.sql_edit.setPlainText(f"SELECT 关联列, SUM(数值列) AS 数值列\nFROM {t}\nGROUP BY 关联列")

    def _fill_multi_sum_template(self) -> None:
        self.sql_edit.setPlainText(
            "SELECT 关联列, SUM(数值列) AS 数值列\n"
            "FROM (\n"
            "    SELECT 关联列, 数值列 FROM A\n"
            "    UNION ALL\n"
            "    SELECT 关联列, 数值列 FROM B\n"
            "    UNION ALL\n"
            "    SELECT 关联列, 数值列 FROM C\n"
            ")\n"
            "GROUP BY 关联列"
        )

    def is_sql(self) -> bool:
        return self.rb_sql.isChecked()

    def source_text(self) -> str:
        return self.sql_edit.toPlainText().strip() if self.is_sql() else self.combo_table.currentText().strip()

    def set_from_spec(self, text: str, is_sql: bool) -> None:
        if is_sql:
            self.rb_sql.setChecked(True)
            self.sql_edit.setPlainText(text)
        else:
            self.rb_table.setChecked(True)
            idx = self.combo_table.findText(text)
            if idx >= 0:
                self.combo_table.setCurrentIndex(idx)


class CompareWizardDialog(QDialog):
    """Visual wizard that configures a `CompareSpec` and runs `run_compare`."""

    def __init__(
        self,
        engine: Engine,
        preset: CompareSpec | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.engine = engine
        self.result_data: CompareResult | None = None
        self.generated_sql_only: str | None = None
        self._left_cols: list[str] = []
        self._right_cols: list[str] = []

        self.setWindowTitle("⚡ 数据比对向导（支持多表汇总后比对、差异自动标红）")
        self.resize(940, 660)

        tables = self.engine.table_names() + [v for v, _ in self.engine.user_views()]
        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Step 1: Left & Right datasets
        src_row = QHBoxLayout()
        self.left_sel = _SideSourceSelector("① 左侧数据（基准 / 明细汇总）", tables, 0, self)
        self.right_sel = _SideSourceSelector("② 右侧数据（对照目标表）", tables, 1 if len(tables) > 1 else 0, self)
        src_row.addWidget(self.left_sel, 1)
        src_row.addWidget(self.right_sel, 1)
        root.addLayout(src_row)

        # Parse & auto-match button
        match_bar = QHBoxLayout()
        btn_auto = QPushButton("🔄 读取两侧字段并自动匹配同名列")
        btn_auto.setStyleSheet("font-weight: bold;")
        btn_auto.clicked.connect(self.load_columns_and_auto_match)
        match_bar.addWidget(btn_auto)
        self.col_status = QLabel("提示：修改上方表或 SQL 后，点击左侧按钮刷新可选字段")
        self.col_status.setObjectName("hint")
        match_bar.addWidget(self.col_status, 1)
        root.addLayout(match_bar)

        # Step 2: Keys & Value pairs side by side
        pair_row = QHBoxLayout()

        key_box = QGroupBox("③ 关联键（按哪些列对齐左右两边，如：客户号、单号）", self)
        kl = QVBoxLayout(key_box)
        self.key_table = self._create_pair_table()
        kl.addWidget(self.key_table, 1)
        kb = QHBoxLayout()
        btn_add_k = QPushButton("＋ 添加关联列")
        btn_add_k.clicked.connect(lambda: self._add_pair_row(self.key_table))
        btn_del_k = QPushButton("－ 删除选中")
        btn_del_k.clicked.connect(lambda: self._remove_selected_row(self.key_table))
        kb.addWidget(btn_add_k)
        kb.addWidget(btn_del_k)
        kb.addStretch(1)
        kl.addLayout(kb)
        pair_row.addWidget(key_box, 1)

        val_box = QGroupBox("④ 比对列（需要核对差异的列，如：金额、数量、状态）", self)
        vl = QVBoxLayout(val_box)
        self.val_table = self._create_pair_table()
        vl.addWidget(self.val_table, 1)
        vb = QHBoxLayout()
        btn_add_v = QPushButton("＋ 添加比对列")
        btn_add_v.clicked.connect(lambda: self._add_pair_row(self.val_table))
        btn_del_v = QPushButton("－ 删除选中")
        btn_del_v.clicked.connect(lambda: self._remove_selected_row(self.val_table))
        vb.addWidget(btn_add_v)
        vb.addWidget(btn_del_v)
        vb.addStretch(1)
        vl.addLayout(vb)
        pair_row.addWidget(val_box, 1)

        root.addLayout(pair_row, 1)

        # Step 3: Comparison rules
        opt_box = QGroupBox("⑤ 比对规则与容差", self)
        ol = QHBoxLayout(opt_box)
        ol.addWidget(QLabel("报告标题："))
        self.title_edit = QLineEdit("数据比对")
        self.title_edit.setMaximumWidth(180)
        ol.addWidget(self.title_edit)

        ol.addSpacing(10)
        ol.addWidget(QLabel("数值容差（差值 ≤ 容差视为一致）："))
        self.tol_spin = QDoubleSpinBox()
        self.tol_spin.setDecimals(4)
        self.tol_spin.setRange(0.0, 1_000_000.0)
        self.tol_spin.setSingleStep(0.01)
        self.tol_spin.setValue(0.0)
        ol.addWidget(self.tol_spin)

        ol.addSpacing(10)
        self.chk_null_zero = QCheckBox("数值列空值(NULL)按 0 比对")
        self.chk_trim = QCheckBox("忽略首尾空格")
        self.chk_trim.setChecked(True)
        self.chk_case = QCheckBox("忽略英文大小写")
        ol.addWidget(self.chk_null_zero)
        ol.addWidget(self.chk_trim)
        ol.addWidget(self.chk_case)
        ol.addStretch(1)
        root.addWidget(opt_box)

        # Bottom action buttons
        btns = QHBoxLayout()
        btn_to_sql = QPushButton("生成 SQL 到编辑器（可手动二次调整）")
        btn_to_sql.clicked.connect(self._on_export_sql)
        btns.addWidget(btn_to_sql)
        btns.addStretch(1)

        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_run = QPushButton("▶ 立即执行比对")
        btn_run.setDefault(True)
        btn_run.setStyleSheet("font-weight: bold; padding: 5px 18px;")
        btn_run.clicked.connect(self._on_run_compare)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_run)
        root.addLayout(btns)

        self.left_sel.combo_table.currentIndexChanged.connect(lambda *_: self.load_columns_and_auto_match(silent=True))
        self.right_sel.combo_table.currentIndexChanged.connect(lambda *_: self.load_columns_and_auto_match(silent=True))

        if preset:
            self._apply_preset(preset)
        elif tables:
            self.load_columns_and_auto_match(silent=True)

    def _create_pair_table(self) -> QTableWidget:
        t = QTableWidget(0, 2, self)
        t.setHorizontalHeaderLabels(["左侧字段", "右侧字段"])
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        t.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        return t

    def _add_pair_row(self, table: QTableWidget, left_col: str = "", right_col: str = "") -> None:
        r = table.rowCount()
        table.insertRow(r)
        cb_l = QComboBox()
        cb_l.setEditable(True)
        cb_l.addItems(self._left_cols)
        if left_col:
            cb_l.setCurrentText(left_col)

        cb_r = QComboBox()
        cb_r.setEditable(True)
        cb_r.addItems(self._right_cols)
        if right_col:
            cb_r.setCurrentText(right_col)

        table.setCellWidget(r, 0, cb_l)
        table.setCellWidget(r, 1, cb_r)

    def _remove_selected_row(self, table: QTableWidget) -> None:
        row = table.currentRow()
        if row >= 0:
            table.removeRow(row)
        elif table.rowCount() > 0:
            table.removeRow(table.rowCount() - 1)

    def _read_pairs(self, table: QTableWidget) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for r in range(table.rowCount()):
            wl = table.cellWidget(r, 0)
            wr = table.cellWidget(r, 1)
            if isinstance(wl, QComboBox) and isinstance(wr, QComboBox):
                a, b = wl.currentText().strip(), wr.currentText().strip()
                if a and b:
                    pairs.append((a, b))
        return pairs

    def load_columns_and_auto_match(self, silent: bool = False) -> None:
        try:
            lsql = source_sql(self.engine, self.left_sel.source_text(), self.left_sel.is_sql())
            rsql = source_sql(self.engine, self.right_sel.source_text(), self.right_sel.is_sql())
            ldesc = self.engine.describe_query(lsql)
            rdesc = self.engine.describe_query(rsql)
        except Exception as exc:  # noqa: BLE001
            if not silent:
                QMessageBox.warning(self, "读取字段失败", str(exc))
            return

        self._left_cols = [n for n, _ in ldesc]
        self._right_cols = [n for n, _ in rdesc]
        rmap = {n.upper(): n for n in self._right_cols}

        self.key_table.setRowCount(0)
        self.val_table.setRowCount(0)

        common = [(ln, rmap[ln.upper()]) for ln in self._left_cols if ln.upper() in rmap]
        if common:
            # Heuristic: first ID/code/key-like column (or first common column) becomes join key; rest become value columns
            key_hints = ("ID", "NO", "CODE", "KEY", "号", "编码", "编号", "代码", "名称", "主键")
            picked_key = None
            for la, rb in common:
                if any(h in la.upper() for h in key_hints):
                    picked_key = (la, rb)
                    break
            if picked_key is None:
                picked_key = common[0]
            self._add_pair_row(self.key_table, picked_key[0], picked_key[1])
            for pair in common:
                if pair != picked_key:
                    self._add_pair_row(self.val_table, pair[0], pair[1])
        elif self._left_cols and self._right_cols:
            self._add_pair_row(self.key_table, self._left_cols[0], self._right_cols[0])
            if len(self._left_cols) > 1 and len(self._right_cols) > 1:
                self._add_pair_row(self.val_table, self._left_cols[1], self._right_cols[1])

        self.col_status.setText(
            f"已读取：左侧 {len(self._left_cols)} 列，右侧 {len(self._right_cols)} 列（自动配对 {len(common)} 组同名列，可按需增删调整）"
        )

    def build_spec(self) -> CompareSpec:
        return CompareSpec(
            left=self.left_sel.source_text(),
            right=self.right_sel.source_text(),
            left_is_sql=self.left_sel.is_sql(),
            right_is_sql=self.right_sel.is_sql(),
            keys=self._read_pairs(self.key_table),
            values=self._read_pairs(self.val_table),
            tolerance=self.tol_spin.value(),
            ignore_case=self.chk_case.isChecked(),
            trim=self.chk_trim.isChecked(),
            null_as_zero=self.chk_null_zero.isChecked(),
            title=self.title_edit.text().strip() or "数据比对",
        )

    def _apply_preset(self, spec: CompareSpec) -> None:
        self.left_sel.set_from_spec(spec.left, spec.left_is_sql)
        self.right_sel.set_from_spec(spec.right, spec.right_is_sql)
        self.load_columns_and_auto_match(silent=True)
        self.key_table.setRowCount(0)
        self.val_table.setRowCount(0)
        for a, b in spec.keys:
            self._add_pair_row(self.key_table, a, b)
        for a, b in spec.values:
            self._add_pair_row(self.val_table, a, b)
        self.tol_spin.setValue(spec.tolerance)
        self.chk_case.setChecked(spec.ignore_case)
        self.chk_trim.setChecked(spec.trim)
        self.chk_null_zero.setChecked(spec.null_as_zero)
        self.title_edit.setText(spec.title)

    def _on_run_compare(self) -> None:
        try:
            spec = self.build_spec()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "比对失败", str(exc))
            return
        res = run_task(
            self,
            f"正在执行数据比对：{spec.title}",
            lambda prog: run_compare(self.engine, spec, progress=prog),
            on_cancel=self.engine.interrupt,
        )
        if res.cancelled:
            return
        if res.error is not None:
            QMessageBox.critical(self, "比对失败", str(res.error))
            return
        self.result_data = res.value
        self.accept()

    def _on_export_sql(self) -> None:
        try:
            spec = self.build_spec()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "生成 SQL 失败", str(exc))
            return
        res = run_task(
            self,
            f"正在生成比对 SQL：{spec.title}",
            lambda prog: run_compare(self.engine, spec, progress=prog),
            on_cancel=self.engine.interrupt,
        )
        if res.cancelled:
            return
        if res.error is not None:
            QMessageBox.critical(self, "生成 SQL 失败", str(res.error))
            return
        # Strip internal __diff_N flag columns for user-facing SQL readability
        self.generated_sql_only = res.value.sql
        self.accept()
