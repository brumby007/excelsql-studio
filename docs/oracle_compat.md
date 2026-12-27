# ExcelSQL Studio —— Oracle SQL 兼容速查手册

ExcelSQL Studio 默认启用 **Oracle 兼容模式**，你平时在 PL/SQL Developer 或 Navicat for Oracle 中编写的比对、汇总、增删改语句可以直接运行。

---

## 1. 集合与多表连接（比对最常用）

| 功能 | Oracle 写法示例 |
|---|---|
| 差集 `MINUS` | `SELECT 客户号, 金额 FROM 表A MINUS SELECT 客户号, 金额 FROM 表B;` |
| 并集 `UNION` / `UNION ALL` | `SELECT 客户号, 金额 FROM 表A UNION ALL SELECT 客户号, 金额 FROM 表B;` |
| 交集 `INTERSECT` | `SELECT 客户号 FROM 表A INTERSECT SELECT 客户号 FROM 表B;` |
| ANSI 连接 | `LEFT JOIN`、`RIGHT JOIN`、`FULL OUTER JOIN`、`INNER JOIN`、`CROSS JOIN` |
| Oracle `(+)` 外连接 | `SELECT a.单号, b.金额 FROM 订单 a, 回款 b WHERE a.单号 = b.单号(+) AND b.有效(+) = 'Y';` |
| 多表求和比对 | `SELECT COALESCE(a.id, d.id), NVL(a.v,0)+NVL(b.v,0)+NVL(c.v,0) - NVL(d.v,0) 差异 FROM ...` |

---

## 2. 分组、去重、伪列与层级查询

| 功能 | Oracle 写法示例 |
|---|---|
| 去重 | `SELECT DISTINCT 部门, 岗位 FROM 员工;` |
| 分组汇总 | `SELECT 客户号, COUNT(*), SUM(金额) FROM 订单 GROUP BY 客户号 HAVING SUM(金额) > 1000;` |
| 小计/合计 | `GROUP BY ROLLUP(部门, 岗位)`、`GROUP BY CUBE(...)`、`GROUPING SETS(...)` |
| `DUAL` 虚拟表 | `SELECT SYSDATE, USER, 1 + 1 FROM DUAL;` |
| `ROWNUM` 限制与编号 | `SELECT * FROM 订单 WHERE ROWNUM <= 100;` / `SELECT ROWNUM rn, t.* FROM 订单 t;` |
| `FETCH FIRST` 分页 | `SELECT * FROM 订单 ORDER BY 金额 DESC FETCH FIRST 20 ROWS ONLY;` |
| `CONNECT BY LEVEL` 造数 | `SELECT LEVEL AS 序号 FROM DUAL CONNECT BY LEVEL <= 12;` |
| `CONNECT BY PRIOR` 树形层级 | `SELECT d.编号, d.上级编号, d.名称, LEVEL FROM 部门 d START WITH d.上级编号 IS NULL CONNECT BY NOCYCLE PRIOR d.编号 = d.上级编号;` |
| 行列转换 | `PIVOT (SUM(金额) FOR 季度 IN ('Q1' AS 一季度, 'Q2' AS 二季度))` / `UNPIVOT (...)` |

---

## 3. 空值与条件函数

| 函数 | 说明与示例 |
|---|---|
| `NVL(x, 默认值)` | `NVL(金额, 0)` |
| `NVL2(x, 非空值, 空值)` | `NVL2(回款日期, '已回款', '未回款')` |
| `DECODE(x, 值1, 结果1, ..., 默认)` | 支持 `NULL` 与 `NULL` 相等匹配：`DECODE(状态, '1', '正常', NULL, '未填', '其他')` |
| `COALESCE(a, b, c)` / `NULLIF(a, b)` | 标准空值处理 |
| `LNNVL(条件)` | 条件为 `FALSE` 或 `UNKNOWN(NULL)` 时返回 `TRUE` |
| `\|\|` 与 `CONCAT(a, b)` | 与 Oracle 一致：`NULL` 当空串拼接（`'A' \|\| NULL \|\| 'B'` 结果为 `'AB'`） |

---

## 4. 字符串与正则函数

