"""section_code / carriageway: master_upc_project, else NULL. D1 is never read, even when it was delivered."""
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "silver")]
from common.project import Project  # noqa: E402
from common.road import RoadContext  # noqa: E402

PAV = pd.DataFrame({"start": [0.0, 10.0, 0.0, 10.0], "end": [10.0, 20.0, 10.0, 20.0], "nh_number": None,
                    "section_code": None, "direction": ["Increasing", "Increasing", "Decreasing", "Decreasing"],
                    "pavement_type": ["Asphalt", "Asphalt", "Cement Concrete", "Cement Concrete"]})
LRP = pd.DataFrame({"NH Number": ["NH52"] * 2, "Chainage": [0, 15], "Direction": ["Increasing"] * 2,
                    "Section Code": ["SEC-A", "SEC-B"]})
CW = pd.DataFrame({"NHNumber": ["NH52"], "SectionCode": ["SEC-CW"], "StartChainage": [0], "EndChainage": [20],
                   "CarriagewayType": ["4 Lane Divided"]})


def road(master=None):
    prj = SimpleNamespace(master_project=master or {}, d4_pavement=PAV, nh_number=("NH-52", "D4"))
    return RoadContext(prj)


class SectionCarriageway(unittest.TestCase):
    def test_master_first(self):
        r = road({"section_code": "M-SEC", "carriageway": "M-CW"}).lookup([0, 12], ["L1", "R1"])
        self.assertEqual(r.section_code.tolist(), ["M-SEC", "M-SEC"])
        self.assertEqual(r.carriageway.tolist(), ["M-CW", "M-CW"])

    def test_null_when_master_has_none(self):
        r = road({}).lookup([5, 15], ["L1", "R1"])
        self.assertTrue(r.section_code.isna().all())
        self.assertTrue(r.carriageway.isna().all())
        self.assertEqual(r.pavement_type.tolist(), ["Asphalt", "Cement Concrete"])

    def test_sources_in_the_run_log(self):
        self.assertEqual(road({}).section_source, "NULL (not in master_upc_project)")
        self.assertEqual(road({}).carriageway_source, "NULL (not in master_upc_project)")

    def test_delivered_d1_is_not_read(self):
        # a d1 folder left in bronze by an older run changes nothing
        with TemporaryDirectory() as d:
            for k in ("d1", "d2", "d4"):
                (Path(d) / k).mkdir()
            LRP.to_csv(Path(d) / "d1/d1_lrms_lrpmaster.csv", index=False)
            CW.to_csv(Path(d) / "d1/d1_ris_carriagewaytype.csv", index=False)
            prj = Project(d)
            self.assertEqual(sorted(prj.d_dirs), ["d2", "d4"])
            prj.__dict__.update(master_project={}, d4_pavement=PAV, nh_number=("NH-52", "D4"))
            r = prj.road.lookup([0, 12], ["L1", "R1"])
            self.assertTrue(r.section_code.isna().all())
            self.assertTrue(r.carriageway.isna().all())


if __name__ == "__main__":
    unittest.main(verbosity=2)
