"""tools/bcg_to_raw.py: nsv-bcg-downloads -> the layout bronze reads, S3 to S3 (a stand-in S3 in memory)."""
import builtins
import io
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
import bcg_to_raw as b  # noqa: E402
from pipeline.surveys import make_survey  # noqa: E402

V = make_survey("C", "3", "1", "N/02002/05001/MH")
SRC, OUT = "down/N0200205001MH/", "raw/Zone C/Phase 3/Cycle 1/N_02002_05001_MH/"
D2, D4 = OUT + "Deliverable 2 - Comparison/", OUT + "Deliverable 4 - NHAI One & Inspection Sathi Format/"


class FakeS3:
    def __init__(self, files):
        self.files, self.reads = dict(files), []

    def get_paginator(self, _):
        return self

    def paginate(self, Bucket, Prefix):
        yield {"Contents": [{"Key": k, "Size": len(d)} for (bk, k), d in sorted(self.files.items())
                            if bk == Bucket and k.startswith(Prefix)]}

    def get_object(self, Bucket, Key, Range=None):
        data = self.files[Bucket, Key]
        if Range:
            first, last = map(int, Range[len("bytes="):].split("-"))
            data = data[first:last + 1]
        self.reads.append((Key, len(data)))
        return {"Body": io.BytesIO(data)}

    def put_object(self, Bucket, Key, Body):
        assert Bucket == "ours"                       # the source is only read
        self.files[Bucket, Key] = Body

    def delete_objects(self, Bucket, Delete):
        assert Bucket == "ours"
        for o in Delete["Objects"]:
            del self.files[Bucket, o["Key"]]
        return {}


def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


IMAGES = {f"Pothole Images/{lane}/NH_48_{lane}-lcms-{i}.jpg": f"{lane}{i}".encode() for lane in ("L1", "R1") for i in range(40)}


def source(zip_files=IMAGES, **change):
    files = {"D2 Comparison File - Single Pavement Type (1).xlsm": b"d2", "Defect_Report_DHMS.xlsx": b"defects",
             "NSV NHAI ONE Format.xlsx": b"one", "LRMS_DataTemplate v1.0.xlsx": b"x", "RIS_DataTemplates.xlsx": b"x",
             "Visual Condition (1).xlsx": b"x", "OneDrive_2026-12-28 (1).zip": make_zip(zip_files), **change}
    return FakeS3({("theirs", SRC + n): d for n, d in files.items() if d is not None})


def ours(s3):
    return {k: d for (bk, k), d in s3.files.items() if bk == "ours"}


def run(s3, **kw):
    return b.copy_survey(s3, V, "s3://theirs/down", "s3://ours/raw/", **kw)


def test_files_go_to_the_folders_bronze_reads():
    s3 = source()
    ok, text = run(s3)
    assert ok and text == "80 pothole images (L1 40, R1 40)"
    assert ours(s3) == {D2 + "D2 Comparison File - Single Pavement Type (1).xlsm": b"d2",
                        D4 + "Defect_Report_DHMS.xlsx": b"defects", D4 + "NSV NHAI ONE Format.xlsx": b"one",
                        **{D4 + n: d for n, d in IMAGES.items()}}


def test_check_copies_nothing():
    s3 = source()
    assert run(s3, check=True)[0] and not ours(s3)


def test_nothing_is_saved_on_this_machine(monkeypatch):
    s3, real = source(), builtins.open

    def no_write(file, mode="r", *a, **k):
        assert not set(mode) & set("wax+"), f"writes {file}"
        return real(file, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", no_write)
    monkeypatch.setattr(io, "open", no_write)
    for name in ("mkdtemp", "mkstemp", "TemporaryFile", "NamedTemporaryFile"):
        monkeypatch.setattr(tempfile, name, lambda *a, **k: pytest.fail("temporary file"))
    assert run(s3)[0]


def test_only_pothole_images_are_read_from_the_zip():
    crack = {f"out/Crack Images/L1/{i}.jpg": bytes(3_000_000) for i in range(5)}
    s3 = source({**crack, **{f"out/{n}": d for n, d in IMAGES.items()}})
    ok, text = run(s3)
    assert ok and "left out of the zip: out/Crack Images/L1 (5)" in text
    assert D4 + "Pothole Images/L1/NH_48_L1-lcms-0.jpg" in ours(s3) and not [k for k in ours(s3) if "Crack" in k]
    assert sum(n for k, n in s3.reads if k.endswith(".zip")) < 8_000_000           # of 15 MB


@pytest.mark.parametrize("change, said", [
    ({"D2 Comparison File - Single Pavement Type (1).xlsm": None}, "D2: missing"),
    ({"Defect_Report_DHMS.xlsx": None}, "Defect Report: missing"),
    ({"D2 Comparison File.xlsm": b"2nd"}, "D2: several"),
    ({"OneDrive_2026-12-28 (1).zip": b"not a zip"}, "cannot be opened"),
])
def test_incomplete_source_is_not_copied(change, said):
    s3 = source(**change)
    ok, text = run(s3)
    assert not ok and said in text and not ours(s3)


def test_unknown_file_no_potholes_and_empty_folder_are_reported():
    s3 = source({}, **{"NSV NHAI ONE Format.xlsx": None, "Notes.docx": b"?"})
    assert run(s3) == (True, "0 pothole images | not recognised: Notes.docx | no NHAI ONE file | no pothole images")
    assert run(FakeS3({})) == (False, "nothing in s3://theirs/down/N0200205001MH/")


def test_same_image_twice_is_not_copied():
    s3 = source(**{"second.zip": make_zip({"Pothole Images/L1/NH_48_L1-lcms-0.jpg": b"other"})})
    ok, text = run(s3)
    assert not ok and "1 images have the same lane and name" in text


def test_damaged_image_is_reported_and_the_rest_copied():
    data = bytearray(make_zip(IMAGES))
    at = data.find(b"L17")                            # content of L1/…-7.jpg
    data[at] = ord("X")
    s3 = source(**{"OneDrive_2026-12-28 (1).zip": bytes(data)})
    ok, text = run(s3)
    assert ok and "1 images UNREADABLE: Pothole Images/L1/NH_48_L1-lcms-7.jpg: BadZipFile" in text
    assert len(ours(s3)) == 3 + 79


def test_run_again_removes_only_old_files_of_this_survey():
    s3 = source()
    s3.files["ours", D2 + "old name.xlsm"] = b"old"
    s3.files["ours", OUT.replace("_MH", "_MH2") + "x.xlsm"] = b"another survey"
    ok, text = run(s3)
    assert ok and "1 files of an earlier copy removed" in text
    assert D2 + "old name.xlsm" not in ours(s3) and OUT.replace("_MH", "_MH2") + "x.xlsm" in ours(s3)


def test_destination_must_be_its_own_folder(tmp_path):
    f = tmp_path / "l.txt"
    f.write_text("C 3 1 N/02002/05001/MH\n")
    for dest in ("s3://ours", b.SOURCE, b.SOURCE + "/x"):
        with pytest.raises(SystemExit, match="folder of its own"):
            b.main([str(f), "--dest", dest])
