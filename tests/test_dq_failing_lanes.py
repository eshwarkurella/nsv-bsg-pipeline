"""failing_lanes compares only the D2 blocks that have a measured value (unfilled template rows still say 'No')."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from validation import dq_checks  # noqa: E402

GROUPS = {"roughness": ("Roughness", "Roughness BI"), "rutting": ("Rutting", "Rut Depth")}


def run(defect, d2_flags, silver_flags, l1, l2):
    grp, val = GROUPS[defect]
    n = len(d2_flags)
    d2 = pd.DataFrame({"Chainage | Start": [i * 100 for i in range(n)],
                       f"Current Cycle | {val} | Reporting Interval": 100,
                       f"Current Cycle | {val} | L1": l1, f"Current Cycle | {val} | L2": l2,
                       f"Current Cycle | {grp} | Failing Lanes": d2_flags})
    silver = pd.DataFrame({"threshold_name": "As per CA", "start_chainage": [i * 100 for i in range(len(silver_flags))],
                           "breach_flag": silver_flags})
    prj = SimpleNamespace(d2_ca=d2, d2_irc=pd.DataFrame(), d2_interval=lambda std, d: 100)
    summary, mism = [], []
    dq_checks._failing_lanes_checks(prj, {f"master_{defect}_child_100m": silver}, summary, mism)
    assert len(summary) == 1
    return summary[0], mism


@pytest.mark.parametrize("defect", GROUPS)
def test_rows_without_a_value_are_not_compared(defect):
    values = [5.0] * 10 + [None] * 9
    row, mism = run(defect, ["Yes"] * 4 + ["No"] * 15, [1] * 4 + [0] * 6, values, values)
    assert (row["d2_rows"], row["matched"], row["status"]) == (10, 10, "PASS") and mism == []
    assert "9 D2 rows without any lane value not compared" in row["note"]


def test_a_different_flag_still_fails():
    row, mism = run("rutting", ["Yes"] * 10, [1] * 8 + [0] * 2, [5.0] * 10, [5.0] * 10)
    assert (row["matched"], row["status"], len(mism)) == (8, "FAIL", 2)


def test_measured_block_missing_in_silver_still_fails():
    row, mism = run("rutting", ["No"] * 10, [0] * 8, [5.0] * 10, [5.0] * 10)
    assert (row["d2_rows"], row["status"], len(mism)) == (10, "FAIL", 2)


def test_one_measured_lane_is_enough():
    row, _ = run("rutting", ["No"] * 10, [0] * 10, [None] * 10, [5.0] * 10)
    assert (row["d2_rows"], row["status"]) == (10, "PASS")
