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
   - 自动分成 **「值不一致（标红并计算差值） / 仅左表有 / 仅右表有 / 完全一致」**，支持数值容差（任意精度十进制整数运算，不受 38 位或浮点精度限制）、`NULL` 按 `0` 比对，一键导出多页彩色标注 Excel 比对报告。
4. **安全的增删改 + 双保存方式**：
   - 支持 `INSERT`、`UPDATE`、`DELETE`、`MERGE INTO`、`TRUNCATE TABLE`、`CREATE [OR REPLACE] TABLE ... AS SELECT`、`CREATE VIEW`；
   - 所有修改默认仅作用于**内存副本**（表名显示 `*`，工作区 `.esql` 支持一并持久化中间表、视图定义与未写回快照），绝不静默篡改原文件；
   - 保存时同时提供 **「另存为新 Excel / CSV 文件」**（CSV 导出/另存为默认开启 `= + - @` 防公式注入转义，可在界面随时开关）和 **「写回原文件」**：
     - 写回前自动生成毫秒级不重名备份；
     - 10 万行及以内（以及所有多 Sheet / `.xlsm` 工作簿）采用 `openpyxl` + `Pillow` 原地写回，完整保留工作簿其他 Sheet、表头上方合并标题区、列宽、表头样式、批注、图表及嵌入图片；目标数据区按计算后的纯数据值重写（数据区内原有的合并单元格会取消合并，数据行样式按首行数据样式统一应用）；
     - 单 Sheet `.xlsx` 且超过 10 万行时，写回前会弹出明确提示并启用常量内存高速流式写回（保留表头上方文字与全部数据，样式重置为标准表格格式）；
     - CSV 写回自动沿用原文件编码、分隔符与前导说明行。
5. **字段类型一键转换**：
   - 左侧字段右键「🔢 更改字段类型」即可把 Excel 中以文本存储的数字 / 日期列改为 **文本、整数、数值（精确小数）、数值（浮点）、日期、时间、布尔**，`SELECT SUM(xxx)` 不再因文本列报“绑定错误”；
   - 文本转数值自动清洗全角数字、符合分组规则的千分位逗号/空格，以及仅位于首尾的 `¥/￥/$/元/圆` 符号（`1元2`、`1$2` 这类夹在数字中间的脏值不会被拼接成数字，而是按无法转换置 `NULL` 并提示）；科学计数法小数按精确位数定标（超过 18 位自动回退浮点）；浮点列转整数/布尔会提示四舍五入或“非零为真”规则；转换前预览可转换行数、无法转换的行数与样例（带前导 0 的编码会提醒前导 0 将丢失）；
   - 类型设置随表记住：重新加载原文件、重新配置读取选项、保存并重开 `.esql` 工作区均保留；写回原文件后单元格即写为数值；
   - 表右键「🧩 字段类型管理」可一次修改多列并实时预览，中间表同样适用；视图列不提供改类型入口（视图会随源表列类型自动更新）。
6. **耗时操作全程进度条 + 可取消**：
   - 导入 Excel / CSV（读取、解析、逐列推断类型、写入 DuckDB）、导入预览、重新加载 / 重新配置数据源、打开与保存 `.esql` 工作区、写回原文件（含自动备份）、另存为新文件、导出查询结果与彩色比对报告、字段类型转换与批量修改、比对向导执行、创建中间表等耗时操作，均显示模态进度窗口：**当前步骤文字（如“正在写入 DuckDB 表「T」（128,430 行 × 9 列）…”）+ 进度条 + 百分比 + 已耗时**；
   - 后台线程执行，界面不冻结；带「取消」按钮（也可按 `Esc` 或关闭窗口取消），在安全检查点中断：尚未写入 DuckDB 前取消不会留下半张表；重新加载 / 重新导入先在暂存表中完成全部字段类型重放，最后一次校验通过后才原子替换正式表，取消时原表数据、列类型与类型记忆保持不变；Excel 导出同样先写同目录临时文件再原子替换，取消或出错只清理临时文件，绝不删除或破坏已有目标文件；取消打开 `.esql` 工作区不会把不完整的当前内容绑定到原工作区文件（保存时会要求另存为）；所有跑 DuckDB 查询的后台任务都接入查询中断，取消可立即生效；120ms 内完成的轻量操作不弹窗，避免闪烁；
   - 编辑器按 `F8` 执行 SQL 时，状态栏同样显示忙碌进度条与已耗时。
