"""Bronze reads the visible sheets only: a hidden 'Rigid - ...' sheet never replaces or joins the visible 'Flexible - ...'."""
import json
import subprocess
import sys
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
RESOLVE = """
import io, json, sys
sys.path.insert(0, sys.argv[1])
from deliverables.d2 import WORKBOOKS
from nsv.excel import ExcelWorkbook
from nsv.pipeline import _resolve_sheets
entry = {"sheets": {}}
wb = ExcelWorkbook("D2 Comparison File.xlsx", open(sys.argv[2], "rb").read())
to_read, extras = _resolve_sheets(wb, "comparison", WORKBOOKS["comparison"]["sheets"], entry)
print("RESULT" + json.dumps({"read": {k: n for k, _, n in to_read}, "extras": extras,
                             "hidden": entry.get("hidden_sheets_not_read", [])}))
"""
D2 = ["Inputs (Thresholds)", "Comparison as per CA", "Comparison as per IRC"]


def resolve(tmp_path, sheets):
    """sheets: {name: 'visible' / 'hidden' / 'veryHidden'}. In its own process: bronze and silver share module names."""
    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, state in sheets.items():
        ws = book.create_sheet(name)
        ws["A1"], ws.sheet_state = name, state
    path = tmp_path / "d2.xlsx"
    book.save(path)
    out = subprocess.run([sys.executable, "-c", RESOLVE, str(ROOT / "bronze"), str(path)], cwd=ROOT / "bronze",
                         capture_output=True, text=True)
    line = [x for x in out.stdout.splitlines() if x.startswith("RESULT")]
    assert line, out.stdout + out.stderr
    return json.loads(line[0][6:])


@pytest.mark.parametrize("state", ["hidden", "veryHidden"])
@pytest.mark.parametrize("shown, not_shown", [("Flexible", "Rigid"), ("Rigid", "Flexible")])
def test_only_the_visible_pavement_is_read(tmp_path, state, shown, not_shown):
    r = resolve(tmp_path, {**{f"{not_shown} - {n}": state for n in D2}, **{f"{shown} - {n}": "visible" for n in D2}})
    assert r["read"] == {"inputs_thresholds": f"{shown} - Inputs (Thresholds)",
                         "comparison_ca": f"{shown} - Comparison as per CA",
                         "comparison_irc": f"{shown} - Comparison as per IRC"}
    assert sorted(r["hidden"]) == sorted(f"{not_shown} - {n}" for n in D2) and r["extras"] == []


def test_both_visible_is_unchanged(tmp_path):
    r = resolve(tmp_path, {f"{p} - {n}": "visible" for p in ("Rigid", "Flexible") for n in D2})
    assert len(r["read"]) == 6 and r["hidden"] == []


def test_hidden_sheet_used_when_nothing_visible_matches(tmp_path):
    r = resolve(tmp_path, {"Inputs (Thresholds)": "hidden", "Comparison as per CA": "visible", "Lists": "hidden"})
    assert r["read"] == {"inputs_thresholds": "Inputs (Thresholds)", "comparison_ca": "Comparison as per CA"}
    assert r["hidden"] == ["Lists"]


def test_hidden_ca_sheet_never_becomes_the_irc_sheet(tmp_path):
    r = resolve(tmp_path, {"Flexible - Comparison as per CA": "visible", "Rigid - Comparison as per CA": "hidden"})
    assert r["read"] == {"comparison_ca": "Flexible - Comparison as per CA"}
