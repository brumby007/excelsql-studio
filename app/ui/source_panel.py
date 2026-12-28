"""Left-hand Data Sources panel: drag-and-drop Excel/CSV tree, write-back & save-as actions."""
from __future__ import annotations

import os

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core import coltypes
from ..core.engine import Engine, EngineError, TableInfo, qi, sql_ident
from ..core.exporter import FAST_WRITEBACK_THRESHOLD, save_table
from ..core.loader import SUPPORTED_EXT, list_sheets
from .column_type_dialog import ColumnTypeDialog, format_type_report
from .import_dialog import ImportDialog
from .progress_dialog import run_task


def _short_type(duck_type: str) -> str:
    u = duck_type.upper()
    if u.startswith("VARCHAR") or u == "TEXT":
        return "文本"
    if u.startswith(("BIGINT", "INTEGER", "SMALLINT", "TINYINT", "HUGEINT")):
        return "整数"
    if u.startswith(("DECIMAL", "DOUBLE", "FLOAT", "NUMERIC", "REAL")):
        return "数值"
    if u.startswith("DATE"):
        return "日期"
    if u.startswith("TIMESTAMP"):
        return "时间"
    if u.startswith("BOOL"):
        return "布尔"
    return duck_type


class DropTreeWidget(QTreeWidget):
    filesDropped = Signal(list)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        paths: list[str] = []
        for url in event.mimeData().urls():
            local = url.toLocalFile()
            if not local:
                continue
            if os.path.isdir(local):
                for fn in sorted(os.listdir(local)):
                    full = os.path.join(local, fn)
                    if os.path.isfile(full) and os.path.splitext(fn)[1].lower() in SUPPORTED_EXT and not fn.startswith("~$"):
                        paths.append(full)
            elif os.path.splitext(local)[1].lower() in SUPPORTED_EXT:
                paths.append(local)
        if paths:
            self.filesDropped.emit(paths)
            event.acceptProposedAction()


