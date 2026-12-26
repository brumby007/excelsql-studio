"""Multi-tab Oracle SQL editor with syntax highlighting, table.column autocomplete & templates."""
from __future__ import annotations

import re

import sqlglot
from PySide6.QtCore import QRect, QSize, QStringListModel, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QCompleter,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core.dialect import split_statements
from .theme import Colors, code_font

ORACLE_KEYWORDS = [
    "SELECT", "FROM", "WHERE", "GROUP", "BY", "HAVING", "ORDER", "ASC", "DESC",
    "NULLS", "FIRST", "LAST", "DISTINCT", "AS", "AND", "OR", "NOT", "IN", "EXISTS",
    "BETWEEN", "LIKE", "IS", "NULL", "CASE", "WHEN", "THEN", "ELSE", "END",
    "JOIN", "LEFT", "RIGHT", "FULL", "OUTER", "INNER", "CROSS", "ON", "USING",
    "UNION", "ALL", "MINUS", "EXCEPT", "INTERSECT", "WITH", "RECURSIVE",
    "CONNECT", "PRIOR", "START", "LEVEL", "ROWNUM", "DUAL", "FETCH", "NEXT",
    "ROWS", "ONLY", "OFFSET", "LIMIT", "OVER", "PARTITION", "RANGE", "UNBOUNDED",
    "PRECEDING", "FOLLOWING", "CURRENT", "ROW", "KEEP", "DENSE_RANK",
    "PIVOT", "UNPIVOT", "FOR", "ROLLUP", "CUBE", "GROUPING", "SETS",
    "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE", "MERGE", "MATCHED",
    "CREATE", "OR", "REPLACE", "TABLE", "VIEW", "DROP", "TRUNCATE", "ALTER",
    "ADD", "COLUMN", "RENAME", "TO", "MODIFY", "VARCHAR2", "NVARCHAR2", "NUMBER",
    "DATE", "TIMESTAMP", "CHAR", "CLOB", "INTEGER", "DOUBLE", "DECIMAL",
]

ORACLE_FUNCTIONS = [
    "NVL", "NVL2", "DECODE", "COALESCE", "NULLIF", "LNNVL",
    "SUBSTR", "SUBSTRB", "INSTR", "INSTRB", "LENGTH", "LENGTHB",
    "LPAD", "RPAD", "TRIM", "LTRIM", "RTRIM", "REPLACE", "TRANSLATE",
    "UPPER", "LOWER", "INITCAP", "CONCAT", "CHR", "ASCII", "REVERSE",
    "REGEXP_LIKE", "REGEXP_SUBSTR", "REGEXP_INSTR", "REGEXP_REPLACE", "REGEXP_COUNT",
    "ROUND", "TRUNC", "CEIL", "FLOOR", "MOD", "REMAINDER", "ABS", "SIGN",
    "POWER", "SQRT", "EXP", "LN", "LOG", "BITAND", "GREATEST", "LEAST", "WIDTH_BUCKET",
    "TO_CHAR", "TO_DATE", "TO_TIMESTAMP", "TO_NUMBER", "CAST",
    "SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE", "ADD_MONTHS", "MONTHS_BETWEEN",
    "LAST_DAY", "NEXT_DAY", "EXTRACT",
    "COUNT", "SUM", "AVG", "MIN", "MAX", "MEDIAN", "STDDEV", "VARIANCE",
    "LISTAGG", "WITHIN", "WM_CONCAT",
    "ROW_NUMBER", "RANK", "LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE",
    "NTILE", "RATIO_TO_REPORT", "CUME_DIST", "PERCENT_RANK",
    "SYS_GUID", "USER",
]


