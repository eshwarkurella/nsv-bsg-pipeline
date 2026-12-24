"""A FAILED DQ vs D2 (roughness, rutting, potholes) does not hold the silver tables back; every run adds one line to
Silver/_dq/dq_status.csv."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common.project import Project  # noqa: E402
from validation import dq_checks  # noqa: E402

PART = "Zone=A/Phase=1/Cycle=1/UPC=N_00001_00001_HR"
HEADER = "upc,zone,phase,cycle,dq_status,log_path"


# ── potholes ─────────────────────────────────────────────────────────────────
def potholes(tmp_path, d2, silver):
    d = tmp_path / PART
    (d / "d2").mkdir(parents=True)
    (d / "d4").mkdir()
    pd.DataFrame(d2, columns=["Chainage (m)", "Lane No.", "Area (in Sq m)", "Severity"]).to_csv(
        d / "d2/d2_comparison_potholes.csv", index=False)
    summary = []
    dq_checks._pothole_check(Project(str(d), output_root=str(tmp_path / "out")), {"master_pothole": pd.DataFrame(
        silver, columns=["start_chainage", "lane", "area_sqm", "severity"])}, summary, [])
    return {r["lane"]: r["status"] for r in summary}


def test_potholes(tmp_path):
    d2 = [[100, "L1", 0.5, "High"], [900, "L1", 0.1, "Low"], [900, "R1", 0.1, "Delamination"]]
    assert potholes(tmp_path / "same", d2, [[110, "L1", 0.5, "High"]]) == {"L1": "PASS"}
    assert potholes(tmp_path / "area", d2, [[110, "L1", 0.9, "High"]]) == {"L1": "FAIL"}
    assert potholes(tmp_path / "none", d2, []) == {"L1": "FAIL"}                # in D2, not in D4
    assert potholes(tmp_path / "low", d2[1:], []) == {}                         # D4 leaves Low / Delamination out


# ── main.py exit code ────────────────────────────────────────────────────────
@pytest.mark.parametrize("d2_rut, code", [(12, 0), (99, 10)])
def test_only_a_dq_mismatch_is_exit_10(tmp_path, d2_rut, code):
    d = tmp_path / PART
    (d / "d2").mkdir(parents=True)
    (d / "d4").mkdir()
    pd.DataFrame({"Chainage | Start": [0], "Current Cycle | Roughness BI | Reporting Interval": [100],
                  "Current Cycle | Rut Depth | Reporting Interval": [100], "Current Cycle | Rut Depth | L1": [d2_rut],
                  "Roughness limit": [2000], "Rutting limit": [10]}).to_csv(d / "d2/d2_comparison_comparison_ca.csv", index=False)
    pd.DataFrame({"Chainage | Start": range(0, 100, 10), "Roughness IRI @ 10 mtr | L1": [3] * 10,
                  "Rut Depth @ 10 mtr | L1": [12] * 10, "Flexible/Rigid (LHS)": ["Flexible"] * 10,
                  "Flexible/Rigid (RHS)": ["Rigid"] * 10}).to_csv(d / "d4/d4_defect_report_data_sheet.csv", index=False)
    env = {**os.environ, "NSV_SURVEY_END_DATE": "2026-12-02", "DISPLAY_ID_S3_CHECK": "0", "PYTHONUTF8": "1"}
    p = subprocess.run([sys.executable, "main.py", "--project", str(d), "--out", str(tmp_path / "out"), "--no-excel",
                        "--csv"], cwd=ROOT / "silver", env=env, capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == code, p.stdout[-3000:] + p.stderr[-2000:]
    # gold needs the survey context: written for a DQ mismatch too
    assert (tmp_path / "out" / PART / "dlm_kpi_new/wfm_survey_context.parquet").is_file()


# ── run_silver_s3.sh: stand-in aws (a folder) and main.py ────────────────────
AWS = r"""#!/usr/bin/env bash
shift; op=$1; shift; m() { echo "${1/s3:\/\//$FAKE/}"; }
[[ -n "${DENY:-}" && "$1" == *"$DENY"* ]] && { echo "AccessDenied" >&2; exit 254; }
case $op in
  ls)   [[ -e "$(m "$1")" ]] && echo "found" || exit 1 ;;
  cp)   [[ -f "$(m "$1")" ]] || { echo "404" >&2; exit 1; }
        to="$(m "$2")"; [[ "$to" == */ ]] && to="$to$(basename "$1")"; mkdir -p "$(dirname "$to")"; cp "$(m "$1")" "$to" ;;
  sync) mkdir -p "$(m "$2")"; cp -r "$(m "$1")/." "$(m "$2")" ;;
