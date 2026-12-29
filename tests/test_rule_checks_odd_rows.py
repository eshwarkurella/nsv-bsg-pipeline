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
