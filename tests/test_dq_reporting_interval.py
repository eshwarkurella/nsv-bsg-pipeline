"""DQ vs D2 compares at the interval the tables are built at (Project.d2_interval), also when the D2 template has no
'Reporting Interval' columns and gives the interval only in 'Inputs (Thresholds)'."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common.project import Project  # noqa: E402
from validation import dq_checks  # noqa: E402

INPUTS = {"cells": [
    {"cell": "A5", "value": "Defect"}, {"cell": "C5", "value": "Threshold as per CA"}, {"cell": "D5", "value": "Unit"},
    {"cell": "E5", "value": "Reporting Interval"},
    {"cell": "A6", "value": "Rut Depth"}, {"cell": "B6", "value": ">"}, {"cell": "C6", "value": 10},
    {"cell": "D6", "value": "mm"}, {"cell": "E6", "value": 1000}]}


def table(step, values):
    return pd.DataFrame({"lane": "L1", "threshold_name": "As per CA", "metric_value": values,
                         "start_chainage": [i * step for i in range(len(values))],
                         "breach_flag": [int(v > 10) for v in values]})


def run(inputs, columns):
    """Summary rows of the value / breach / failing lanes checks for a D2 with 1 km values 5 and 12."""
    d = Path(tempfile.mkdtemp()) / "Zone=A/Phase=1/Cycle=1/UPC=N_00001_00001_HR"
    (d / "d2/meta").mkdir(parents=True)
    (d / "d4").mkdir()
    pd.DataFrame({"Chainage | Start": [0, 1000], "Current Cycle | Rut Depth | L1": [5.0, 12.0],
                  "Current Cycle | L1 Rut Depth": [0, 1], "Current Cycle | Rutting | Failing Lanes": ["No", "Yes"],
                  **columns}).to_csv(d / "d2/d2_comparison_comparison_ca.csv", index=False)
    if inputs:
        (d / "d2/meta/d2_comparison_inputs_thresholds_cells.json").write_text(json.dumps(inputs))
    prj = Project(str(d), output_root=str(d / "out"))
    prj.__dict__["d4_long"] = pd.DataFrame({"lane": ["L1"]})
    # 100 m: the first block of each km differs from the km average, in value and breach
    tables = {"master_rutting_child_100m": table(100, [20.0] + [3.0] * 9 + [2.0] + [13.0] * 9),
              "master_rutting_parent": table(1000, [5.0, 12.0])}
    summary, mism = [], []
    dq_checks._value_and_breach_checks(prj, tables, summary, mism)
    dq_checks._failing_lanes_checks(prj, tables, summary, mism)
    return {r["check"]: (r["level"], r["matched"], r["d2_rows"], r["status"]) for r in summary}


class ReportingInterval(unittest.TestCase):
    ALL_1KM = {k: ("1 km", 2, 2, "PASS") for k in ("value", "breach", "failing_lanes")}

    def test_interval_from_inputs_thresholds(self):
        self.assertEqual(run(INPUTS, {}), self.ALL_1KM)

    def test_interval_from_overall_column(self):
        self.assertEqual(run(None, {"Overall Reporting Interval": [1000, 1000]}), self.ALL_1KM)

    def test_interval_from_its_own_column(self):
        self.assertEqual(run(None, {"Current Cycle | Rut Depth | Reporting Interval": [1000, 1000]}), self.ALL_1KM)

    def test_no_interval_anywhere_is_100_m(self):
        got = run(None, {})
        self.assertEqual({v[0] for v in got.values()}, {"100 m"})
        self.assertEqual(got["value"][3], "FAIL")             # a real difference is still reported


if __name__ == "__main__":
    unittest.main(verbosity=2)
