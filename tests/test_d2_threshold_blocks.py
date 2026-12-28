"""CA limits from an 'Inputs (Thresholds)' sheet with a Flexible and a Rigid block (the Rigid rows are often hidden)."""
import json
import subprocess
import sys
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
BRONZE = """
import json, sys
sys.path.insert(0, sys.argv[1])
from nsv.excel import ExcelWorkbook
wb = ExcelWorkbook("d2.xlsx", open(sys.argv[2], "rb").read())
n = wb.sheet_names[0]
json.dump({"hidden_rows": wb.hidden_rows(n), "cells": wb.read_cells(n)}, open(sys.argv[3], "w"))
"""
SILVER = """
import json, sys, types
import pandas as pd
sys.path.insert(0, sys.argv[1])
from common import project as P
prj = types.SimpleNamespace(d_dirs={"d2": sys.argv[2]}, d4_pavement=pd.DataFrame({"pavement_type": json.loads(sys.argv[3])}))
out = P.read_inputs_thresholds(prj)[0]
print("RESULT" + json.dumps({f"{s} {d}": v["value"] for (s, d), v in out.items()}))
"""
FLEX = {"ca roughness": 2000, "ca rutting": 5, "ca cracking": 5}
RIGID = {"ca roughness": 3000, "ca rutting": 10, "ca cracking": 0.5}
IRC = {"irc roughness": 2400, "irc rutting": 10, "irc cracking": 10}


def block(ws, top, title, name, values):
    ws.cell(top, 1, title), ws.cell(top, 3, "Current Cycle"), ws.cell(top, 6, "Previous Cycle")
    for c, v in enumerate([name, "Unit", "Reporting Interval (m)"] * 2, 3):
        ws.cell(top + 1, c, v)
    for i, (d, v, u) in enumerate(zip(["Roughness", "Rutting", "Cracking"], values, ["mm/km", "mm", "%"]), top + 2):
        for c, x in zip((1, 2, 3, 4, 5, 7), (d, ">", v, u, 100, u)):
            ws.cell(i, c, x)


def limits(tmp_path, hide=(), pavement=("Asphalt",), flexible=(2000, 5, 5), old_bronze=False):
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "Inputs (Thresholds)"
    block(ws, 5, "FLEXIBLE PAVEMENT", "Contract Agreement", flexible)          # rows 5-9
    block(ws, 11, "RIGID PAVEMENT", "Contract Agreement", (3000, 10, 0.5))     # rows 11-15
    block(ws, 17, None, "IRC", (2400, 10, 10))
    for r in hide:
        ws.row_dimensions[r].hidden = True
    book.save(tmp_path / "d2.xlsx")
    (tmp_path / "meta").mkdir()
    path = tmp_path / "meta/d2_comparison_inputs_thresholds_cells.json"
    subprocess.run([sys.executable, "-c", BRONZE, str(ROOT / "bronze"), str(tmp_path / "d2.xlsx"), str(path)], check=True,
                   cwd=ROOT / "bronze")
    if old_bronze:
        data = json.loads(path.read_text())
        del data["hidden_rows"]
        path.write_text(json.dumps(data))
    out = subprocess.run([sys.executable, "-c", SILVER, str(ROOT / "silver"), str(tmp_path), json.dumps(pavement)],
                         capture_output=True, text=True, encoding="utf-8", cwd=ROOT / "silver")
    assert "RESULT" in out.stdout, out.stdout + out.stderr
    log, result = out.stdout.split("RESULT")
    return json.loads(result), log


@pytest.mark.parametrize("hide, pavement, ca", [
    (range(11, 16), ["Asphalt"], FLEX),                          # the sheet of N/02004/15002/AP
    (range(5, 10), ["Cement Concrete"], RIGID),
    (range(11, 16), ["Asphalt", "Cement Concrete"], FLEX),       # what the vendor shows wins
    ((), ["Asphalt"], FLEX),                                     # both shown: the block of the road's pavement
    ((), ["Cement Concrete"], RIGID)])
def test_ca_limits(tmp_path, hide, pavement, ca):
    got, log = limits(tmp_path, hide, pavement)
    assert got == {**ca, **IRC} and "WARNING" not in log


def test_bronze_without_hidden_rows_uses_the_pavement(tmp_path):
    got, log = limits(tmp_path, range(11, 16), ["Asphalt"], old_bronze=True)
    assert got == {**FLEX, **IRC} and "WARNING" not in log


def test_blank_visible_limit_is_not_filled_from_the_hidden_block(tmp_path):
    got, _ = limits(tmp_path, range(11, 16), flexible=(2000, None, 5))
    assert got == {"ca roughness": 2000, "ca cracking": 5, **IRC}


def test_mixed_road_with_both_blocks_shown_warns(tmp_path):
    got, log = limits(tmp_path, pavement=["Asphalt", "Cement Concrete"])
    assert got == {**RIGID, **IRC} and log.count("WARNING") == 3
