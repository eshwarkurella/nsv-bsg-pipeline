"""A FAILED DQ vs D2 (roughness, rutting, potholes) does not hold the silver tables back; every run adds one line to
Silver/_dq/dq_status.csv."""
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
import run_silver_s3  # noqa: E402
from common import files  # noqa: E402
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
    r = dq_checks._pothole_check(Project(str(d), output_root=str(tmp_path / "out")), {"master_pothole": pd.DataFrame(
        silver, columns=["start_chainage", "lane", "area_sqm", "severity"])}, [])
    return r["status"]


def test_potholes(tmp_path):
    d2 = [[100, "L1", 0.5, "High"], [900, "L1", 0.1, "Low"], [900, "R1", 0.1, "Delamination"]]
    assert potholes(tmp_path / "same", d2, [[110, "L1", 0.5, "High"]]) == "PASS"
    assert potholes(tmp_path / "area", d2, [[110, "L1", 0.9, "High"]]) == "FAIL"
    assert potholes(tmp_path / "none", d2, []) == "FAIL"                # in D2, not in D4
    assert potholes(tmp_path / "low", d2[1:], []) == "NOT RUN"                         # D4 leaves Low / Delamination out


def bronze(d, d2_rut):
    (d / "d2").mkdir(parents=True)
    (d / "d4").mkdir()
    pd.DataFrame({"Chainage | Start": [0], "Current Cycle | Roughness BI | Reporting Interval": [100],
                  "Current Cycle | Rut Depth | Reporting Interval": [100], "Current Cycle | Rut Depth | L1": [d2_rut],
                  "Roughness limit": [2000], "Rutting limit": [10]}).to_csv(d / "d2/d2_comparison_comparison_ca.csv", index=False)
    pd.DataFrame({"Chainage | Start": range(0, 100, 10), "Roughness IRI @ 10 mtr | L1": [3] * 10,
                  "Rut Depth @ 10 mtr | L1": [12] * 10, "Flexible/Rigid (LHS)": ["Flexible"] * 10,
                  "Flexible/Rigid (RHS)": ["Rigid"] * 10}).to_csv(d / "d4/d4_defect_report_data_sheet.csv", index=False)


