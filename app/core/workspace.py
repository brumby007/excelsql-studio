"""Workspace (.esql) files: data sources, SQL tabs and comparison configs as JSON."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

VERSION = 1


@dataclass
class WorkspaceSource:
    path: str
    sheet: str
    name: str
    options: dict


@dataclass
class Workspace:
    sources: list[WorkspaceSource] = field(default_factory=list)
    scripts: list[dict] = field(default_factory=list)      # {"title":..., "text":...}
    compares: list[dict] = field(default_factory=list)     # CompareSpec.to_dict()
    mode: str = "oracle"

    def save(self, path: str) -> None:
        base = os.path.dirname(os.path.abspath(path))
        data = {
            "version": VERSION,
            "mode": self.mode,
            "sources": [{"path": s.path, "relpath": _rel(s.path, base), "sheet": s.sheet,
                         "name": s.name, "options": s.options} for s in self.sources],
            "scripts": self.scripts,
            "compares": self.compares,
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
        ws = cls(mode=data.get("mode", "oracle"), scripts=data.get("scripts", []),
                 compares=data.get("compares", []))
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