| 函数 | 说明与示例 |
|---|---|
| `SUBSTR(s, pos[, len])` | 支持 `pos = 0`（按 1 处理）和负数倒数截取：`SUBSTR('ABCDEF', -3, 2)` → `'DE'` |
| `INSTR(s, sub[, pos[, occ]])` | 支持负数反向查找及第 N 次出现：`INSTR('a-b-c-d', '-', -1, 1)` → `6` |
| `LENGTH(s)` / `LENGTHB(s)` | 字符长度 / UTF-8 字节长度 |
| `LPAD(s, n[, pad])` / `RPAD(s, n[, pad])` | 左/右补齐（超长按 Oracle 规则截断为 `n`） |
| `TRIM` / `LTRIM(s[, 字符集])` / `RTRIM(s[, 字符集])` | 去首尾空格或指定字符集合：`LTRIM('000123', '0')` → `'123'` |
| `REPLACE(s, old[, new])` | 省略第 3 参数时删除子串 |
| `TRANSLATE(s, from, to)` | 按字符集逐一映射替换 |
| `UPPER` / `LOWER` / `INITCAP` / `REVERSE` | 大小写转换、单词首字母大写、反转 |
| `CHR(n)` / `ASCII(s)` | 字符与编码互转 |
| `REGEXP_LIKE(s, pat[, flags])` | 正则匹配（支持 `'i'` 忽略大小写、`'m'` 多行、`'n'` 点号匹配换行） |
| `REGEXP_SUBSTR(s, pat[, pos[, occ[, flags[, group]]]])` | 正则提取子串/捕获组 |
| `REGEXP_REPLACE` / `REGEXP_INSTR` / `REGEXP_COUNT` | 正则替换、定位、计数 |
| ` q'[...]' ` 引号字面量 | `SELECT q'[含'单引号'的文本]' FROM DUAL;` |

---

## 5. 数值、日期与类型转换函数

| 函数 | 说明与示例 |
|---|---|
| `ROUND(n[, d])` / `TRUNC(n[, d])` | 四舍五入 / 截断小数（支持负数位数如 `ROUND(1250, -2)`） |
| `CEIL` / `FLOOR` / `ABS` / `SIGN` | 向上/向下取整、绝对值、符号 |
| `MOD(a, b)` / `REMAINDER(a, b)` | 按 Oracle 规则处理除数为 0（`MOD(5, 0) = 5`）及负数符号 |
| `POWER(a, b)` / `SQRT(x)` / `EXP(x)` / `LN(x)` / `LOG(底数, 真数)` | 幂、开方、对数（注意 `LOG(10, 100) = 2`） |
| `BITAND(a, b)` / `WIDTH_BUCKET(x, min, max, n)` | 按位与 / 等宽分桶 |
| `GREATEST(a, b, ...)` / `LEAST(a, b, ...)` | 任一参数为 `NULL` 时按 Oracle 规则返回 `NULL` |
| `SYSDATE` / `SYSTIMESTAMP` | 当前本地时间 / 带时区时间戳 |
| `TO_CHAR(日期, 格式)` | 支持 `YYYY`、`Q`、`MM`、`DD`、`HH24`、`HH12`、`MI`、`SS`、`MON`、`DAY`、`DY`、`DDD`、`IW` 及 `"年"/"月"` 中文引号字面量 |
| `TO_CHAR(数值, 格式)` | 支持 `'FM999,999,990.00'`、`'0000'`、`'999990.00'` 等数字格式掩码 |
| `TO_DATE(字符串[, 格式])` / `TO_TIMESTAMP(...)` | 字符串转日期/时间（单参数自动识别常见日期格式） |
| `TO_NUMBER(字符串[, 格式])` | 自动去除千分位逗号 `,` 和货币符号 `¥/$` 转为 38 位精确数值，支持 `'999,990.00'` 等掩码 |
| `ADD_MONTHS(d, n)` | 月末对齐（如 1 月 31 日 + 1 月 = 2 月最后一天） |
| `MONTHS_BETWEEN(d1, d2)` | 相差月数（同日或同为月末返回精确整数，否则按 31 天折算小数） |
| `LAST_DAY(d)` / `NEXT_DAY(d, '星期一'/'MON')` | 当月最后一天 / 下一个指定星期几（支持中英文星期名） |
| `TRUNC(日期[, 'YYYY'\|'Q'\|'MM'\|'IW'\|'DD'\|'HH24'\|'MI'])` | 日期截断 |
| `ROUND(日期[, 'YYYY'\|'Q'\|'MM'\|'DD'\|'HH24'\|'MI'])` | 日期四舍五入 |
| `日期 + 天数` / `日期 - 天数` / `日期1 - 日期2` | 支持加减天数（含小数如 `+ 1/24` 加 1 小时）及两日期相减得相差天数 |

---

## 6. 聚合函数与分析（窗口）函数

- **聚合**：`COUNT`、`SUM`、`AVG`、`MIN`、`MAX`、`MEDIAN`、`STDDEV`、`VARIANCE`、`LISTAGG(col, ',') WITHIN GROUP (ORDER BY ...)`、`WM_CONCAT(col)`、`MAX/MIN(col) KEEP (DENSE_RANK FIRST/LAST ORDER BY ...)`
- **分析函数**：`ROW_NUMBER()`、`RANK()`、`DENSE_RANK()`、`LAG()`、`LEAD()`、`FIRST_VALUE()`、`LAST_VALUE()`、`NTILE()`、`RATIO_TO_REPORT(col) OVER (...)`、`CUME_DIST()`、`PERCENT_RANK()`、`SUM/AVG/COUNT(...) OVER (PARTITION BY ... ORDER BY ...)`

