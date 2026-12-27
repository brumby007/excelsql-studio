# -*- coding: utf-8 -*-
"""Create the Windows 11 offline portable ZIP with Python zipfile.

Unlike PowerShell Compress-Archive, Python's zipfile sets the UTF-8 filename flag (bit 11)
for non-ASCII names such as `内网离线版_使用说明.txt`, so extraction works on any code page.

Usage: python build/make_zip.py <source_dir> <output_zip>
"""
from __future__ import annotations

import os
import sys
import zipfile


def make_zip(src_dir: str, out_zip: str) -> int:
    src_dir = os.path.abspath(src_dir)
    out_zip = os.path.abspath(out_zip)
    if not os.path.isdir(src_dir):
        raise SystemExit(f"source directory not found: {src_dir}")
    base = os.path.dirname(src_dir)
    if os.path.exists(out_zip):
        os.remove(out_zip)
    count = 0
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for dp, dns, fns in os.walk(src_dir):
            dns.sort()
            for fn in sorted(fns):
                full = os.path.join(dp, fn)
                arc = os.path.relpath(full, base).replace(os.sep, "/")
                z.write(full, arc)
                count += 1
    return count


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    n = make_zip(argv[1], argv[2])
    print(f"zipped {n} files -> {argv[2]} ({os.path.getsize(argv[2])} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
