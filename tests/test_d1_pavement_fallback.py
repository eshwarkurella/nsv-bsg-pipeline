"""D4 without any pavement type: the D1 PavementType sheet is used (N/04029/07003/KA). D4 always wins when it has one."""
import json
import subprocess
import sys
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
HEAD = ["NHNumber", "SectionCode", "StartChainage", "EndChainage", "Direction", "PavementType", "SurveyDate"]
CC, AS = "Cement Concrete", "Asphalt"
KA = [(266000, 266590, "Increasing", CC), (266590, 266650, "Increasing", AS), (266650, 266800, "Increasing", CC),
      (266800, 267000, "Increasing", None), (267000, 267200, "Increasing", None), (267200, 268000, "Increasing", CC),
      (268000, 267200, "Decreasing", CC), (267200, 266800, "Decreasing", None), (266800, 266550, "Decreasing", CC),
      (266550, 266480, "Decreasing", AS), (266480, 266000, "Decreasing", CC)]             # rows of the real sheet


def python(folder, code, *args):
    """Bronze and silver have modules of the same name: each in its own process."""
    r = subprocess.run([sys.executable, "-c", code, *map(str, args)], cwd=ROOT / folder, capture_output=True, text=True,
                       encoding="utf-8")
    assert r.returncode == 0, r.stderr
    line = [x for x in r.stdout.splitlines() if x.startswith("RESULT")]
    return json.loads(line[0][6:]), r.stdout + r.stderr


BRONZE = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
import run_download, settings
from deliverables.d4 import save_d1_pavement
from nsv.survey import Survey
root, saved = Path(sys.argv[1]), []
settings.INPUT = run_download.DownloadStorage(root, run_download.find_deliverables(root, ["N/04029/07003/KA"])[0])
save_d1_pavement(SimpleNamespace(survey=Survey("D", "2", "1", "N-04029-07003-KA"), save_table=lambda df, *p: saved.append(("_".join(p), df))))
print("RESULT" + json.dumps([[n, json.loads(df.to_json(orient="records"))] for n, df in saved]))
"""


def vendor(tmp_path, sheet="PavementType", content=None):
    d = tmp_path / "Zone D/Phase 2/Cycle 1/N-04029-07003-KA/deliverable/Deliverable 1 - RAMS Data"
    d.mkdir(parents=True)
    if content is not None:
        (d / "RIS_DataTemplate.xlsx").write_bytes(content)
        return tmp_path
    wb = openpyxl.Workbook()
    wb.active.title = "Table List"
    ws = wb.create_sheet(sheet)
    ws.append(HEAD)
    for s, e, side, kind in KA:
        ws.append(["NH0075", "ADD-BAN", s, e, side, kind, None])
    wb.save(d / "RIS_DataTemplate.xlsx")
    return tmp_path


def test_bronze_saves_the_d1_sheet(tmp_path):
    (saved,), _ = python("bronze", BRONZE, vendor(tmp_path))
    assert saved[0] == "d1_pavement_type" and len(saved[1]) == len(KA)
    assert [(int(float(r["StartChainage"])), int(float(r["EndChainage"])), r["Direction"], r["PavementType"]) for r in saved[1]] == KA


@pytest.mark.parametrize("bad", [{"sheet": "Other"}, {"content": b"not an excel file"}])
def test_bronze_goes_on_without_a_usable_d1(tmp_path, bad):
    assert python("bronze", BRONZE, vendor(tmp_path, **bad))[0] == []


SILVER = """
import json, sys
from common.project import Project
prj = Project(sys.argv[1])
prj.__dict__.update(master_project={}, nh_number=("NH-75", "D4"))
p = prj.d4_pavement
types = [] if p.empty else prj.road.lookup([266580, 266600, 266810, 267190, 266500, 266600], ["L1"] * 4 + ["R1"] * 2)["pavement_type"].tolist()
print("RESULT" + json.dumps([len(p), types]))
"""


def silver(tmp_path, d4_type=None, d1=True):
    d = tmp_path / "Zone=D/Phase=2/Cycle=1/UPC=N_04029_07003_KA/d4"
    d.mkdir(parents=True)
    start = list(range(266000, 268000, 10))
    pd.DataFrame({"Chainage | Start": start, "Flexible/Rigid (LHS)": d4_type, "Flexible/Rigid (RHS)": d4_type}).to_csv(
        d / "d4_defect_report_data_sheet.csv", index=False)
    if d1:
        pd.DataFrame(KA, columns=["StartChainage", "EndChainage", "Direction", "PavementType"]).to_csv(
            d / "d4_d1_pavement_type.csv", index=False)
    return python("silver", SILVER, d.parent)


def test_silver_uses_d1_when_d4_has_none(tmp_path):
    (n, types), log = silver(tmp_path)
    assert n == 320 and types == [CC, AS, CC, CC, AS, CC]          # the two sides differ; the gap takes the nearest type
    assert "D4 has no pavement type -> D1 PavementType used" in log and "0.4 km of the D4 chainages (Increasing)" in log


def test_d4_wins_when_it_has_a_type(tmp_path):
    (n, types), log = silver(tmp_path, d4_type="Flexible")
    assert n == 400 and set(types) == {AS} and "D1" not in log


def test_no_type_anywhere_stays_empty(tmp_path):
    assert silver(tmp_path, d1=False)[0] == [0, []]
