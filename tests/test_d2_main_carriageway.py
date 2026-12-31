"""D2 delivered as an MCW and an SR workbook: the MCW one is used. The limits must be those of the D2 Summary sheet."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common import project as P  # noqa: E402
from common.files import main_carriageway  # noqa: E402

NAME = "d2_comparison_sep_26_comparison_as_per_ca_muzaffarnagar_to_hridwar_nh_334_{}_{}_cells.json"


def cells(rows):
    return [{"cell": f"{'ABCDEFG'[c]}{r}", "value": v} for r, row in rows.items() for c, v in enumerate(row) if v is not None]


def inputs(rough, rut):
    return cells({5: ["", None, "Contract Agreement", "Unit", "Reporting Interval (m)"], 6: ["Roughness", ">", rough, "mm/km", 100],
                  7: ["Rutting", ">", rut, "mm", 100], 10: ["", None, "IRC", "Unit", "Reporting Interval (m)"],
                  11: ["Roughness", ">", 2400, "mm/km", 100], 12: ["Rutting", ">", 10, "mm", 100]})


def summary(rough="2400mm/km", rut="5mm", name="Current Cycle", first=6):
    return {first: [name, "Roughness", "Rutting", "Cracking"], first + 1: ["Contract Agreement"],
            first + 2: ["Permissible Limit", rough, rut, "5%"]}


IRC = {40: ["IRC"], 41: ["Current Cycle", "Roughness", "Rutting"], 42: ["Permissible Limit", "2,400mm/km", "10 mm"],
       50: ["Previous Cycle", "Roughness", "Rutting"], 51: ["Contract Agreement"], 52: ["Permissible Limit", "9999mm/km", "99mm"]}


def project(tmp_path, files, pavement=("Asphalt",)):
    (tmp_path / "meta").mkdir()
    for name, data in files.items():
        (tmp_path / "meta" / name).write_text(json.dumps(data if isinstance(data, dict) else {"cells": data}))
    p = SimpleNamespace(d_dirs={"d2": str(tmp_path)}, d4_pavement=pd.DataFrame({"pavement_type": list(pavement)}),
                        d2_ca=pd.DataFrame(), d2_irc=pd.DataFrame())
    p.thr = P.resolve_thresholds(p)["thr"]
    return p


def one(tmp_path, summary_rows, rough=2400, rut=5, **kw):
    return project(tmp_path, {"d2_comparison_inputs_thresholds_cells.json": inputs(rough, rut),
                              "d2_comparison_summary_cells.json": cells({**summary_rows, **IRC})}, **kw)


def test_which_files():
    mcw, sr = NAME.format("mcw", "summary"), NAME.format("sr", "summary")
    assert main_carriageway([mcw, sr]) == [mcw] == main_carriageway([sr, mcw])
    assert main_carriageway(["a_nh_44_summary.json", "a_nh_44_sr_summary.json"]) == ["a_nh_44_summary.json"]
    assert main_carriageway([sr]) == [sr] and main_carriageway([]) == []
    assert main_carriageway(["d2/x_srinagar.csv", "d2/y.csv"]) == ["d2/x_srinagar.csv", "d2/y.csv"]


def test_limits_come_from_the_main_carriageway(tmp_path, capsys):          # N/08035/04018/UK: SR has rutting 10
    p = project(tmp_path, {NAME.format("mcw", "inputs_thresholds"): inputs(2400, 5),
                           NAME.format("sr", "inputs_thresholds"): inputs(2400, 10),
                           NAME.format("mcw", "summary"): cells({**summary(), **IRC}),
                           NAME.format("sr", "summary"): cells({**summary(rut="10mm"), **IRC})})
    assert p.thr["ca"]["rutting"] == 5
    P.check_summary_limits(p)
    out = capsys.readouterr().out
    assert "CA roughness 2400, CA rutting 5" in out and "IRC rutting 10" in out and "using" not in out


def test_different_limit_stops_the_survey(tmp_path):
    p = one(tmp_path, summary(rut="10mm"))
    with pytest.raises(ValueError, match=r"CA rutting: Inputs \(Thresholds\) 5, Summary 10 "):
        P.check_summary_limits(p)


@pytest.mark.parametrize("pavement, rough, ok", [(["Asphalt"], 2400, True), (["Cement Concrete"], 3000, True),
                                                 (["Asphalt"], 3000, False), (["Asphalt", "Cement Concrete"], 3000, True)])
def test_flexible_and_rigid_table(tmp_path, pavement, rough, ok):
    rows = {**summary(name="Current Cycle - Flexible"), 22: ["Current Cycle - Rigid", "Roughness", "Longitudinal Crack"],
            23: ["Contract Agreement"], 24: ["Permissible Limit", "3000mm/km", "0.5"]}
    p = one(tmp_path, rows, rough=rough, pavement=pavement)
    if ok:
        P.check_summary_limits(p)
    else:
        with pytest.raises(ValueError, match="CA roughness"):
            P.check_summary_limits(p)


def test_hidden_table_does_not_count(tmp_path):
    data = {"cells": cells({**summary(), **summary("3000mm/km", "10mm", first=20), **IRC}), "hidden_rows": [20, 21, 22]}
    p = project(tmp_path, {"d2_comparison_inputs_thresholds_cells.json": inputs(3000, 5), "d2_comparison_summary_cells.json": data})
    with pytest.raises(ValueError, match="CA roughness"):
        P.check_summary_limits(p)


def test_no_summary_and_no_limit_are_only_a_warning(tmp_path, capsys):
    P.check_summary_limits(project(tmp_path, {"d2_comparison_inputs_thresholds_cells.json": inputs(2400, 5)}))
    assert "limits not checked" in capsys.readouterr().out
    (tmp_path / "b").mkdir()
    P.check_summary_limits(one(tmp_path / "b", {}))
    assert "CA rutting limit is not in the D2 Summary" in capsys.readouterr().out


def test_compare_uses_the_main_carriageway_summary():
    sys.path.insert(0, str(ROOT / "tools"))
    import ris_vs_d2 as t
    names = [NAME.format("mcw", "summary"), NAME.format("sr", "summary")]
    files = t.Files.__new__(t.Files)
    files.bronze, files.read = "s3://b/bronze", lambda uri: json.dumps({"cells": [], "from": uri})
    files.s3 = SimpleNamespace(list_objects_v2=lambda Bucket, Prefix: {"Contents": [{"Key": Prefix + n} for n in names]})
    data, note = files.summary(SimpleNamespace(folder="f"))
    assert data["from"].endswith(names[0]) and note == f"2 D2 Summary sheets: {names[0]} is used"


@pytest.mark.parametrize("empty", [0, None])
def test_no_ca_limit_uses_the_standard_one(tmp_path, capsys, empty):       # N/06007/01001/MP: only the IRC sheet
    p = one(tmp_path, summary("mm/km", "mm"), rough=empty, rut=empty)
    assert p.thr["ca"]["roughness"] == 2400 and p.thr["ca"]["rutting"] == 5
    assert p.thr["irc"]["rutting"] == 10 and p.thr["ca"]["cracking"] is None
    info = P.resolve_thresholds(p)
    assert info["ops"]["ca", "rutting"] == ">" and "standard" in info["src"]["ca", "rutting"]
    P.check_summary_limits(p)                                              # nothing to compare: no stop
    assert "CA rutting limit is not in D2 → standard limit 5 used" in capsys.readouterr().out


def test_only_the_missing_limit_is_replaced(tmp_path):
    p = one(tmp_path, summary("1800mm/km", "0mm"), rough=1800, rut=0)
    assert p.thr["ca"]["roughness"] == 1800 and p.thr["ca"]["rutting"] == 5
    P.check_summary_limits(p)


@pytest.mark.parametrize("empty", [0, None])
def test_a_limit_only_in_the_summary_is_used(tmp_path, capsys, empty):     # N/09014/01003/RJ: 2500 in the Summary only
    p = one(tmp_path, summary("2500mm/km"), rough=empty)
    assert p.thr["ca"]["roughness"] == 2500 and p.thr["ca"]["rutting"] == 5
    P.check_summary_limits(p)
    assert "2500 of the D2 Summary used" in capsys.readouterr().out


def test_summary_limit_of_the_roads_pavement(tmp_path):
    rows = {**summary(name="Current Cycle - Flexible"), **summary("3000mm/km", "10mm", "Current Cycle - Rigid", 20)}
    p = one(tmp_path, rows, rough=None, pavement=["Cement Concrete"])
    assert p.thr["ca"]["roughness"] == 3000


def test_two_summary_limits_for_a_mixed_road_are_not_guessed(tmp_path):
    rows = {**summary("2500mm/km", name="Current Cycle - Flexible"), **summary("3000mm/km", name="Current Cycle - Rigid", first=20)}
    with pytest.raises(ValueError, match="CA roughness"):
        P.check_summary_limits(one(tmp_path, rows, rough=None, pavement=["Asphalt", "Cement Concrete"]))


def test_limit_set_by_hand_wins(tmp_path, capsys, monkeypatch):           # N/02001/16006/MH: 10 in D2, 5 wanted
    monkeypatch.setenv("NSV_CA_LIMIT_RUTTING", "5")
    p = one(tmp_path, summary(rut="10mm"), rut=10)
    info = P.resolve_thresholds(p)
    assert (info["thr"]["ca"]["rutting"], info["ops"][("ca", "rutting")]) == (5, ">")
    assert info["src"][("ca", "rutting")].startswith("set by hand, instead of 10")
    assert (info["thr"]["ca"]["roughness"], info["thr"]["irc"]["rutting"]) == (2400, 10)       # the others stay
    P.check_summary_limits(p)                                              # the Summary's 10 does not stop the survey
    assert "CA rutting limit set by hand 5, D2 Summary 10" in capsys.readouterr().out


def test_limit_set_by_hand_leaves_the_other_defect_checked(tmp_path, monkeypatch):
    monkeypatch.setenv("NSV_CA_LIMIT_RUTTING", "5")
    with pytest.raises(ValueError, match="CA roughness"):
        P.check_summary_limits(one(tmp_path, summary(rough="3000mm/km", rut="10mm"), rut=10))


@pytest.mark.parametrize("name, value", [("RUTTING", "abc"), ("RUTTING", "0"), ("RUTTING", "-5"), ("ROUGHNESS", "3.5")])
def test_wrong_limit_by_hand_stops(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(f"NSV_CA_LIMIT_{name}", value)
    with pytest.raises(ValueError, match=f"NSV_CA_LIMIT_{name}"):
        one(tmp_path, summary())


def test_empty_limit_by_hand_is_not_set(tmp_path, monkeypatch):
    monkeypatch.setenv("NSV_CA_LIMIT_RUTTING", "")
    assert one(tmp_path, summary(rut="10mm"), rut=10).thr["ca"]["rutting"] == 10