esac
"""
MAIN = r"""#!/usr/bin/env bash
out="$5/$PART"; mkdir -p "$out/dq" "$out/dlm_kpi_new"
echo "log $RC" > "$out/run.log"; echo "a,$CHECK,b" > "$out/dq/dq_summary.csv"; echo rows > "$out/dq/dq_mismatches.csv"
echo t > "$out/dlm_kpi_new/t.parquet"; exit $RC
"""


@pytest.fixture
def silver(tmp_path):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    s3, bin_ = tmp_path / "s3", tmp_path / "bin"
    (s3 / "b/DHMS/NSV/Bronze" / PART / "d2").mkdir(parents=True)
    bin_.mkdir()
    for name, text in (("aws", AWS), ("py", MAIN)):
        (bin_ / name).write_text(text, encoding="utf-8", newline="\n")
        (bin_ / name).chmod(0o755)

    def run(rc, check="PASS", deny=""):
        env = {**os.environ, "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}", "FAKE": s3.as_posix(), "DENY": deny,
               "PART": PART, "RC": str(rc), "CHECK": check, "PYTHON": (bin_ / "py").as_posix(),
               "WORK_DIR": (tmp_path / "work").as_posix(), "WFM_SCHEDULE_S3": "", "MASTER_PROJECT_S3": "", "TRACKER_S3": ""}
        p = subprocess.run([bash, (ROOT / "silver/run_silver_s3.sh").as_posix(), "--zone", "A", "--phase", "1", "--cycle",
                            "1", "--upc", "N/00001/00001/HR", "--bucket", "b"], env=env, capture_output=True, text=True,
                           encoding="utf-8")
        return p.returncode, p.stdout + p.stderr
    run.silver = s3 / "b/DHMS/NSV/Silver"
    run.csv = run.silver / "_dq/dq_status.csv"
    run.lines = lambda: run.csv.read_text(encoding="utf-8").splitlines()
    return run


def test_dq_failed_is_uploaded_and_listed(silver):
    code, out = silver(10, "FAIL")
    assert code == 1, out
    assert (silver.silver / PART / "dlm_kpi_new/t.parquet").is_file()
    head, line = silver.lines()
    log = line.split(",")[-1]
    assert head == HEADER and line.startswith("N/00001/00001/HR,A,1,1,FAILED,s3://b/DHMS/NSV/Silver/_dq/logs/")
    folder = Path(log.replace("s3://b", str(silver.silver.parents[2]))).parent
    assert (folder / "run.log").read_text().strip() == "log 10" and (folder / "dq_mismatches.csv").is_file()


def test_lines_are_added(silver):
    assert silver(0)[0] == 0
    silver.csv.write_text(silver.csv.read_text().rstrip("\n"), newline="\n")      # edited by hand: no last line end
    assert silver(10, "FAIL")[0] == 1
    assert silver(0, "NO DATA")[0] == 0
    assert [x.split(",")[4] for x in silver.lines()] == ["dq_status", "PASSED", "FAILED", "NOT RUN"]


def test_failed_tables_are_listed_but_not_uploaded(silver):
    assert silver(1)[0] == 3
    assert not (silver.silver / PART).exists()
    assert silver.lines()[1].split(",")[4] == "FAILED"


def test_unreadable_list_is_not_replaced(silver):
    silver(0)
    before = silver.lines()
    code, out = silver(0, deny="dq_status.csv")
    assert code == 0 and "line not added" in out and silver.lines() == before
