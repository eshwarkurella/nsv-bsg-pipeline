"""Rule checks when D4 has a row that does not start on a 10 m step (N/05032/02002/TS: 94090 and 94092)."""
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "silver"))
from common.segments import split_10m  # noqa: E402
from validation import rule_checks as rc  # noqa: E402


def d4(starts):
    n = len(starts)
    return pd.DataFrame({"lane": "L1", "start_chainage": np.array(starts, float), "end_chainage": np.array(starts, float) + 10,
                         "rut": np.arange(n) + 1.0, "iri": 2.0, "bi": np.nan, "rav_area": np.nan})


@pytest.mark.parametrize("starts", [[94080, 94090, 94092, 94100], [31730, 31740, 31741.6829, 31760],
                                    [134580, 134584.888, 134590], [31740, 31745, 31760], [0, 10, 20]])
def test_every_built_row_has_its_own_d4_value(starts):
    rows = d4(starts)
    whole = rows.assign(start_chainage=rows["start_chainage"].astype("int64"), end_chainage=rows["end_chainage"].astype("int64"))
    built = split_10m(whole)                                                    # as the 10 m tables are built
    exp, _ = rc._expected_metric(SimpleNamespace(d4_long=rows), "rutting", "child_10m")
    got = exp.reindex(pd.MultiIndex.from_arrays([built["lane"], built["start_chainage"].astype("int64")]))
    assert got["m"].tolist() == built["rut"].tolist() and len(exp) == len(built)


def test_the_same_chainage_twice_still_stops_the_survey():                      # N/09003/01001/HR
    with pytest.raises(ValueError, match="same chainage more than once: 1 lane rows, first at L1 10 m"):
        rc._expected_metric(SimpleNamespace(d4_long=d4([0, 10, 10, 20])), "rutting", "child_10m")


@pytest.mark.parametrize("labels, expected", [(["Good", "Poor"], "Poor"), (["Poor ", "Good "], "Poor "), ([None, "Fair"], "Fair"),
                                              (["Good", "Very Good"], "Good")])
def test_two_rows_in_one_10m_take_the_worst_label_as_the_tables(labels, expected):     # N/09058/01001/TS
    from common.finalize import d4_condition
    rows = d4([94090, 94092]).assign(vc_rut_ca=labels)
    prj = SimpleNamespace(d4_long=rows)
    assert rc._d4_labels(prj, "vc_rut_ca").to_dict() == {("L1", 94090): expected}
    assert d4_condition(prj, "rutting", "ca", 10).to_dict() == {("L1", 94090): expected}


def test_a_wrong_label_in_the_table_still_fails():
    rows = d4([94080, 94090, 94092]).assign(vc_rut_ca=["Good", "Good", "Poor"], vc_rut_irc=["Good", "Good", "Poor"])
    prj = SimpleNamespace(d4_long=rows, thr={"ca": {"rutting": 5.0}, "irc": {"rutting": 10.0}})

    def failures(third):
        t = pd.DataFrame({"lane": "L1", "start_chainage": [94080, 94090, 94092], "metric_value": rows["rut"],
                          "threshold_name": "As per CA", "rating_ca": ["Good", "Poor", third], "rating_irc": ["Good", "Poor", third]})
        t = pd.concat([t, t.assign(threshold_name="As per IRC")], ignore_index=True)
        return {r["check"]: r["failures"] for r in rc._rating_checks(prj, "master_rutting_child_10m", t, "rutting", "child_10m")}

    assert failures("Poor")["rating_ca"] == 0 and failures("Good")["rating_ca"] == 2       # CA + IRC row
