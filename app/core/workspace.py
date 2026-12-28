"""Workspace (.esql) files: data sources, derived tables, dirty in-memory snapshots, SQL tabs & comparison configs."""
from __future__ import annotations

import base64
import io
import json
import os
from dataclasses import dataclass, field

import pyarrow as pa
import pyarrow.parquet as pq

VERSION = 2


def encode_arrow_table(tbl: pa.Table) -> str:
    """Serialize an Arrow Table into compact ZSTD Parquet base64 for single-file .esql storage."""
    buf = io.BytesIO()
    pq.write_table(tbl, buf, compression="zstd")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def decode_arrow_table(b64: str) -> pa.Table:
    raw = base64.b64decode(b64.encode("ascii"))
    return pq.read_table(io.BytesIO(raw))


@dataclass
class WorkspaceSource:
    path: str
    sheet: str
    name: str
    options: dict
    col_overrides: dict[str, str] = field(default_factory=dict)  # {COLUMN_UPPER: target kind}


@dataclass
class Workspace:
    sources: list[WorkspaceSource] = field(default_factory=list)
    scripts: list[dict] = field(default_factory=list)          # {"title":..., "text":...}
    compares: list[dict] = field(default_factory=list)         # CompareSpec.to_dict()
    mode: str = "oracle"
    derived_tables: list[dict] = field(default_factory=list)   # [{"name": str, "parquet_b64": str}]
    dirty_overrides: dict[str, str] = field(default_factory=dict)  # {source_table_name: parquet_b64}
    views: list[dict] = field(default_factory=list)            # [{"name": str, "sql": str}]

    def save(self, path: str) -> None:
        base = os.path.dirname(os.path.abspath(path))
        data = {
            "version": VERSION,
            "mode": self.mode,
            "sources": [
                {
                    "path": s.path,
                    "relpath": _rel(s.path, base),
                    "sheet": s.sheet,
                    "name": s.name,
                    "options": s.options,
                    "col_overrides": s.col_overrides,
                }
                for s in self.sources
            ],
            "scripts": self.scripts,
            "compares": self.compares,
            "derived_tables": self.derived_tables,
            "dirty_overrides": self.dirty_overrides,
            "views": self.views,
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str) -> "Workspace":
        """Parse and fully validate a workspace file before the caller mutates any UI/engine state."""
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"无法读取工作区文件：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("工作区文件格式无效：顶层必须是 JSON 对象")
        version = data.get("version", 1)
        if isinstance(version, bool) or not isinstance(version, int) or version > VERSION:
            raise ValueError(f"工作区文件格式无效：不支持的文件版本 {version!r}")
        mode = data.get("mode", "oracle")
        if mode not in ("oracle", "duckdb"):
            raise ValueError("工作区文件格式无效：mode 字段必须为 oracle 或 duckdb")
        scripts = data.get("scripts", [])
        if not isinstance(scripts, list) or not all(isinstance(x, dict) for x in scripts):
            raise ValueError("工作区文件格式无效：scripts 字段必须为对象数组")
        compares = data.get("compares", [])
        if not isinstance(compares, list) or not all(isinstance(x, dict) for x in compares):
            raise ValueError("工作区文件格式无效：compares 字段必须为对象数组")
        derived_tables = data.get("derived_tables", [])
        if not isinstance(derived_tables, list) or not all(isinstance(x, dict) for x in derived_tables):
            raise ValueError("工作区文件格式无效：derived_tables 字段必须为对象数组")
        dirty_overrides = data.get("dirty_overrides", {})
        if not isinstance(dirty_overrides, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in dirty_overrides.items()
        ):
            raise ValueError("工作区文件格式无效：dirty_overrides 字段必须为字符串映射")
        views = data.get("views", [])
        if not isinstance(views, list) or not all(
            isinstance(x, dict) and isinstance(x.get("name"), str) and isinstance(x.get("sql"), str)
            for x in views
        ):
            raise ValueError("工作区文件格式无效：views 字段中的每一项都必须包含 name 与 sql 文本")
        raw_sources = data.get("sources", [])
        if not isinstance(raw_sources, list) or not all(
            isinstance(s, dict)
            and isinstance(s.get("path", ""), str)
            and isinstance(s.get("sheet", ""), str)
            and isinstance(s.get("name", ""), str)
            and isinstance(s.get("options", {}), dict)
            and isinstance(s.get("col_overrides", {}), dict)
            and all(
                isinstance(k, str) and isinstance(v, str)
                for k, v in s.get("col_overrides", {}).items()
            )
            for s in raw_sources
        ):
            raise ValueError("工作区文件格式无效：sources 字段格式不正确")

        base = os.path.dirname(os.path.abspath(path))
        ws = cls(
            mode=mode,
            scripts=scripts,
            compares=compares,
            derived_tables=derived_tables,
            dirty_overrides=dirty_overrides,
            views=views,
        )
        for s in raw_sources:
            p = s.get("path", "")
            if not os.path.exists(p) and s.get("relpath"):
                cand = os.path.normpath(os.path.join(base, s["relpath"]))
                if os.path.exists(cand):
                    p = cand
            ws.sources.append(
                WorkspaceSource(
                    p,
                    s.get("sheet", ""),
                    s.get("name", ""),
                    s.get("options", {}),
                    dict(s.get("col_overrides", {})),
                )
            )
        return ws


def _rel(path: str, base: str) -> str:
    try:
        return os.path.relpath(path, base)
    except ValueError:  # different drive on Windows
        return ""