class OracleSyntaxHighlighter(QSyntaxHighlighter):
    """Syntax highlighter supporting Oracle SQL keywords, functions, strings & block comments."""

    def __init__(self, doc) -> None:
        super().__init__(doc)
        self._kw_re = re.compile(r"\b(?:" + "|".join(ORACLE_KEYWORDS) + r")\b", re.IGNORECASE)
        self._fn_re = re.compile(r"\b(?:" + "|".join(ORACLE_FUNCTIONS) + r")\b", re.IGNORECASE)
        self._num_re = re.compile(r"\b\d+(?:\.\d+)?\b")
        self._str_re = re.compile(r"'(?:''|[^'])*'")
        self._line_cmt_re = re.compile(r"--[^\n]*")
        self.refresh_colors()

    def refresh_colors(self) -> None:
        c = Colors.get()
        self.fmt_kw = QTextCharFormat()
        self.fmt_kw.setForeground(c["keyword"])
        self.fmt_kw.setFontWeight(QFont.Bold)

        self.fmt_fn = QTextCharFormat()
        self.fmt_fn.setForeground(c["function"])

        self.fmt_str = QTextCharFormat()
        self.fmt_str.setForeground(c["string"])

        self.fmt_num = QTextCharFormat()
        self.fmt_num.setForeground(c["number"])

        self.fmt_cmt = QTextCharFormat()
        self.fmt_cmt.setForeground(c["comment"])
        self.fmt_cmt.setFontItalic(True)

    def highlightBlock(self, text: str) -> None:
        for m in self._num_re.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self.fmt_num)
        for m in self._fn_re.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self.fmt_fn)
        for m in self._kw_re.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self.fmt_kw)
        for m in self._str_re.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self.fmt_str)
        for m in self._line_cmt_re.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self.fmt_cmt)

        # Multi-line /* ... */ comments
        self.setCurrentBlockState(0)
        start = 0
        if self.previousBlockState() != 1:
            start = text.find("/*")
        while start >= 0:
            end = text.find("*/", start + 2 if self.previousBlockState() != 1 else start)
            if end == -1:
                self.setCurrentBlockState(1)
                length = len(text) - start
            else:
                length = end - start + 2
            self.setFormat(start, length, self.fmt_cmt)
            start = text.find("/*", start + length) if end != -1 else -1


class _LineNumberArea(QWidget):
    def __init__(self, editor: "SqlCodeEdit") -> None:
        super().__init__(editor)
        self.editor = editor

    def sizeHint(self) -> QSize:
        return QSize(self.editor.line_number_area_width(), 0)

    def paintEvent(self, event) -> None:
        self.editor.paint_line_numbers(event)