class SourcePanel(QWidget):
    """Data source browser showing loaded Excel sheets, derived SQL tables, and SQL views."""

    addFilesRequested = Signal()
    filesDropped = Signal(list)
    previewTableRequested = Signal(str)
    insertSqlRequested = Signal(str)
    runSqlTemplateRequested = Signal(str)
    catalogChanged = Signal()
    statusMessage = Signal(str)

    def __init__(self, engine: Engine, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.engine = engine
        self.escape_csv_formulas: bool = True
        self.escape_csv_on_write_back: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 4, 6)
        layout.setSpacing(6)

        # Header buttons
        top = QHBoxLayout()
        top.setSpacing(4)
        btn_add = QPushButton("＋ 添加 Excel / CSV")
        btn_add.setStyleSheet("font-weight: bold;")
        btn_add.clicked.connect(self.addFilesRequested.emit)
        top.addWidget(btn_add, 1)

        btn_refresh = QPushButton("刷新")
        btn_refresh.setToolTip("重新检查数据源文件状态并刷新列表")
        btn_refresh.clicked.connect(self.refresh)
        top.addWidget(btn_refresh)
        layout.addLayout(top)

        # Search input
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("🔍 搜索表名或列名…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._apply_search)
        layout.addWidget(self.search_edit)

        # Tree
        self.tree = DropTreeWidget(self)
        self.tree.setObjectName("sourceTree")
        self.tree.setHeaderLabels(["数据源 / 字段", "类型 / 来源"])
        self.tree.setColumnWidth(0, 185)
        self.tree.filesDropped.connect(self.filesDropped.emit)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._on_context_menu)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        layout.addWidget(self.tree, 1)

        self.hint_label = QLabel("提示：可直接拖入 Excel 文件；右键表可写回原文件或另存为新文件")
        self.hint_label.setObjectName("hint")
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)

    def refresh(self) -> None:
        expanded: set[str] = set()
        for i in range(self.tree.topLevelItemCount()):
            grp = self.tree.topLevelItem(i)
            for j in range(grp.childCount()):
                ch = grp.child(j)
                if ch.isExpanded():
                    expanded.add(ch.data(0, Qt.UserRole + 1) or "")

        self.tree.clear()
        tables = self.engine.tables()
        views = self.engine.views()
        src_tables = [t for t in tables if t.kind == "source"]
        der_tables = [t for t in tables if t.kind != "source"]

        bold = QFont()
        bold.setBold(True)

        if src_tables:
            grp_src = QTreeWidgetItem(self.tree, [f"Excel 数据源 ({len(src_tables)})", ""])
            grp_src.setFont(0, bold)
            grp_src.setExpanded(True)
            for ti in src_tables:
                self._add_table_node(grp_src, ti, ti.name in expanded or len(tables) <= 4)

        if der_tables:
            grp_der = QTreeWidgetItem(self.tree, [f"中间表 ({len(der_tables)})", ""])
            grp_der.setFont(0, bold)
            grp_der.setExpanded(True)
            for ti in der_tables:
                self._add_table_node(grp_der, ti, ti.name in expanded)

        if views:
            grp_view = QTreeWidgetItem(self.tree, [f"视图 ({len(views)})", ""])
            grp_view.setFont(0, bold)
            grp_view.setExpanded(True)
            for vi in views:
                self._add_table_node(grp_view, vi, vi.name in expanded)

        if not tables and not views:
            empty = QTreeWidgetItem(self.tree, ["尚未添加 Excel 文件", "点击上方按钮或拖入文件"])
            empty.setDisabled(True)

        self._apply_search(self.search_edit.text())

    def _add_table_node(self, parent_item: QTreeWidgetItem, ti: TableInfo, expand: bool) -> None:
        if ti.kind == "view":
            nrows = 0
            sub_info = "SQL 视图"
        else:
            try:
                nrows = self.engine.row_count(ti.name)
            except Exception:  # noqa: BLE001
                nrows = ti.rows
            sub_info = f"{nrows:,} 行"
        mark = ""
        if ti.source:
            if ti.source.dirty:
                mark += " *"
            if ti.source.file_changed():
                mark += " ⟳"
            sub_info = f"{nrows:,} 行 · {ti.source.display_file}"

        icon = "📄 " if ti.source else ("👁 " if ti.kind == "view" else "🗂 ")
        node = QTreeWidgetItem(parent_item, [f"{icon}{ti.name}{mark}", sub_info])
        node.setData(0, Qt.UserRole, "table")
        node.setData(0, Qt.UserRole + 1, ti.name)
        if ti.source:
            tip = f"表名：{ti.name}\n行数：{nrows:,}\n文件：{ti.source.path}"
            if ti.source.sheet:
                tip += f"\n工作表：{ti.source.sheet}"
            if ti.source.dirty:
                tip += "\n状态：已在内存中修改（原文件未改动，可右键写回或另存为）"
            if ti.source.file_changed():
                tip += "\n提示：磁盘上的原文件已发生变动，可右键重新加载"
            node.setToolTip(0, tip)
            node.setToolTip(1, tip)
            if ti.source.dirty:
                node.setForeground(0, QColor("#D83B01"))

        for idx, (col_name, col_type) in enumerate(ti.columns):
            orig = ""
            if ti.source and idx < len(ti.source.original_names):
                raw = ti.source.original_names[idx]
                if raw and raw != col_name:
                    orig = f" (原: {raw})"
            c_item = QTreeWidgetItem(node, [f"  · {col_name}", f"{_short_type(col_type)}{orig}"])
            c_item.setData(0, Qt.UserRole, "column")
            c_item.setData(0, Qt.UserRole + 1, col_name)
            c_item.setData(0, Qt.UserRole + 2, ti.name)
            c_item.setToolTip(0, f"{ti.name}.{col_name}  [{col_type}]{orig}\n双击插入列名到 SQL 编辑器")
        node.setExpanded(expand)

    def _apply_search(self, text: str) -> None:
        kw = text.strip().lower()
        for i in range(self.tree.topLevelItemCount()):
            grp = self.tree.topLevelItem(i)
            if grp.childCount() == 0:
                continue
            any_grp_vis = False
            for j in range(grp.childCount()):
                tbl = grp.child(j)
                tname = (tbl.data(0, Qt.UserRole + 1) or "").lower()
                t_match = (not kw) or (kw in tname)
                any_col_match = False
                for k in range(tbl.childCount()):
                    col = tbl.child(k)
                    cname = (col.data(0, Qt.UserRole + 1) or "").lower()
                    c_vis = t_match or (kw in cname)
                    col.setHidden(not c_vis)
                    if kw and kw in cname:
                        any_col_match = True
                vis = t_match or any_col_match
                tbl.setHidden(not vis)
                if kw and any_col_match:
                    tbl.setExpanded(True)
                if vis:
                    any_grp_vis = True
            grp.setHidden(not any_grp_vis)

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        kind = item.data(0, Qt.UserRole)
        if kind == "table":
            self.previewTableRequested.emit(item.data(0, Qt.UserRole + 1))
        elif kind == "column":
            cname = item.data(0, Qt.UserRole + 1)
            self.insertSqlRequested.emit(sql_ident(cname))

    def _find_table_info(self, tname: str) -> TableInfo | None:
        for ti in self.engine.tables() + self.engine.views():
            if ti.name.upper() == tname.upper():
                return ti
        return None

    def _on_context_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if not item:
            return
        kind = item.data(0, Qt.UserRole)
        if kind == "column":
            cname = item.data(0, Qt.UserRole + 1)
            tname = item.data(0, Qt.UserRole + 2)
            qc = sql_ident(cname)
            qt = sql_ident(tname)
            menu = QMenu(self)
            menu.addAction(f"插入列名 {cname}", lambda: self.insertSqlRequested.emit(qc))
            menu.addAction(
                f"按「{cname}」分组统计行数",
                lambda: self.runSqlTemplateRequested.emit(
                    f"SELECT {qc}, COUNT(*) AS 记录数\nFROM {qt}\nGROUP BY {qc}\nORDER BY 记录数 DESC;"
                ),
            )
            menu.addAction(
                f"查看「{cname}」去重值 (DISTINCT)",
                lambda: self.runSqlTemplateRequested.emit(f"SELECT DISTINCT {qc} FROM {qt} ORDER BY 1;"),
            )
            ti_col = self._find_table_info(tname)
            if ti_col and ti_col.kind != "view":
                menu.addSeparator()
                cur_kind = ""
                for cn, ct in ti_col.columns:
                    if cn.upper() == cname.upper():
                        cur_kind = coltypes.kind_of_duck_type(ct)
                        break
                type_menu = menu.addMenu("🔢 更改字段类型")
                for kind in coltypes.TARGET_ORDER:
                    label = coltypes.TARGETS[kind]
                    if kind == cur_kind:
                        act_cur = type_menu.addAction(f"{label}（当前类型）")
                        act_cur.setEnabled(False)
                    else:
                        type_menu.addAction(label, lambda k=kind: self.apply_column_type(tname, cname, k))
                type_menu.addSeparator()
                type_menu.addAction("字段类型管理（一次改多列）…", lambda: self.manage_column_types(tname))
            menu.exec(self.tree.viewport().mapToGlobal(pos))
            return

        if kind != "table":
            return

        tname = item.data(0, Qt.UserRole + 1)
        ti = self._find_table_info(tname)
        if not ti:
            return

        qt = sql_ident(tname)
        menu = QMenu(self)
        menu.addAction("预览前 200 行（双击名称）", lambda: self.previewTableRequested.emit(tname))
        cols_str = ", ".join(sql_ident(c) for c, _ in ti.columns) or "*"
        menu.addAction(
            "生成 SELECT 查询语句",
            lambda: self.runSqlTemplateRequested.emit(f"SELECT {cols_str}\nFROM {qt}\nWHERE ROWNUM <= 100;"),
        )
        if ti.columns:
            c0 = sql_ident(ti.columns[0][0])
            menu.addAction(
                "生成 GROUP BY 分组汇总模板",
                lambda: self.runSqlTemplateRequested.emit(
                    f"SELECT {c0}, COUNT(*) AS 笔数\nFROM {qt}\nGROUP BY {c0}\nORDER BY 笔数 DESC;"
                ),
            )
        if ti.kind != "view" and ti.columns:
            menu.addAction("🧩 字段类型管理（文本转数值/日期等）…", lambda: self.manage_column_types(tname))
        menu.addSeparator()

        # Save-as & Write-back (explicit requirement #3: both write-back and save-as new file!)
        menu.addAction("💾 另存为新 Excel / CSV 文件…", lambda: self.save_table_as_new_file(tname))
        if ti.source:
            dirty_hint = "（有未保存修改 *）" if ti.source.dirty else ""
            menu.addAction(
                f"📝 写回原文件{dirty_hint}（自动备份原文件）",
                lambda: self.write_back_to_source(tname),
            )
            menu.addSeparator()
            menu.addAction("🔄 从原文件重新加载（放弃内存修改）", lambda: self.reload_source_table(tname))
            menu.addAction("⚙️ 修改读取选项（如切换为纯文本模式）…", lambda: self.reconfigure_source(tname))

        menu.addSeparator()
        if ti.kind == "view":
            menu.addAction("🗑 删除该视图", lambda: self.remove_view_dialog(tname))
        else:
            menu.addAction("✏️ 重命名表（如改为 A、B）…", lambda: self.rename_table_dialog(tname))
            menu.addAction("🗑 移除该表", lambda: self.remove_table_dialog(tname))
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    # ---------------------------------------------------------------- column types
    def _warn_broken_views(self, action_text: str) -> None:
        warn_names = self.engine.last_view_sync_warnings
        if warn_names:
            QMessageBox.warning(
                self,
                "依赖视图失效提示",
                f"{action_text}，以下 {len(warn_names)} 个依赖它的视图因列结构变化当前已失效：\n"
                + "、".join(warn_names),
            )

    def apply_column_type(self, tname: str, cname: str, kind: str) -> bool:
        """Quick action from the column context menu: change one column's type."""
        target_label = coltypes.TARGETS.get(kind, kind)
        res = run_task(
            self,
            f"正在分析字段「{cname}」转换为 {target_label} …",
            lambda prog: self.engine.analyze_column_type(tname, cname, kind, progress=prog),
            on_cancel=self.engine.interrupt,
        )
        if res.cancelled:
            self.statusMessage.emit(f"已取消更改字段类型：{cname}")
            return False
        if res.error is not None:
            QMessageBox.critical(self, "更改字段类型失败", str(res.error))
            return False
        report = res.value
        if coltypes.same_type(report.old_type, report.new_type):
            self.statusMessage.emit(
                f"字段「{report.table}.{report.column}」已是 {coltypes.friendly_type(report.new_type)}，无需更改"
            )
            return False
        if report.failed or report.leading_zero or report.notes:
            ans = QMessageBox.question(
                self,
                "确认更改字段类型",
                format_type_report(report) + "\n\n确定继续吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return False
        res2 = run_task(
            self,
            f"正在转换字段「{cname}」：{coltypes.friendly_type(report.old_type)} → {coltypes.friendly_type(report.new_type)}",
            lambda prog: self.engine.change_column_type(tname, cname, kind, progress=prog),
            on_cancel=self.engine.interrupt,
        )
        if res2.cancelled:
            self.statusMessage.emit(f"已取消更改字段类型：{cname}（数据未改动）")
            return False
        if res2.error is not None:
            QMessageBox.critical(self, "更改字段类型失败", str(res2.error))
            return False
        report = res2.value
        self.refresh()
        self.catalogChanged.emit()
        self.statusMessage.emit(
            f"✔ 字段「{report.table}.{report.column}」类型已改为 {coltypes.friendly_type(report.new_type)}"
            + (f"（{report.failed:,} 个值无法转换已置 NULL）" if report.failed else "")
        )
        self._warn_broken_views(f"字段「{report.table}.{report.column}」类型已更改")
        return True

    def manage_column_types(self, tname: str) -> None:
        """Open the batch field-type dialog for a table."""
        dlg = ColumnTypeDialog(self.engine, tname, self)
        if dlg.exec() != ColumnTypeDialog.Accepted:
            return
        self.refresh()
        self.catalogChanged.emit()
        if dlg.reports:
            summary = "；".join(
                f"{r.column}: {r.old_type} → {r.new_type}" + (f"（{r.failed:,} 个值置 NULL）" if r.failed else "")
                for r in dlg.reports
            )
            if dlg.accepted_with_cancel:
                self.statusMessage.emit(
                    f"⚠ 已部分更改 {len(dlg.reports)} 个字段类型（其余字段因取消未处理）：{summary}"
                )
            else:
                self.statusMessage.emit(f"✔ 已更改 {len(dlg.reports)} 个字段类型：{summary}")
            self._warn_broken_views(f"表「{tname}」的字段类型已更改")
        elif dlg.accepted_with_cancel:
            self.statusMessage.emit(f"已取消更改字段类型：表「{tname}」未改动")

    # ---------------------------------------------------------------- table operations
    def save_table_as_new_file(self, tname: str) -> None:
        path, filt = QFileDialog.getSaveFileName(
            self,
            f"将「{tname}」另存为新文件",
            f"{tname}.xlsx",
            "Excel 工作簿 (*.xlsx);;CSV 逗号分隔文件 (*.csv)",
        )
        if not path:
            return
        if not path.lower().endswith((".xlsx", ".csv")):
            path += ".csv" if "csv" in filt.lower() else ".xlsx"
        base = os.path.basename(path)

        def work(prog) -> int:
            prog.report(0.02, f"正在从 DuckDB 读取表「{tname}」…")
            prog.check()
            tbl = self.engine.query_arrow(f"SELECT * FROM {qi(tname)}")
            total = max(1, tbl.num_rows)
            prog.report(0.10, f"正在写入 {base}（{tbl.num_rows:,} 行 × {tbl.num_columns} 列）…")

            def cb(done: int, tot: int) -> None:
                prog.report(
                    0.10 + 0.88 * min(1.0, done / max(1, tot)),
                    f"正在写入 {base}：{done:,}/{total:,} 行…",
                )
                prog.check()

            save_table(
                tbl,
                path,
                sheet_name=tname[:31],
                escape_csv_formulas=self.escape_csv_formulas,
                progress=cb,
            )
            return tbl.num_rows

        res = run_task(self, f"正在另存表「{tname}」", work, on_cancel=self.engine.interrupt)
        if res.cancelled:
            self.statusMessage.emit(f"已取消另存表「{tname}」，未生成文件")
            return
        if res.error is not None:
            QMessageBox.critical(self, "保存失败", str(res.error))
            return
        QMessageBox.information(self, "另存为成功", f"已将「{tname}」（共 {res.value:,} 行）保存至：\n{path}")

    def write_back_to_source(self, tname: str) -> None:
        src = self.engine.sources.get(tname.upper())
        if not src:
            return
        try:
            nrows = self.engine.row_count(tname)
        except Exception:  # noqa: BLE001
            nrows = 0
        ext = os.path.splitext(src.path)[1].lower()
        from ..core.loader import CSV_EXT
        external_note = (
            "\n\n⚠️ 检测到原文件在导入后被外部修改过，写回将覆盖目标工作表的外部改动（原文件已自动备份）。"
            if src.file_changed()
            else ""
        )
        if ext in CSV_EXT:
            esc_state = (
                "已开启（对 = + - @ 及制表符/换行开头的非数字格与表头/前导行加单引号）"
                if self.escape_csv_on_write_back
                else "未开启（按内存值原样忠实写回；可在顶部「保存/写回表」菜单开启）"
            )
            detail_note = (
                f"\n\n说明：将沿用原 CSV 编码（{src.csv_encoding}）、分隔符（{repr(src.csv_delimiter)}）与表头前导说明行。"
                f"\n当前 CSV 防公式注入转义：{esc_state}"
            )
        else:
            detail_note = (
                "\n\n说明：其他工作表、表头上方标题合并区、列宽及嵌入图片将保留；"
                "目标数据区中的单元格将以计算后的纯数据值写回（数据区内合并单元格与隔行样式会按首行样式统一整理）。"
            )
        detail_note = external_note + detail_note
        if ext in (".xlsx", ".xlsm") and nrows > FAST_WRITEBACK_THRESHOLD:
            single_xlsx = False
            if ext == ".xlsx":
                try:
                    single_xlsx = list_sheets(src.path) == [src.sheet]
                except Exception:  # noqa: BLE001
                    single_xlsx = False
            if single_xlsx:
                detail_note = (
                    f"\n\n⚠️ 大表高速写回提示：当前表共 {nrows:,} 行（超过 {FAST_WRITEBACK_THRESHOLD:,} 行阈值），"
                    "单工作表 .xlsx 将启用常量内存高速重写模式——表头上方文字与全部数据值完整保留，"
                    "但原表头合并区、列宽、单元格样式及嵌入对象将重置为标准表格格式！"
                )
            else:
                detail_note += (
                    f"\n\n提示：当前表共 {nrows:,} 行且为多工作表/宏工作簿，为完整保留其他工作表与样式将执行原地写回，可能需要数十秒，请耐心等待。"
                )

        if src.ignored_trailing_cols or src.ignored_stray_rows:
            stray_parts: list[str] = []
            if src.ignored_trailing_cols:
                stray_parts.append(f"{src.ignored_trailing_cols} 列右侧无名残留")
            if src.ignored_stray_rows:
                stray_parts.append(f"{src.ignored_stray_rows} 行尾部孤立残留")
            detail_note += f"\n提示：导入时曾自动忽略 {'、'.join(stray_parts)}，写回后原工作表中这些表外残留格将被一并清理。"

        ans = QMessageBox.question(
            self,
            "确认写回原文件",
            f"即将把内存中表「{tname}」（{nrows:,} 行）的当前数据写回原文件：\n{src.path}"
            + (f"\n工作表：{src.sheet}" if src.sheet else "")
            + detail_note
            + "\n写回前会自动在同目录的「ExcelSQL_备份」文件夹下生成不重名的原文件备份。\n确定继续吗？",
        )
        if ans != QMessageBox.Yes:
            return
        res = run_task(
            self,
            f"正在写回原文件：{os.path.basename(src.path)}",
            lambda prog: self.engine.write_back(
                tname, escape_csv_formulas=self.escape_csv_on_write_back, progress=prog
            ),
            on_cancel=self.engine.interrupt,
        )
        if res.cancelled:
            self.statusMessage.emit(f"已取消写回表「{tname}」（原文件未被修改）")
            return
        if res.error is not None:
            QMessageBox.critical(self, "写回失败", str(res.error))
            return
        self.refresh()
        QMessageBox.information(
            self,
            "写回成功",
            f"已成功写回原文件：\n{src.path}\n\n原文件备份已保存至：\n{res.value}",
        )

    def reload_source_table(self, tname: str) -> None:
        src = self.engine.sources.get(tname.upper())
        if not src:
            return
        if src.dirty:
            ans = QMessageBox.question(
                self, "确认重新加载", f"表「{tname}」在内存中有增删改操作尚未保存，重新加载将恢复为原文件内容。确定继续吗？"
            )
            if ans != QMessageBox.Yes:
                return
        res = run_task(
            self,
            f"正在从原文件重新加载表「{tname}」",
            lambda prog: self.engine.reload_source(tname, progress=prog),
            on_cancel=self.engine.interrupt,
        )
        if res.cancelled:
            # Reloading is atomic (staging table), so the original table is unchanged;
            # refresh anyway so the catalog never stays stale.
            self.refresh()
            self.catalogChanged.emit()
            self.statusMessage.emit(f"已取消重新加载表「{tname}」（原表未改动）")
            return
        if res.error is not None:
            QMessageBox.critical(self, "重新加载失败", str(res.error))
            return
        self.refresh()
        self.catalogChanged.emit()
        override_warns = list(self.engine.last_override_warnings)
        if override_warns:
            QMessageBox.warning(
                self,
                "字段类型记忆提示",
                f"已按之前保存的字段类型重新转换表「{tname}」，以下值无法转换并已置为 NULL：\n"
                + "\n".join(override_warns),
            )
        if self.engine.last_view_sync_warnings:
            warn_names = self.engine.last_view_sync_warnings
            QMessageBox.warning(
                self,
                "依赖视图失效提示",
                f"已从原文件重新加载表「{tname}」，以下 {len(warn_names)} 个依赖它的视图因列结构变化当前已失效：\n"
                + "、".join(warn_names),
            )

    def reconfigure_source(self, tname: str) -> None:
        src = self.engine.sources.get(tname.upper())
        if not src:
            return
        dlg = ImportDialog(
            [src.path],
            preset_options=src.options,
            preset_sheet=src.sheet,
            preset_table_name=src.name,
            parent=self,
        )
        if dlg.exec() == ImportDialog.Accepted:
            items = dlg.selected_items()
            if not items:
                return
            view_warnings: list[str] = []
            override_warns: list[str] = []
            kept_overrides = dict(src.col_overrides)
            n = len(items)

            def work(prog) -> None:
                for i, it in enumerate(items):
                    sub = prog.slice(i / max(1, n), (i + 1) / max(1, n))
                    # Create/replace the (possibly renamed) table first; add_source commits
                    # atomically, so cancelling before it finishes leaves the old table intact.
                    self.engine.add_source(
                        it.path,
                        it.sheet,
                        it.table_name,
                        it.options,
                        replace=True,
                        col_overrides=kept_overrides,
                        progress=sub,
                    )
                    view_warnings.extend(self.engine.last_view_sync_warnings)
                    override_warns.extend(self.engine.last_override_warnings)
                    if it.table_name.upper() != tname.upper() and any(
                        t.upper() == tname.upper() for t in self.engine.table_names()
                    ):
                        # Only remove the old table once its replacement exists.
                        self.engine.remove_table(tname)
                        view_warnings.extend(self.engine.last_view_sync_warnings)

            res = run_task(
                self,
                f"正在按新选项重新导入表「{tname}」",
                work,
                on_cancel=self.engine.interrupt,
            )
            self.refresh()
            self.catalogChanged.emit()
            if res.cancelled:
                still_old = any(t.upper() == tname.upper() for t in self.engine.table_names())
                if still_old:
                    self.statusMessage.emit(f"已取消重新导入表「{tname}」（原表未改动）")
                elif len(items) == 1:
                    self.statusMessage.emit(f"已取消重新导入表「{tname}」（新表已建立）")
                else:
                    self.statusMessage.emit(f"已取消重新导入表「{tname}」（原表已由新表替换，其余工作表未处理）")
                return
            if res.error is not None:
                QMessageBox.critical(self, "重新导入失败", str(res.error))
                return
            if override_warns:
                QMessageBox.warning(
                    self,
                    "字段类型记忆提示",
                    f"表「{tname}」已按之前保存的字段类型重新转换，以下值无法转换并已置为 NULL：\n"
                    + "\n".join(dict.fromkeys(override_warns)),
                )
            view_warnings = list(dict.fromkeys(view_warnings))
            if view_warnings:
                QMessageBox.warning(
                    self,
                    "依赖视图失效提示",
                    f"表「{tname}」已按新选项重新导入，以下 {len(view_warnings)} 个依赖它的视图因表名或列结构变化当前已失效：\n"
                    + "、".join(view_warnings),
                )

    def rename_table_dialog(self, tname: str) -> None:
        new_name, ok = QInputDialog.getText(self, "重命名表", f"将表「{tname}」重命名为：", text=tname)
        if not ok or not new_name.strip() or new_name.strip() == tname:
            return
        try:
            self.engine.rename_table(tname, new_name.strip())
            self.refresh()
            self.catalogChanged.emit()
            if self.engine.last_view_sync_warnings:
                QMessageBox.warning(
                    self,
                    "部分依赖视图未自动更新",
                    f"表已重命名为「{new_name.strip()}」，但有 {len(self.engine.last_view_sync_warnings)} 个依赖视图未能自动更新：\n"
                    + "、".join(self.engine.last_view_sync_warnings),
                )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "重命名失败", str(exc))

    def remove_table_dialog(self, tname: str) -> None:
        src = self.engine.sources.get(tname.upper())
        msg = f"确定从当前工作区移除表「{tname}」吗？（不会删除磁盘上的原 Excel 文件）"
        if src and src.dirty:
            msg = f"表「{tname}」在内存中有未保存的增删改修改！确定放弃修改并移除该表吗？"
        if QMessageBox.question(self, "移除表", msg) != QMessageBox.Yes:
            return
        self.engine.remove_table(tname)
        self.refresh()
        self.catalogChanged.emit()
        if self.engine.last_view_sync_warnings:
            QMessageBox.warning(
                self,
                "依赖视图失效提示",
                f"已移除表「{tname}」，以下 {len(self.engine.last_view_sync_warnings)} 个依赖它的视图当前已失效（重新导入同名表后可恢复）：\n"
                + "、".join(self.engine.last_view_sync_warnings),
            )

    def remove_view_dialog(self, vname: str) -> None:
        if QMessageBox.question(self, "删除视图", f"确定删除视图「{vname}」吗？") != QMessageBox.Yes:
            return
        self.engine.remove_view(vname)
        self.refresh()
        self.catalogChanged.emit()
        if self.engine.last_view_sync_warnings:
            QMessageBox.warning(
                self,
                "依赖视图失效提示",
                f"已删除视图「{vname}」，以下 {len(self.engine.last_view_sync_warnings)} 个依赖它的下游视图当前已失效：\n"
                + "、".join(self.engine.last_view_sync_warnings),
            )