7. **百万行级性能**：
   - `python-calamine`（Rust）高速读取 Excel（默认保留所有带表头文字的列并自动忽略表头右侧无名残留格与数据区全空行；若老台账在表头行右侧隔着空列写有游离说明文字且整列无数据，可在导入选项中取消勾选「保留隔空列的命名空列」自动清理）+ Parquet 本地指纹缓存（未改动文件二次秒开）；
   - `DuckDB` 多线程列式向量化引擎 + `PyArrow` 零拷贝虚拟滚动表格模型。

---

## 目录结构

```text
excelsql-studio/
├── main.py                      # 程序入口（Win11 High-DPI 适配）
├── app/
│   ├── core/
│   │   ├── engine.py            # DuckDB 内存库、数据源注册、写回与备份
│   │   ├── loader.py            # calamine + CSV 读取、精确 DECIMAL 推断、Parquet 缓存
│   │   ├── coltypes.py          # 字段类型转换 SQL（文本→数值/日期/布尔，自动清洗与安全 TRY_CAST）
│   │   ├── progress.py          # 核心层进度/取消协议（Progress 回调、切片映射、OperationCancelled）
│   │   ├── compare.py           # FULL OUTER JOIN 可视化比对引擎
│   │   ├── exporter.py          # 常量内存高速导出、差异标色与多 Sheet 原位写回
│   │   ├── workspace.py         # .esql 工作区文件（支持相对路径便携移动、中间表与视图持久化）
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
│       ├── column_type_dialog.py# 字段类型管理对话框（批量改列类型、示例值与转换预览）
│       ├── progress_dialog.py   # 模态进度对话框（步骤/进度条/百分比/已耗时/取消）与后台任务运行器 run_task
│       └── theme.py             # Windows 11 原生样式与明暗主题配色
├── docs/
│   └── oracle_compat.md         # Oracle SQL 兼容语法与函数速查手册
├── build/
│   ├── assemble_win11_offline.py# Win11 离线绿色免安装版打包与 PE DLL 依赖校验脚本
│   ├── launcher_win32.c         # 原生 Win32 Unicode 无黑框启动器源码
│   └── pyinstaller_win11.spec   # Win11 离线绿色版 PyInstaller 打包配置（内置 openpyxl + Pillow）
└── tests/
    ├── test_dialect.py          # Oracle 语法与函数单元测试
    ├── test_engine_and_ui.py    # Excel 读写、写回备份、比对、10万行性能与无头 UI 集成测试
    ├── test_qa_regressions.py   # 第一轮独立测试报告回归用例套件
    ├── test_qa_round2.py        # 第二轮复测报告（R1-R9 / L4）回归用例套件
    ├── test_qa_round3.py        # 第三轮复测报告（4.1-4.6 边界与保护）回归用例套件
    ├── test_qa_round4.py        # 第四轮复测报告（模板命名空列、main.视图、CTE遮蔽与LF转义）回归套件
    ├── test_qa_round5.py        # 第五轮复测报告（DROP 依赖视图告警、命名空列开关与文案空格）回归套件
    ├── test_qa_round6.py        # 第六轮复测报告（替换式改表视图失效告警、UI 重载/重配置弹窗）回归套件
    ├── test_qa_round7.py        # 第七轮独立测试报告（DUAL 保护、比对精度、工作区原子加载等 D-01~D-13）回归套件
    ├── test_qa_round8.py        # 第八轮复测报告（混合数值/文本比对精度 N-01、日期解析报错 N-02）回归套件
    ├── test_qa_round9.py        # 第九轮复测报告（科学计数法文本精确展开 R-01、宽 DECIMAL 容差精确比较 R-02、单参数日期解析报错）回归套件
    ├── test_qa_round10.py       # 第十轮复测报告（异号超大数容差比较防溢出 S-01、辅助列名冲突隔离 S-02、超界科学计数法下溢 S-03）回归套件
    ├── test_qa_round11.py       # 第十一轮复测报告（超 38 位缩放精确比较 T-01、异号 38 位大数容差阈值 T-02）回归套件
    ├── test_qa_round12.py       # v1.0.12 新功能测试报告（CT-01~CT-08：游标残留、批量警告、脏值清洗、科学计数法定标、舍入提示、视图检测/屏蔽、重放提示）回归套件
    ├── test_progress.py         # 进度条与取消（读取/写库/转换/写回/导出/比对进度事件、安全取消、进度对话框与后台任务、主窗口集成）测试
    └── test_column_types.py     # 字段类型修改功能（文本转数值/日期/布尔、清洗与失败提示、重载/工作区保留、UI）测试
```

---

## 开源许可 (License)

本项目基于 [Apache License 2.0](LICENSE) 开源发布。
