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
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        base = os.path.dirname(os.path.abspath(path))
        ws = cls(
            mode=data.get("mode", "oracle"),
            scripts=data.get("scripts", []),
            compares=data.get("compares", []),
            derived_tables=data.get("derived_tables", []),
            dirty_overrides=data.get("dirty_overrides", {}),
            views=data.get("views", []),
        )
        for s in data.get("sources", []):
            p = s.get("path", "")
            if not os.path.exists(p) and s.get("relpath"):
                cand = os.path.normpath(os.path.join(base, s["relpath"]))
                if os.path.exists(cand):
                    p = cand
            ws.sources.append(WorkspaceSource(p, s.get("sheet", ""), s.get("name", ""), s.get("options", {})))
        return ws


def _rel(path: str, base: str) -> str:
    try:
        return os.path.relpath(path, base)
    except ValueError:  # different drive on Windows
        return ""
