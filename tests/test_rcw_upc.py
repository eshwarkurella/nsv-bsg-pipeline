"""A UPC that ends in -RCW (N/08005/02001/WB-RCW) keeps that name in every stage; other UPCs are named as before."""
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]
from pipeline.surveys import make_survey  # noqa: E402

RCW, PLAIN = "N/08005/02001/WB-RCW", "N/08005/02001/WB"


def run(folder, code):
    """The stages have modules of the same name: each one in its own process."""
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT / folder, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout.split()


@pytest.mark.parametrize("written", [RCW, "N_08005_02001_WB-RCW", "N-08005-02001-WB-RCW", "n/08005/02001/wb-rcw", "N_08005_02001_WB_RCW"])
def test_survey_list(written):
    v = make_survey("E", "1", "3", written)
    assert (v.upc, v.folder) == (RCW, "Zone=E/Phase=1/Cycle=3/UPC=N_08005_02001_WB-RCW")


@pytest.mark.parametrize("written", [PLAIN, "N_08005_02001_WB", "N-08005-02001-WB", " n 08005 02001 wb "])
def test_other_upcs_as_before(written):
    v = make_survey("E", "1", "3", written)
    assert (v.upc, v.upc_code) == (PLAIN, "N_08005_02001_WB")


def test_extract_list_takes_rcw_and_still_refuses_wrong_lines(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    from extract_list import read_list
    f = tmp_path / "l.txt"
    f.write_text("E 1 3 N/08005/02001/WB-RCW\nE 2 1 N/08025/04001/JH-RCW\nE 1 3 N/08005/02001/WB\n")
    assert [v.upc for v in read_list(f)] == [RCW, "N/08025/04001/JH-RCW", PLAIN]
    for wrong in ("E 1 3 N/08005/02001/WB-RC", "E 1 3 N/08005/02001/WB-XYZ", "E 1 3 N/08005/02001"):
        f.write_text(wrong)
        with pytest.raises(SystemExit, match="Not started"):
            read_list(f)


def test_bronze_names():
    out = run("bronze", "from nsv.survey import Survey, upc_to_folder as f\n"
              "for u in ('N/08005/02001/WB-RCW', 'N/08005/02001/WB'):\n    s = Survey('E','1','3',f(u)); print(s.upc_folder, s.upc, s.upc_code)")
    assert out == ["N-08005-02001-WB-RCW", RCW, "N_08005_02001_WB-RCW", "N-08005-02001-WB", PLAIN, "N_08005_02001_WB"]


def test_silver_names(tmp_path):
    out = run("silver", "from common.project import Project\n"
              f"for u in ('N_08005_02001_WB-RCW', 'N_08005_02001_WB'):\n    p = Project(r'{tmp_path}/Zone=E/Phase=1/Cycle=3/UPC=' + u); print(p.upc_slash, p.id_prefix)")
    assert out == [RCW, "N_08005_02001_WB-RCW_P1C3", PLAIN, "N_08005_02001_WB_P1C3"]


def test_push_finds_only_its_own_geometry_rows():
    code = ("from dhms_push.survey import scope_sql\n"
            "for u in ('N/08005/02001/WB-RCW', 'N/08005/02001/WB'):\n"
            "    print(scope_sql('geometry_child', ['id', 'parent_id'], {'upc': u, 'phase': '1', 'cycle': '3'})[1]['scope_value'])")
    rcw, plain = run("push_silver", code)
    ids = {"rcw": "N_08005_02001_WB-RCW_P1C3_geometry_parent", "plain": "N_08005_02001_WB_P1C3_geometry_parent"}
    assert re.search(rcw, ids["rcw"]) and not re.search(rcw, ids["plain"])
    assert re.search(plain, ids["plain"]) and not re.search(plain, ids["rcw"])
