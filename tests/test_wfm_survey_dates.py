"""Survey dates: start = WFM schedule (NSV_SURVEY_START_DATE), else D2 'Inputs (Thresholds)' 'Date of Survey';
end = WFM schedule (NSV_SURVEY_END_DATE, else the wfm_survey_schedule export) ONLY. Never master_upc_project, the D2 comparison sheets, the tracker or
D4. detected_on / defect_id / display_id use the end date. No end date -> Silver stops."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
import config  # noqa: E402
from common.project import Project  # noqa: E402

EMPTY = pd.DataFrame()
FINAL, INTERIM = "Survey Final Approved", "Survey Interim Approved"
CELLS = {"sheet_name": "Inputs (Thresholds)", "cells": [
    {"cell": "A2", "value": "Name of Survey Agency"}, {"cell": "C2", "value": "M/s X"},
    {"cell": "E3", "value": "Date of Survey"}, {"cell": "G3", "value": "2026-10-04 00:00:00"},
    {"cell": "A7", "value": "Roughness"}, {"cell": "C7", "value": 2400}]}


def fake(cells=None, master=None, d2_ca=EMPTY):
    tmp = tempfile.mkdtemp()
    if cells is not None:
        Path(tmp, "meta").mkdir()                    # Bronze writes it to d2/meta/
        Path(tmp, "meta", "d2_comparison_inputs_thresholds_cells.json").write_text(json.dumps(cells))
    obj = SimpleNamespace(master_project=master or {}, d2_ca=d2_ca, d2_irc=EMPTY, potholes_src=EMPTY,
                          d_dirs={"d2": tmp}, find_files=lambda *a, **k: [])
    obj.inputs_survey_date = Project.inputs_survey_date.func(obj)
    return obj


def date_range(obj):
    return Project.survey_date_range.func(obj)


class SurveyDates(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for k in ("NSV_SURVEY_START_DATE", "NSV_SURVEY_END_DATE"):
            os.environ.pop(k, None)
        self.cfg = patch.object(config, "WFM_SCHEDULE_PATH", "")
        self.cfg.start()

    def tearDown(self):
        self.cfg.stop()
        self.env.stop()

    def lookup(self, *rows, cells=None, suffix=".csv", drop=()):
        # date range of N/03008/02004/PB phase 3 cycle 1 with these schedule rows
        base = {"id": "1", "upc": "N/03008/02004/PB", "survey_phase": "3", "survey_cycle": "1",
                "current_status": FINAL, "scheduled_date": "2026-11-20", "actual_survey_start_date": "",
                "actual_start_date": "", "deleted_at": ""}
        df = pd.DataFrame([{**base, **r} for r in rows], columns=list(base)).drop(columns=list(drop))
        path = os.path.join(tempfile.mkdtemp(), "wfm_survey_schedule" + suffix)
        df.to_parquet(path) if suffix == ".parquet" else df.to_csv(path, index=False)
        config.WFM_SCHEDULE_PATH = path
        obj = fake(cells)
        obj.upc, obj.phase, obj.cycle = "N_03008_02004_PB", "3", "1"
        return date_range(obj)

    def test_schedule_lookup_when_no_date_is_given(self):
        other = [{"survey_cycle": "2", "scheduled_date": "2026-01-01"}, {"upc": "N/03008/02005/PB", "scheduled_date": "2026-01-02"},
                 {"survey_phase": "2", "scheduled_date": "2026-01-03"}]
        for suffix in (".csv", ".parquet"):
            s, e, how = self.lookup({"actual_start_date": "2026-11-18"}, *other, suffix=suffix)
            self.assertEqual((str(s), str(e)), ("2026-11-18", "2026-11-20"))
            self.assertIn(FINAL, how)
        s, e, _ = self.lookup({"survey_phase": "Phase 3", "survey_cycle": "1.0", "actual_start_date": "2026-11-17",
                               "actual_survey_start_date": "2026-11-18 00:00:00", "scheduled_date": "2026-11-20 23:30:00+00"})
        self.assertEqual((str(s), str(e)), ("2026-11-18", "2026-11-20"))
        s, e, _ = self.lookup({}, cells=CELLS)                # no start in the schedule: D2 as before
        self.assertEqual((str(s), str(e)), ("2026-10-04", "2026-11-20"))
        self.assertEqual(str(self.lookup({}, drop=["deleted_at", "actual_start_date", "actual_survey_start_date"])[1]), "2026-11-20")

    def test_given_date_wins_over_the_schedule(self):
        os.environ["NSV_SURVEY_END_DATE"] = "2026-11-05"
        self.assertEqual(str(self.lookup({})[1]), "2026-11-05")
        os.environ["NSV_SURVEY_END_DATE"] = "YYYY-MM-DD"       # a typo stops Silver, it is not replaced
        self.assertIsNone(self.lookup({})[1])

    def test_schedule_status_and_deleted_rows(self):
        interim = {"current_status": INTERIM, "scheduled_date": "2026-11-10"}
        self.assertEqual(str(self.lookup(interim, {})[1]), "2026-11-20")            # Final before Interim
        self.assertEqual(str(self.lookup(interim)[1]), "2026-11-10")
        self.assertEqual(str(self.lookup({}, {"id": "2", "scheduled_date": "2026-01-01", "deleted_at": "2026-02-02"})[1]),
                         "2026-11-20")

    def test_schedule_never_guesses(self):
        for rows, why in (([{}, {"id": "2", "scheduled_date": "2026-11-21"}], "2026-11-20, 2026-11-21"),
                          ([{"scheduled_date": ""}], "no scheduled_date"),
                          ([{"survey_cycle": "2"}], "no schedule row"),
                          ([{"current_status": "Survey Scheduled"}], "status: Survey Scheduled")):
            s, e, how = self.lookup(*rows)
            self.assertIsNone(e)
            self.assertIn(why, how)
        self.assertIn("scheduled_date", self.lookup({}, drop=["scheduled_date"])[2])
        config.WFM_SCHEDULE_PATH = "no_such_file.csv"
        self.assertIn("not found", date_range(fake())[2])

    def test_wfm_schedule_first(self):
        os.environ.update(NSV_SURVEY_START_DATE="2026-11-01", NSV_SURVEY_END_DATE="2026-11-05")
        s, e, how = date_range(fake(CELLS))
        self.assertEqual((str(s), str(e)), ("2026-11-01", "2026-11-05"))

    def test_inputs_thresholds_gives_start_only(self):
        s, e, how = date_range(fake(CELLS))
        self.assertEqual(str(s), "2026-10-04")
        self.assertIsNone(e)                                  # end date only from the WFM schedule
        self.assertIn("G3", how)

    def test_wfm_end_with_inputs_start(self):
        os.environ["NSV_SURVEY_END_DATE"] = "2026-10-09"
        s, e, how = date_range(fake(CELLS))
        self.assertEqual((str(s), str(e)), ("2026-10-04", "2026-10-09"))

    def test_master_and_comparison_sheet_never_used(self):
        d2 = pd.DataFrame({"Survey Date": ["2026-04-01"]})
        s, e, how = date_range(fake(None, {"survey_start_date": "2026-01-01", "survey_end_date": "2026-01-02"}, d2))
        self.assertIsNone(s)
        self.assertIsNone(e)

    def test_tracker_dates_ignored(self):
        obj = SimpleNamespace(
            _tracker_raw={"survey_start_date": pd.Timestamp("2020-01-01").date(),
                          "survey_end_date": pd.Timestamp("2020-01-02").date(),
                          "defect_standards": {"roughness": {"standard": "CA"}}, "found": True},
            survey_date_range=(pd.Timestamp("2026-06-01").date(), pd.Timestamp("2026-06-04").date(), "x"),
            data_standards={"roughness": {"standard": "CA"}})
        ctx = Project.tracker_ctx.func(obj)
        self.assertEqual((str(ctx["survey_start_date"]), str(ctx["survey_end_date"])), ("2026-06-01", "2026-06-04"))
        obj.survey_date_range = (pd.Timestamp("2026-06-01").date(), None, "none")
        ctx = Project.tracker_ctx.func(obj)
        self.assertEqual(str(ctx["survey_start_date"]), "2026-06-01")
        self.assertIsNone(ctx["survey_end_date"])             # never filled from the start date

    def test_defect_id_and_display_id_use_survey_end_date(self):
        obj = SimpleNamespace(tracker_ctx={"survey_start_date": pd.Timestamp("2026-06-01").date(),
                                           "survey_end_date": pd.Timestamp("2026-06-04").date()},
                              run_ts=pd.Timestamp("2030-01-01"))
        obj.survey_ts = Project.survey_ts.func(obj)
        self.assertEqual(Project.survey_date_str.fget(obj), "040626")
        obj.survey_date_str = Project.survey_date_str.fget(obj)
        self.assertEqual(Project.display_id_date_str.fget(obj), "040626")


if __name__ == "__main__":
    unittest.main(verbosity=2)
