"""Reproducible comparison: GSE website mapper (exact excerpt, run in Node) vs balance.parse_balance.

Usage (from streamlit_cloud/): python tests/fixtures/gse_display/compare.py [XML ...]
Without arguments, all fixture XML files in this directory are compared. Blocks are built as the
site's data hook does (useGseData-EDXHyi4_.js): key = trimmed BLOCK_AREA Name, value = sum of all
rows with EL=P and IN=MvAvr03m, entries = every TA row with trimmed B3.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET  # trusted, committed fixtures only

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
from balance import parse_balance  # noqa: E402

NODE = ("const l=require(process.argv[1]);let d='';process.stdin.on('data',c=>d+=c);"
        "process.stdin.on('end',()=>{process.stdout.write(JSON.stringify(JSON.parse(d).map(b=>l({blocks:b}))))});")
FIELDS = (("hydro", "hydro"), ("thermal", "thermal"), ("wind", "wind"), ("solar", "solar"),
          ("generation", "generation"), ("totalImport", "import_gse"), ("totalExport", "export_gse"),
          ("consumption", "consumption_gse"))


def site_blocks(payload: bytes) -> dict:
    out = {}
    for area in ET.fromstring(payload).iter("BLOCK_AREA"):
        rows = [dict(b2=(ta.get("B2") or "").strip(), b3=(ta.get("B3") or "").strip(), element=ta.get("EL") or "",
                     input=ta.get("IN") or "", value=float(ta.get("VALUE") or "0")) for ta in area.iter("TA")]
        name = (area.get("Name") or "").strip()
        out[name] = dict(name=name, entries=rows,
                         value=sum(r["value"] for r in rows if r["element"] == "P" and r["input"] == "MvAvr03m"))
    return out


def compare(paths: list[Path]) -> list[dict]:
    payloads = [p.read_bytes() for p in paths]
    site = json.loads(subprocess.run(["node", "-e", NODE, str(HERE / "mapper_excerpt.js")], check=True,
                                     input=json.dumps([site_blocks(b) for b in payloads]), capture_output=True,
                                     text=True).stdout)
    rows = []
    for path, payload, s in zip(paths, payloads, site, strict=True):
        _, ours = parse_balance(payload)
        diff = {theirs: abs(s[theirs] - getattr(ours, mine)) for theirs, mine in FIELDS}
        rows.append(dict(file=path.name, site=s, max_abs_diff=max(diff.values()), diff=diff))
    return rows


if __name__ == "__main__":
    files = [Path(a) for a in sys.argv[1:]] or sorted(HERE.glob("*.XML"))
    worst = 0.0
    for r in compare(files):
        s = r["site"]
        worst = max(worst, r["max_abs_diff"])
        print(f"{r['file']}: site import {s['totalImport']:.2f} export {s['totalExport']:.2f} "
              f"consumption {s['consumption']:.2f} | max |diff| {r['max_abs_diff']:.2e} MW")
    sys.exit(0 if worst <= 0.01 else 1)