class SqlCodeEdit(QPlainTextEdit):
    """Single SQL editor tab with line numbers, current-statement highlight, and smart completion."""

    executeRequested = Signal()
    executeAllRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFont(code_font(11))
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.setLineWrapMode(QPlainTextEdit.NoWrap)

        self._schema: dict[str, list[str]] = {}  # table_name -> [col1, col2, ...]
        self._error_line: int | None = None

        self._gutter = _LineNumberArea(self)
        self.blockCountChanged.connect(self._update_gutter_width)
        self.updateRequest.connect(self._update_gutter)
        self.cursorPositionChanged.connect(self._highlight_lines)
        self._update_gutter_width(0)

        self.highlighter = OracleSyntaxHighlighter(self.document())

        self._completer_model = QStringListModel(self)
        self._completer = QCompleter(self._completer_model, self)
        self._completer.setWidget(self)
        self._completer.setCompletionMode(QCompleter.PopupCompletion)
        self._completer.setCaseSensitivity(Qt.CaseInsensitive)
        self._completer.setFilterMode(Qt.MatchContains)
        self._completer.activated.connect(self._insert_completion)
        self._rebuild_default_words()
        self._highlight_lines()

    def set_schema(self, schema: dict[str, list[str]]) -> None:
        self._schema = schema
        self._rebuild_default_words()

    def _rebuild_default_words(self) -> None:
        words: list[str] = []
        seen: set[str] = set()
        for t, cols in self._schema.items():
            if t.upper() not in seen:
                words.append(t)
                seen.add(t.upper())
            for c in cols:
                if c.upper() not in seen:
                    words.append(c)
                    seen.add(c.upper())
        for w in ORACLE_FUNCTIONS + ORACLE_KEYWORDS:
            if w.upper() not in seen:
                words.append(w)
                seen.add(w.upper())
        self._default_words = words
        self._completer_model.setStringList(words)

    # ---------------------------------------------------------------- gutter & line highlight
    def line_number_area_width(self) -> int:
        digits = max(2, len(str(max(1, self.blockCount()))))
        return 14 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_gutter_width(self, _count: int) -> None:
        self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)

    def _update_gutter(self, rect: QRect, dy: int) -> None:
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_gutter_width(0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._gutter.setGeometry(QRect(cr.left(), cr.top(), self.line_number_area_width(), cr.height()))

    def paint_line_numbers(self, event) -> None:
        painter = QPainter(self._gutter)
        c = Colors.get()
        block = self.firstVisibleBlock()
        block_num = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        cur_block = self.textCursor().blockNumber()

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.setPen(c["keyword"] if block_num == cur_block else c["gutter_fg"])
                painter.drawText(
                    0,
                    top,
                    self._gutter.width() - 6,
                    self.fontMetrics().height(),
                    Qt.AlignRight,
                    str(block_num + 1),
                )
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            block_num += 1

    def set_error_line(self, line_1based: int | None) -> None:
        self._error_line = line_1based
        self._highlight_lines()

    def current_statement_span(self) -> tuple[int, int, str] | None:
        text = self.toPlainText()
        stmts = split_statements(text)
        if not stmts:
            return None
        pos = self.textCursor().position()
        for idx, (s, e, st) in enumerate(stmts):
            # Include trailing semicolon / whitespace right after the statement
            next_s = stmts[idx + 1][0] if idx + 1 < len(stmts) else len(text) + 1
            if s <= pos <= e + 1 or (pos < next_s and idx == 0 and pos < s):
                return (s, e, st)
            if s <= pos < next_s:
                return (s, e, st)
        return stmts[-1]

    def _highlight_lines(self) -> None:
        if self.isReadOnly():
            return
        c = Colors.get()
        selections: list[QTextEdit.ExtraSelection] = []

        # Highlight current line
        sel = QTextEdit.ExtraSelection()
        sel.format.setBackground(c["current_line"])
        sel.format.setProperty(QTextCharFormat.FullWidthSelection, True)
        sel.cursor = self.textCursor()
        sel.cursor.clearSelection()
        selections.append(sel)

        # Highlight error line if present
        if self._error_line is not None and 1 <= self._error_line <= self.blockCount():
            blk = self.document().findBlockByNumber(self._error_line - 1)
            if blk.isValid():
                es = QTextEdit.ExtraSelection()
                es.format.setBackground(c["error_line"])
                es.format.setProperty(QTextCharFormat.FullWidthSelection, True)
                es.cursor = QTextCursor(blk)
                selections.append(es)

        self.setExtraSelections(selections)

    # ---------------------------------------------------------------- editing helpers
    def toggle_comment(self) -> None:
        cur = self.textCursor()
        doc = self.document()
        start_pos = cur.selectionStart()
        end_pos = cur.selectionEnd()
        b_start = doc.findBlock(start_pos).blockNumber()
        b_end = doc.findBlock(end_pos).blockNumber()
        if end_pos > start_pos and doc.findBlock(end_pos).position() == end_pos and b_end > b_start:
            b_end -= 1

        blocks = [doc.findBlockByNumber(i) for i in range(b_start, b_end + 1)]
        all_commented = all(b.text().lstrip().startswith("--") for b in blocks if b.text().strip())

        cur.beginEditBlock()
        for b in blocks:
            bc = QTextCursor(b)
            txt = b.text()
            if all_commented:
                idx = txt.find("--")
                if idx >= 0:
                    bc.movePosition(QTextCursor.Right, QTextCursor.MoveAnchor, idx)
                    rm_len = 3 if txt[idx:idx + 3] == "-- " else 2
                    bc.movePosition(QTextCursor.Right, QTextCursor.KeepAnchor, rm_len)
                    bc.removeSelectedText()
            else:
                bc.insertText("-- ")
        cur.endEditBlock()

    # ---------------------------------------------------------------- autocomplete
    def _resolve_alias_table(self, alias: str) -> str | None:
        up = alias.upper()
        for t in self._schema:
            if t.upper() == up:
                return t
        # Look for `<table_name> [AS] <alias>` in current text
        text = self.toPlainText()
        pat = re.compile(
            r"\b(?:FROM|JOIN|,)\s*(\"[^\"]+\"|[\w\u4e00-\u9fff]+)(?:\s+AS)?\s+"
            + re.escape(alias)
            + r"\b",
            re.IGNORECASE,
        )
        m = pat.search(text)
        if m:
            raw_t = m.group(1).strip('"')
            for t in self._schema:
                if t.upper() == raw_t.upper():
                    return t
        return None

    def _word_and_qualifier_under_cursor(self) -> tuple[str | None, str]:
        cur = self.textCursor()
        block_text = cur.block().text()[:cur.positionInBlock()]
        m = re.search(r"(?:([\w\u4e00-\u9fff]+)\.)?([\w\u4e00-\u9fff]*)$", block_text)
        if not m:
            return None, ""
        return m.group(1), m.group(2)

    def _insert_completion(self, completion: str) -> None:
        cur = self.textCursor()
        _, prefix = self._word_and_qualifier_under_cursor()
        if prefix:
            cur.movePosition(QTextCursor.Left, QTextCursor.KeepAnchor, len(prefix))
        cur.insertText(completion)
        self.setTextCursor(cur)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._error_line is not None and event.text():
            self.set_error_line(None)

        if self._completer.popup().isVisible():
            if event.key() in (Qt.Key_Enter, Qt.Key_Return, Qt.Key_Tab):
                event.ignore()
                return
            if event.key() == Qt.Key_Escape:
                self._completer.popup().hide()
                event.accept()
                return

        if event.key() == Qt.Key_F8 or (
            event.modifiers() == Qt.ControlModifier and event.key() in (Qt.Key_Return, Qt.Key_Enter)
        ):
            self.executeRequested.emit()
            event.accept()
            return

        if event.modifiers() == (Qt.ControlModifier | Qt.ShiftModifier) and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.executeAllRequested.emit()
            event.accept()
            return

        if event.modifiers() == Qt.ControlModifier and event.key() == Qt.Key_Slash:
            self.toggle_comment()
            event.accept()
            return

        if event.key() == Qt.Key_Tab and not (event.modifiers() & Qt.ControlModifier):
            self.insertPlainText("    ")
            event.accept()
            return

        super().keyPressEvent(event)

        # Trigger completion after typing identifier characters or '.'
        ch = event.text()
        if not ch or (not ch.isalnum() and ch not in ("_", ".") and ord(ch) < 0x4E00):
            self._completer.popup().hide()
            return

        qualifier, prefix = self._word_and_qualifier_under_cursor()
        if qualifier:
            tbl = self._resolve_alias_table(qualifier)
            cols = self._schema.get(tbl, []) if tbl else []
            if not cols:
                self._completer.popup().hide()
                return
            self._completer_model.setStringList(cols)
        else:
            if len(prefix) < 2:
                self._completer.popup().hide()
                return
            self._completer_model.setStringList(self._default_words)

        self._completer.setCompletionPrefix(prefix)
        if self._completer.completionCount() == 0:
            self._completer.popup().hide()
            return
        popup = self._completer.popup()
        popup.setCurrentIndex(self._completer.completionModel().index(0, 0))
        cr = self.cursorRect()
        cr.setWidth(max(240, popup.sizeHintForColumn(0) + popup.verticalScrollBar().sizeHint().width() + 24))
        self._completer.complete(cr)


SQL_TEMPLATES: list[tuple[str, str]] = [
    (
        "1. 多表同列相加 vs 目标表比对差异（A+B+C 对比 D）",
        """-- 场景1：把 A、B、C 三张表的金额按关联键合并相加，与 D 表比对差异
WITH abc_sum AS (
    SELECT 客户号, SUM(金额) AS 合计金额
    FROM (
        SELECT 客户号, 金额 FROM A
        UNION ALL
        SELECT 客户号, 金额 FROM B
        UNION ALL
        SELECT 客户号, 金额 FROM C
    )
    GROUP BY 客户号
)
SELECT
    COALESCE(s.客户号, d.客户号) AS 客户号,
    s.合计金额 AS ABC合计,
    d.金额 AS D表金额,
    NVL(s.合计金额, 0) - NVL(d.金额, 0) AS 差额,
    CASE
        WHEN s.客户号 IS NULL THEN '仅D表有'
        WHEN d.客户号 IS NULL THEN '仅ABC有'
        WHEN NVL(s.合计金额, 0) <> NVL(d.金额, 0) THEN '金额不一致'
        ELSE '一致'
    END AS 比对结果
FROM abc_sum s
FULL OUTER JOIN D d ON s.客户号 = d.客户号
WHERE s.客户号 IS NULL OR d.客户号 IS NULL OR NVL(s.合计金额, 0) <> NVL(d.金额, 0)
ORDER BY 比对结果, 客户号;
""",
    ),
    (
        "2. A 表按列 GROUP BY 汇总后 与 B 表比对差异",
        """-- 场景2：A 表先按某列 GROUP BY 汇总，再与 B 表核对差异
WITH a_grp AS (
    SELECT 客户号, COUNT(*) AS 明细笔数, SUM(金额) AS 汇总金额
    FROM A
    GROUP BY 客户号
)
SELECT
    COALESCE(a.客户号, b.客户号) AS 客户号,
    a.明细笔数,
    a.汇总金额 AS A汇总金额,
    b.金额 AS B表金额,
    NVL(a.汇总金额, 0) - NVL(b.金额, 0) AS 差异金额,
    DECODE(SIGN(ABS(NVL(a.汇总金额, 0) - NVL(b.金额, 0))), 0, '一致', '有差异') AS 状态
FROM a_grp a
FULL OUTER JOIN B b ON a.客户号 = b.客户号
WHERE a.客户号 IS NULL OR b.客户号 IS NULL OR NVL(a.汇总金额, 0) <> NVL(b.金额, 0);
""",
    ),
    (
        "3. 两表 MINUS 双向查差异（仅在A表 / 仅在B表）",
        """-- 双向 MINUS：同时找出「A有B没有」和「B有A没有」的数据
SELECT '仅在A表' AS 差异来源, 客户号, 金额 FROM (
    SELECT 客户号, 金额 FROM A
    MINUS
    SELECT 客户号, 金额 FROM B
)
UNION ALL
SELECT '仅在B表' AS 差异来源, 客户号, 金额 FROM (
    SELECT 客户号, 金额 FROM B
    MINUS
    SELECT 客户号, 金额 FROM A
);
""",
    ),
    (
        "4. Oracle (+) 外连接 / LEFT JOIN 查找未匹配记录",
        """-- 使用 Oracle 传统 (+) 外连接查找 A 表在 B 表中没有对应记录的行
SELECT a.*
FROM A a, B b
WHERE a.客户号 = b.客户号(+)
  AND b.客户号 IS NULL;
""",
    ),
    (
        "5. 单表核查重复主键记录（GROUP BY HAVING COUNT > 1）",
        """-- 检查某张表中关键字段是否存在重复
SELECT 客户号, COUNT(*) AS 重复次数
FROM A
GROUP BY 客户号
HAVING COUNT(*) > 1
ORDER BY 重复次数 DESC;
""",
    ),
    (
        "6. 用另一张表批量更新本表（Oracle MERGE INTO）",
        """-- 用 B 表的数据批量更新/插入到 A 表（仅修改内存副本，可在左侧右键 A 表写回或另存为）
MERGE INTO A t
USING B s
ON (t.客户号 = s.客户号)
WHEN MATCHED THEN
    UPDATE SET t.金额 = s.金额
WHEN NOT MATCHED THEN
    INSERT (客户号, 金额) VALUES (s.客户号, s.金额);
""",
    ),
    (
        "7. 将比对结果保存为中间表（CREATE TABLE AS SELECT）",
        """-- 生成一张新中间表，它会出现在左侧列表，可继续查询或一键导出 Excel
CREATE OR REPLACE TABLE 差异汇总 AS
SELECT 客户号, 金额 FROM A
MINUS
SELECT 客户号, 金额 FROM B;
""",
    ),
]


class SqlEditorArea(QWidget):
    """Multi-tab SQL script editor with template menu, find bar and SQL formatter."""

    executeStatementRequested = Signal()
    executeAllRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._schema: dict[str, list[str]] = {}
        self._tab_seq = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 6, 4)
        layout.setSpacing(4)

        # Mini header bar above tabs: template menu + format + comment + find + new tab
        bar = QHBoxLayout()
        bar.setSpacing(6)

        btn_tpl = QPushButton("📋 插入常用比对 SQL 模板 ▾")
        tpl_menu = QMenu(btn_tpl)
        for title, code in SQL_TEMPLATES:
            tpl_menu.addAction(title, lambda c=code, t=title: self.insert_template(t, c))
        btn_tpl.setMenu(tpl_menu)
        bar.addWidget(btn_tpl)

        btn_fmt = QPushButton("美化 SQL")
        btn_fmt.setToolTip("自动排版格式化当前 SQL 语句 (Ctrl+Shift+F)")
        btn_fmt.setShortcut(QKeySequence("Ctrl+Shift+F"))
        btn_fmt.clicked.connect(self.format_current_sql)
        bar.addWidget(btn_fmt)

        btn_cmt = QPushButton("注释/取消 (Ctrl+/)")
        btn_cmt.clicked.connect(lambda: self.current_editor().toggle_comment() if self.current_editor() else None)
        bar.addWidget(btn_cmt)

        btn_find = QPushButton("查找 (Ctrl+F)")
        btn_find.setShortcut(QKeySequence.Find)
        btn_find.clicked.connect(self.toggle_find_bar)
        bar.addWidget(btn_find)

        bar.addStretch(1)
        hint = QLabel("快捷键：F8 / Ctrl+Enter 执行当前或选中语句  |  Ctrl+Shift+Enter 全部执行")
        hint.setObjectName("hint")
        bar.addWidget(hint)
        layout.addLayout(bar)

        # Collapsible Find / Replace bar
        self.find_bar = QWidget(self)
        fl = QHBoxLayout(self.find_bar)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(4)
        self.find_input = QLineEdit()
        self.find_input.setPlaceholderText("输入查找内容，回车查找下一个…")
        self.find_input.returnPressed.connect(lambda: self._find_next(True))
        fl.addWidget(QLabel("查找："))
        fl.addWidget(self.find_input, 1)
        btn_prev = QPushButton("上一个")
        btn_prev.clicked.connect(lambda: self._find_next(False))
        btn_next = QPushButton("下一个")
        btn_next.clicked.connect(lambda: self._find_next(True))
        fl.addWidget(btn_prev)
        fl.addWidget(btn_next)

        self.replace_input = QLineEdit()
        self.replace_input.setPlaceholderText("替换为…")
        fl.addWidget(QLabel("替换："))
        fl.addWidget(self.replace_input, 1)
        btn_rep = QPushButton("全部替换")
        btn_rep.clicked.connect(self._replace_all)
        fl.addWidget(btn_rep)
        btn_close_find = QToolButton()
        btn_close_find.setText("×")
        btn_close_find.clicked.connect(self.find_bar.hide)
        fl.addWidget(btn_close_find)
        self.find_bar.hide()
        layout.addWidget(self.find_bar)

        # Tab widget
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("editorTabs")
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.tabBarDoubleClicked.connect(self._rename_tab)

        btn_new = QToolButton(self.tabs)
        btn_new.setText("＋ 新建脚本")
        btn_new.clicked.connect(lambda: self.add_script_tab())
        self.tabs.setCornerWidget(btn_new, Qt.TopRightCorner)
        layout.addWidget(self.tabs, 1)

        self.add_script_tab(
            "查询脚本 1",
            "-- 欢迎使用 ExcelSQL Studio（默认兼容 Oracle SQL 语法）\n"
            "-- 1. 点击左上角「＋ 添加 Excel / CSV」导入表格（或直接把文件拖进左侧列表）\n"
            "-- 2. 编写 SQL 后按 F8 或 Ctrl+Enter 执行；也可点击上方「⚡ 数据比对向导」免写 SQL 比对差异\n\n"
            "SELECT SYSDATE AS 当前时间, USER AS 当前环境, 'A' || NULL || 'B' AS Oracle拼接测试 FROM DUAL;\n",
        )

    def add_script_tab(self, title: str | None = None, text: str = "") -> SqlCodeEdit:
        self._tab_seq += 1
        ed = SqlCodeEdit(self.tabs)
        ed.set_schema(self._schema)
        ed.setPlainText(text)
        ed.executeRequested.connect(self.executeStatementRequested.emit)
        ed.executeAllRequested.connect(self.executeAllRequested.emit)
        idx = self.tabs.addTab(ed, title or f"查询脚本 {self._tab_seq}")
        self.tabs.setCurrentIndex(idx)
        ed.setFocus()
        return ed

    def _close_tab(self, idx: int) -> None:
        if self.tabs.count() <= 1:
            ed = self.current_editor()
            if ed:
                ed.clear()
            return
        w = self.tabs.widget(idx)
        self.tabs.removeTab(idx)
        if w:
            w.deleteLater()

    def _rename_tab(self, idx: int) -> None:
        if idx < 0:
            return
        old = self.tabs.tabText(idx)
        new, ok = QInputDialog.getText(self, "重命名脚本标签", "脚本名称：", text=old)
        if ok and new.strip():
            self.tabs.setTabText(idx, new.strip())

    def current_editor(self) -> SqlCodeEdit | None:
        w = self.tabs.currentWidget()
        return w if isinstance(w, SqlCodeEdit) else None

    def set_schema(self, schema: dict[str, list[str]]) -> None:
        self._schema = schema
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, SqlCodeEdit):
                w.set_schema(schema)

    def insert_text_at_cursor(self, text: str) -> None:
        ed = self.current_editor() or self.add_script_tab()
        ed.insertPlainText(text)
        ed.setFocus()

    def insert_template(self, title: str, code: str) -> None:
        ed = self.current_editor()
        if ed and not ed.toPlainText().strip():
            ed.setPlainText(code)
            ed.setFocus()
        else:
            short = title.split(".", 1)[-1].strip()[:14]
            self.add_script_tab(short, code)

    def sql_to_execute(self, run_all: bool = False) -> tuple[list[tuple[int, str]], int]:
        """Return ([(start_line_1based, stmt_sql), ...], base_offset) to execute."""
        ed = self.current_editor()
        if not ed:
            return [], 0
        ed.set_error_line(None)
        full = ed.toPlainText()
        cur = ed.textCursor()
        if cur.hasSelection() and not run_all:
            sel_start = cur.selectionStart()
            sel_text = full[sel_start:cur.selectionEnd()]
            base_line = full.count("\n", 0, sel_start) + 1
            parts = split_statements(sel_text)
            return [(base_line + sel_text.count("\n", 0, s), st) for s, _, st in parts], sel_start

        if run_all:
            parts = split_statements(full)
            return [(full.count("\n", 0, s) + 1, st) for s, _, st in parts], 0

        span = ed.current_statement_span()
        if not span:
            return [], 0
        s, _, st = span
        return [(full.count("\n", 0, s) + 1, st)], s

    def format_current_sql(self) -> None:
        ed = self.current_editor()
        if not ed:
            return
        full = ed.toPlainText()
        stmts = split_statements(full)
        if not stmts:
            return
        formatted_chunks: list[str] = []
        for _, _, st in stmts:
            try:
                pretty = sqlglot.transpile(st, read="oracle", write="oracle", pretty=True)[0]
                formatted_chunks.append(pretty + ";")
            except Exception:  # noqa: BLE001
                formatted_chunks.append(st + ";")
        cur = ed.textCursor()
        cur.beginEditBlock()
        cur.select(QTextCursor.Document)
        cur.insertText("\n\n".join(formatted_chunks) + "\n")
        cur.endEditBlock()

    # ---------------------------------------------------------------- find / replace
    def toggle_find_bar(self) -> None:
        if self.find_bar.isVisible():
            self.find_bar.hide()
        else:
            self.find_bar.show()
            ed = self.current_editor()
            if ed and ed.textCursor().hasSelection():
                self.find_input.setText(ed.textCursor().selectedText())
            self.find_input.setFocus()
            self.find_input.selectAll()

    def _find_next(self, forward: bool = True) -> None:
        ed = self.current_editor()
        kw = self.find_input.text()
        if not ed or not kw:
            return
        from PySide6.QtGui import QTextDocument
        flags = QTextDocument.FindFlags() if forward else QTextDocument.FindBackward
        if not ed.find(kw, flags):
            # Wrap around
            cur = ed.textCursor()
            cur.movePosition(QTextCursor.Start if forward else QTextCursor.End)
            ed.setTextCursor(cur)
            ed.find(kw, flags)

    def _replace_all(self) -> None:
        ed = self.current_editor()
        kw = self.find_input.text()
        if not ed or not kw:
            return
        rep = self.replace_input.text()
        txt = ed.toPlainText()
        cnt = txt.count(kw)
        if cnt == 0:
            QMessageBox.information(self, "替换", f"未找到「{kw}」。")
            return
        cur = ed.textCursor()
        cur.beginEditBlock()
        cur.select(QTextCursor.Document)
        cur.insertText(txt.replace(kw, rep))
        cur.endEditBlock()
        QMessageBox.information(self, "替换完成", f"已替换 {cnt} 处。")

    # ---------------------------------------------------------------- workspace serialization
    def export_scripts(self) -> list[dict]:
        out: list[dict] = []
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, SqlCodeEdit):
                out.append({"title": self.tabs.tabText(i), "text": w.toPlainText()})
        return out

    def load_scripts(self, scripts: list[dict]) -> None:
        if not scripts:
            return
        while self.tabs.count() > 0:
            w = self.tabs.widget(0)
            self.tabs.removeTab(0)
            if w:
                w.deleteLater()
        for item in scripts:
            self.add_script_tab(item.get("title") or "脚本", item.get("text") or "")
        self.tabs.setCurrentIndex(0)