# ── main.py exit code ────────────────────────────────────────────────────────
@pytest.mark.parametrize("d2_rut, code", [(12, 0), (99, 10)])
def test_only_a_dq_mismatch_is_exit_10(tmp_path, d2_rut, code):
    d = tmp_path / PART
    bronze(d, d2_rut)
    env = {**os.environ, "NSV_SURVEY_END_DATE": "2026-12-02", "DISPLAY_ID_S3_CHECK": "0", "PYTHONUTF8": "1"}
    p = subprocess.run([sys.executable, "main.py", "--project", str(d), "--out", str(tmp_path / "out"), "--no-excel",
                        "--csv"], cwd=ROOT / "silver", env=env, capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == code, p.stdout[-3000:] + p.stderr[-2000:]
    # gold needs the survey context: written for a DQ mismatch too
    assert (tmp_path / "out" / PART / "dlm_kpi_new/wfm_survey_context.parquet").is_file()


# ── run_silver_s3.py: stand-in S3 (a dict) and main.py ───────────────────────
class S3Error(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self):
        self.files, self.deny = {}, ""

    def get_paginator(self, _):
        return self

    def paginate(self, Bucket, Prefix):
        yield {"Contents": [{"Key": k} for k in sorted(self.files) if k.startswith(Prefix)]}

    def download_fileobj(self, bucket, key, file):
        if self.deny and self.deny in key:
            raise S3Error("403")
        if key not in self.files:
            raise S3Error("404")
        file.write(self.files[key])

    def upload_fileobj(self, file, bucket, key, ExtraArgs=None):
        if self.deny and self.deny in key:
            raise S3Error("403")
        self.files[key] = file.read()

    def delete_object(self, Bucket, Key):
        del self.files[Key]


SILVER = "DHMS/NSV/Silver"
CSV = f"{SILVER}/_dq/dq_status.csv"


@pytest.fixture
def silver(monkeypatch):
    s3 = FakeS3()
    s3.files = {f"DHMS/NSV/Bronze/{PART}/d2/a.csv": b"a", f"DHMS/NSV/Bronze/{PART}/d4/x/L1/a.JPG": b"image",
                f"{SILVER}/{PART}/dlm_kpi_new/old.parquet": b"old", f"{SILVER}/{PART}0/dlm_kpi_new/t.parquet": b"other road"}
    for name in ("WFM_SCHEDULE_S3", "MASTER_PROJECT_S3", "TRACKER_S3", "SILVER_S3_ROOT"):
        monkeypatch.setenv(name, "")

    def run(rc, check="PASS", deny=""):
        def main(argv):
            assert files.names("mem:/bronze") == [f"{PART}/d2/a.csv"]              # no images
            out = f"mem:/silver/{PART}"
            for name, text in (("run.log", f"log {rc}"), ("dq/dq_summary.csv", f"a,{check},b"), ("dq/dq_mismatches.csv", "rows"),
                               ("dlm_kpi_new/t.parquet", "t")):
                files.save(f"{out}/{name}", lambda f, text=text: f.write(text.encode()))
            files.save("mem:/silver/_batches/batch=1.csv", lambda f: f.write(b"batch"))
            return rc
        s3.deny = deny
        return run_silver_s3.run(["--zone", "A", "--phase", "1", "--cycle", "1", "--upc", "N/00001/00001/HR", "--bucket", "b"],
                                 client=s3, silver_main=main)
    run.s3, run.files = s3, s3.files
    run.lines = lambda: s3.files[CSV].decode().splitlines()
    yield run
    files.STORE.clear()


def test_dq_failed_is_uploaded_and_listed(silver):
    assert silver(10, "FAIL") == 1
    assert silver.files[f"{SILVER}/{PART}/dlm_kpi_new/t.parquet"] == b"t"
    assert silver.files[f"{SILVER}/_batches/batch=1.csv"] == b"batch"
    head, line = silver.lines()
    log = line.split(",")[-1]
    assert head == HEADER and line.startswith(f"N/00001/00001/HR,A,1,1,FAILED,s3://b/{SILVER}/_dq/logs/")
    key = log.replace("s3://b/", "")
    assert silver.files[key] == b"log 10" and key.replace("run.log", "dq_mismatches.csv") in silver.files


def test_only_this_survey_is_replaced(silver):
    assert silver(0) == 0
    assert f"{SILVER}/{PART}/dlm_kpi_new/old.parquet" not in silver.files
    assert silver.files[f"{SILVER}/{PART}0/dlm_kpi_new/t.parquet"] == b"other road"


def test_lines_are_added(silver):
    assert silver(0) == 0
    silver.files[CSV] = silver.files[CSV].rstrip(b"\n")                    # edited by hand: no last line end
    assert silver(10, "FAIL") == 1
    assert silver(0, "NO DATA") == 0
    assert [x.split(",")[4] for x in silver.lines()] == ["dq_status", "PASSED", "FAILED", "NOT RUN"]


def test_failed_tables_are_listed_but_not_uploaded(silver):
    assert silver(1) == 3
    assert [k for k in silver.files if k.startswith(f"{SILVER}/{PART}/")] == [f"{SILVER}/{PART}/dlm_kpi_new/old.parquet"]
    assert silver.files[f"{SILVER}/_failed/{PART}/dq/dq_summary.csv"] == b"a,PASS,b"
    assert silver.lines()[1].split(",")[4] == "FAILED"


def test_unreadable_list_is_not_replaced(silver, capsys):
    silver(0)
    before = silver.lines()
    assert silver(0, deny="dq_status.csv") == 0
    assert "line not added" in capsys.readouterr().out and silver.lines() == before


def test_download_upload_and_missing_survey(silver):
    assert silver(0, deny="d2/a.csv") == 4
    assert silver(0, deny="t.parquet") == 6
    assert silver.files[f"{SILVER}/{PART}/dlm_kpi_new/old.parquet"] == b"old"        # nothing removed before all is written
    silver.files.pop(f"DHMS/NSV/Bronze/{PART}/d2/a.csv"), silver.files.pop(f"DHMS/NSV/Bronze/{PART}/d4/x/L1/a.JPG")
    assert silver(0) == 3


IN_MEMORY = """
import json, os, sys, builtins, io
from pathlib import Path
import test_dq_status as t
import run_silver_s3
s3, root = t.FakeS3(), Path(sys.argv[1])
s3.files = {f"DHMS/NSV/Bronze/{p.relative_to(root).as_posix()}": p.read_bytes() for p in root.rglob("*") if p.is_file()}
def watch(event, args):
    if event == "open" and isinstance(args[0], str) and isinstance(args[1], str) and set(args[1]) & set("wax+"):
        print("DISK", args[0])
sys.addaudithook(watch)
code = run_silver_s3.run(["--zone", "A", "--phase", "1", "--cycle", "1", "--upc", "N_00001_00001_HR"], client=s3)
sys.stdout.flush()
out = Path(sys.argv[2])
for k, d in s3.files.items():
    if k.startswith(f"{t.SILVER}/{t.PART}/"):
        f = out / k[len(t.SILVER) + 1:]
        f.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(f, os.O_CREAT)); fd = os.open(f, os.O_WRONLY | getattr(os, "O_BINARY", 0)); os.write(fd, d); os.close(fd)
sys.exit(code)
"""


def test_in_memory_run_writes_the_same_tables_and_nothing_on_disk(tmp_path):
    bronze(tmp_path / "in" / PART, 99)
    temp = tmp_path / "temp"
    temp.mkdir()
    env = {**os.environ, "NSV_SURVEY_END_DATE": "2026-12-02", "DISPLAY_ID_S3_CHECK": "0", "PYTHONUTF8": "1", "WFM_SCHEDULE_S3": "",
           "MASTER_PROJECT_S3": "", "TRACKER_S3": "", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(temp), "TEMP": str(temp),
           "TMP": str(temp), "PYTHONPATH": os.pathsep.join([str(ROOT / "silver"), str(ROOT / "tests")])}
    options = dict(cwd=ROOT / "silver", env=env, capture_output=True, text=True, encoding="utf-8")
    disk = subprocess.run([sys.executable, "main.py", "--project", str(tmp_path / "in" / PART), "--out", str(tmp_path / "disk"),
                           "--csv"], **options)
    memory = subprocess.run([sys.executable, "-c", IN_MEMORY, str(tmp_path / "in"), str(tmp_path / "memory")], **options)
    assert disk.returncode == 10 and memory.returncode == 1, memory.stdout[-3000:] + memory.stderr[-2000:]
    assert "DISK" not in memory.stdout and not list(temp.iterdir())
    a, b = tmp_path / "disk" / PART, tmp_path / "memory" / PART
    names = sorted(p.relative_to(a) for p in a.rglob("*") if p.is_file())
    assert names == sorted(p.relative_to(b) for p in b.rglob("*") if p.is_file()) and len(names) > 20
    for n in names:
        if n.suffix == ".parquet":
            x, y = (pd.read_parquet(d / n).drop(columns=["created_at", "updated_at"], errors="ignore") for d in (a, b))
            pd.testing.assert_frame_equal(x, y)
