"""A zip in a WFM upload is read straight from S3: nothing is saved on this machine, damaged entries are recovered."""
import io
import os
import random
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from wfm_flow import report_storage as r  # noqa: E402

FILES = {f"Pothole Images/L{i % 3}/{i}.jpg": random.Random(i).randbytes(3000 + i) for i in range(60)}
FILES["Pothole Images/notes.txt"] = b"text " * 5000


class FakeS3:
    def __init__(self, files):
        self.files = files

    def get_paginator(self, _):
        return self

    def paginate(self, Bucket, Prefix):
        yield {"Contents": [{"Key": k, "Size": len(d)} for k, d in self.files.items() if k.startswith(Prefix)]}

    def get_object(self, Bucket, Key, Range=None):
        data = self.files[Key]
        if Range:
            first, last = map(int, Range[len("bytes="):].split("-"))
            data = data[first:last + 1]
        return {"Body": io.BytesIO(data)}


def make_zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in FILES.items():
            z.writestr(name, data)
    return bytearray(buffer.getvalue())


def upload(monkeypatch, data):
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: FakeS3({"up/sid/D4/1793260589326-Images.zip": bytes(data)}))
    for name in ("mkdtemp", "mkstemp", "TemporaryFile", "NamedTemporaryFile"):
        monkeypatch.setattr(tempfile, name, lambda *a, **k: pytest.fail("temporary file"))
    return r.ReportStorage.open("s3://b/up/sid/")


def read_all(up):
    with ThreadPoolExecutor(8) as pool:
        names = up.list_files()
        return {n.removeprefix("d4/Images/"): d for n, d in zip(names, pool.map(up.read_bytes, names))}


def test_zip_is_read_from_s3(monkeypatch):
    up = upload(monkeypatch, make_zip())
    assert read_all(up) == FILES and not hasattr(up, "zip_recovered")


def test_wrong_index_is_recovered_from_the_local_headers(monkeypatch):
    data = make_zip()
    at = data.find(b"PK\x01\x02")                     # the index points every entry to the first one
    while at != -1:
        data[at + 42:at + 46] = struct.pack("<I", 0)
        at = data.find(b"PK\x01\x02", at + 4)
    up = upload(monkeypatch, data)
    assert read_all(up) == FILES and up.zip_recovered >= len(FILES) - 1


def test_damaged_content_is_an_error(monkeypatch):
    data = make_zip()
    at = data.find(FILES["Pothole Images/L1/7.jpg"][100:140])
    assert at > 0
    data[at] ^= 0xFF
    up = upload(monkeypatch, data)
    with pytest.raises(Exception):
        up.read_bytes("d4/Images/Pothole Images/L1/7.jpg")
    assert up.zip_unreadable == 1 and up.read_bytes("d4/Images/Pothole Images/L2/8.jpg") == FILES["Pothole Images/L2/8.jpg"]


@pytest.mark.parametrize("chunk", [40, 97, 5000, 1 << 20])
def test_local_headers_do_not_depend_on_the_chunk(chunk):
    data = bytes(make_zip())
    found = r.local_headers(io.BytesIO(data), chunk)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert set(found) == set(z.namelist())
        for i in z.infolist():
            (offset, method, size, _), = found[i.filename]
            assert (method, size) == (i.compress_type, i.compress_size) and data[offset - len(i.filename) - 30:][:4] == b"PK\x03\x04"


def test_one_entry_zip():
    text = FILES["Pothole Images/notes.txt"]
    c = zlib.compressobj(wbits=-15)
    blob = c.compress(text) + c.flush()
    with zipfile.ZipFile(io.BytesIO(r.one_entry_zip(blob, 8, zlib.crc32(text), len(text)))) as z:
        assert z.read("x") == text


@pytest.mark.skipif(not hasattr(os, "memfd_create"), reason="Linux only")
def test_system_unzip_reads_a_file_in_memory():
    tool = r.shutil.which("unzip")
    if not tool:
        pytest.skip("no unzip")
    fd = os.memfd_create("t.zip")
    os.write(fd, r.one_entry_zip(b"abc", 0, zlib.crc32(b"abc"), 3))
    assert subprocess.run([tool, "-p", f"/proc/{os.getpid()}/fd/{fd}"], stdout=subprocess.PIPE).stdout == b"abc"
    os.close(fd)
