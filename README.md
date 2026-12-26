# ExcelSQL Studio

**ExcelSQL Studio** 是一款专为 **Windows 11 内网离线环境** 设计的桌面级多 Excel 表 SQL 比对与增删改查工具。无需安装任何数据库，无需转换 CSV，导入 Excel 即可直接当作数据库表使用 **Oracle 风格 SQL** 高速查询、核对差异、增删改并导出报告。

---

## 核心特性

1. **全程离线、绿色免安装**：所有运行时（64 位 Python 3.12、DuckDB 列式数据库、Calamine Excel 引擎、PyArrow、PySide6 界面库及 VC++ 运行库）均已打包进 Release 附件 `ExcelSQL_Studio_Win11_x64_Offline_Portable.zip`，拷贝至内网电脑解压后双击 **`ExcelSQL_Studio.exe`** 即开即用。
2. **深度兼容 Oracle SQL 写法**：
   - 集合与连接：`MINUS`、`UNION` / `UNION ALL`、`INTERSECT`、`LEFT / RIGHT / FULL / INNER / CROSS JOIN`、Oracle 传统 `(+)` 外连接
   - 分组与层级：`GROUP BY`（含 `ROLLUP` / `CUBE` / `GROUPING SETS`）、`HAVING`、`DISTINCT`、`ROWNUM`、`DUAL`、`CONNECT BY LEVEL <= n`、`START WITH ... CONNECT BY [NOCYCLE] PRIOR`（支持环路 `ORA-01436` 检测）、`PIVOT / UNPIVOT`
   - 常用函数：`NVL`、`NVL2`、`DECODE`（含 `NULL = NULL` 及 `''` 空串视同 `NULL` 语义）、`LNNVL`、`||` 空值安全拼接、`SUBSTR`（含 0 按 1 与倒数截取）、`INSTR`（含反向及第 N 次出现）、`LPAD/RPAD`、`TRIM/LTRIM/RTRIM`、`REPLACE`、`TRANSLATE`、`INITCAP`、`REGEXP_LIKE / SUBSTR / INSTR / REPLACE / COUNT`（支持第 N 次匹配替换与定位）、`TO_CHAR`（日期双引号中文掩码、季度 `Q` 与数字掩码）、`TO_DATE`、`TO_TIMESTAMP`、`TO_NUMBER`（38 位精确 `DECIMAL` 与格式掩码）、`SYSDATE`、`ADD_MONTHS`、`MONTHS_BETWEEN`、`LAST_DAY`、`NEXT_DAY`（支持中文星期）、`TRUNC`、`ROUND`、`MOD`、`REMAINDER`、`LOG`、`BITAND`、`GREATEST/LEAST`、`LISTAGG`、`WM_CONCAT`、`KEEP (DENSE_RANK FIRST/LAST)`、`RATIO_TO_REPORT` 及全部窗口函数
   - 完整参考手册见 [`docs/oracle_compat.md`](docs/oracle_compat.md)（软件内按 `F1` 可随时查阅）。
3. **可视化数据比对向导（免写 SQL）**：
   - 左右两侧既可直接选表，也可输入自定义汇总 SQL（如 `A+B+C 某列相加` 或 `A表 GROUP BY 汇总`）与目标表比对；
   - 自动分成 **「值不一致（标红并计算差值） / 仅左表有 / 仅右表有 / 完全一致」**，支持数值容差、`NULL` 按 `0` 比对，一键导出多页彩色标注 Excel 比对报告。
4. **安全的增删改 + 双保存方式**：
   - 支持 `INSERT`、`UPDATE`、`DELETE`、`MERGE INTO`、`CREATE TABLE ... AS SELECT`；
   - 所有修改默认仅作用于**内存副本**（表名显示 `*`），绝不静默篡改原文件；
   - 保存时同时提供 **「另存为新 Excel / CSV 文件」** 和 **「写回原文件」**（写回前自动生成毫秒级不重名备份；完整保留工作簿其他 Sheet、表头上方合并标题区与列宽/表头样式，CSV 写回自动沿用原文件编码、分隔符与前导说明行；目标数据区以计算后的纯数据值写回）。
5. **百万行级性能**：
   - `python-calamine`（Rust）高速读取 Excel + Parquet 本地指纹缓存（未改动文件二次秒开）；
   - `DuckDB` 多线程列式向量化引擎 + `PyArrow` 零拷贝虚拟滚动表格模型。

---

## 目录结构

```text
excelsql/
├── main.py                      # 程序入口（Win11 High-DPI 适配）
├── app/
│   ├── core/
│   │   ├── engine.py            # DuckDB 内存库、数据源注册、写回与备份
│   │   ├── loader.py            # calamine + CSV 读取、精确 DECIMAL 推断、Parquet 缓存
│   │   ├── compare.py           # FULL OUTER JOIN 可视化比对引擎
│   │   ├── exporter.py          # 常量内存高速导出、差异标色与多 Sheet 原位写回
│   │   ├── workspace.py         # .esql 工作区文件（支持相对路径便携移动）
│   │   └── dialect/
│   │       ├── transpiler.py    # Oracle → DuckDB AST 语法转换器
│   │       └── oracle_funcs.py  # Oracle 兼容宏函数库与格式掩码转换
│   └── ui/
│       ├── main_window.py       # 主窗口、异步执行线程与内置四表对账演示
│       ├── source_panel.py      # 左侧数据源树、拖拽导入、写回与另存为菜单
│       ├── sql_editor.py        # 多标签 Oracle SQL 编辑器、语法高亮、表.列自动补全与比对模板
│       ├── result_view.py       # Arrow 虚拟滚动表格、即时筛选排序、框选自动求和
│       ├── compare_wizard.py    # 可视化数据比对向导
│       ├── import_dialog.py     # 多 Sheet 选择、类型策略（自动/全文本保前导0）与实时预览
│       └── theme.py             # Windows 11 原生样式与明暗主题配色
├── docs/
│   └── oracle_compat.md         # Oracle SQL 兼容语法与函数速查手册
├── build/
│   ├── assemble_win11_offline.py# Win11 离线绿色免安装版打包与 PE DLL 依赖校验脚本
│   ├── launcher_win32.c         # 原生 Win32 Unicode 无黑框启动器源码
│   └── pyinstaller_win11.spec   # 可选的 PyInstaller 打包配置
└── tests/
    ├── test_dialect.py          # Oracle 语法与函数单元测试
    └── test_engine_and_ui.py    # Excel 读写、写回备份、比对、10万行性能与无头 UI 集成测试
```

---

## 开源许可 (License)

本项目基于 [Apache License 2.0](LICENSE) 开源发布。