---

## 7. 增删改与建表语句（DML / DDL）

> 所有增删改默认只修改软件**内存中的表副本**，不会偷偷改动你的原 Excel 文件；表名旁会出现 `*` 标记，你可以随时右键选择 **「另存为新 Excel / CSV」**、**「写回原文件（自动备份）」** 或 **「撤销修改（重新加载）」**。

- `INSERT INTO 表A (列1, 列2) VALUES (...);` / `INSERT INTO 表A SELECT ...;`
- `UPDATE 表A SET 金额 = 金额 * 1.1 WHERE ...;`
- `DELETE FROM 表A WHERE ...;`
- `MERGE INTO 目标表 t USING 源表 s ON (t.单号 = s.单号) WHEN MATCHED THEN UPDATE SET ... WHEN NOT MATCHED THEN INSERT ...;`
- `CREATE [OR REPLACE] TABLE 差异结果 AS SELECT ...;` / `CREATE VIEW 视图名 AS SELECT ...;`（中间表与视图均随 `.esql` 工作区一并保存）
- `TRUNCATE TABLE` / `DROP TABLE` / `DROP VIEW` / `ALTER TABLE ... ADD / RENAME / DROP / MODIFY`

---

## 8. 已知差异与写回说明

1. **不支持 PL/SQL 存储过程块**（`DECLARE ... BEGIN ... END;`、游标循环、`DBMS_OUTPUT`），本工具面向纯 SQL 查询与数据处理。
2. **DBLink (`@dblink`) 与序列 (`seq.NEXTVAL`)**：无需使用，直接把多个 Excel 导入到左侧即可跨表关联。
3. **写回原文件样式规则**：
   - 10 万行及以内（以及多 Sheet / `.xlsm` 工作簿）采用原地写回：其他 Sheet、表头上方合并标题、列宽、表头样式、图表、批注与嵌入图片均完整保留；数据区按纯数据重写（数据区内原有的合并单元格会取消合并，数据行样式按首行样式统一应用）。
   - 单 Sheet `.xlsx` 超过 10 万行时，界面确认框会提示启用常量内存高速流式写回（保留表头上方文字与全部数据，单元格样式重置为标准表格格式）。
4. **DuckDB 原生模式**：工具栏可一键切换到 **DuckDB 原生模式**，直接使用 `SELECT * EXCLUDE(列)`、`GROUP BY ALL`、`QUALIFY` 等增强语法。
5. **`ROWNUM` 分页语义**：`WHERE ROWNUM <= N`、`ROWNUM < N`、`ROWNUM = 1` 与 Oracle 行为一致；`ROWNUM > N`、`ROWNUM = N`（N > 1）、`ROWNUM BETWEEN M AND N` 被实现为**伪分页扩展**（按行号跳过前 N 行 / 取第 N 行），便于直接写分页查询，这一点与 Oracle 原生“返回 0 行”的语义不同，从 Oracle 迁移的 SQL 请注意。
6. **无精度 `NUMBER` 的默认精度**：`CAST(x AS NUMBER)` / `NUMBER`（未写精度）默认映射为 `DECIMAL(38, 10)`，可精确保留 28 位整数与 10 位小数；超过 28 位的整数或超过 10 位的小数请显式写 `NUMBER(p, s)`。
7. **`TIMESTAMP '...'` 字面量**：小数秒可省略（`TIMESTAMP '2024-01-02 12:00:00'` 与 `TIMESTAMP '2024-01-02 12:00:00.5'` 均支持），`TO_DATE` / `TO_TIMESTAMP` 带格式掩码时同样兼容省略小数秒的输入；若输入非空且与格式完全不符（如 `TO_DATE('not_a_date', 'YYYY-MM-DD')`），会与 Oracle 一样报错提示，而不是静默返回 `NULL`（空串或 `NULL` 输入仍返回 `NULL`）；单参数写法同样严格，`TO_DATE('not_a_date')` / `TO_TIMESTAMP('not_a_date')` 也会报错而不是返回 `NULL`。仅在 `TO_CHAR` 格式化与隐式类型转换等内部解析场景保留宽容回退（无法识别时返回 `NULL`）。
8. **`DUAL` 写保护**：无论是否带引号或模式前缀（如 `"main"."DUAL"`、`main."DUAL"`），对内置 `DUAL` 表的 `CREATE / DROP / DELETE / TRUNCATE / INSERT / UPDATE / ALTER` 都会被拦截。
