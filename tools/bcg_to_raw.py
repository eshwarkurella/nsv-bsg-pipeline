"""Copy surveys from the nsv-bcg-downloads folders into the folder layout bronze reads. S3 to S3: nothing is saved on
this machine (a zip is read from S3 piece by piece, one image at a time in memory).

    python tools/bcg_to_raw.py <list file> --check      show what is there, copy nothing
    python tools/bcg_to_raw.py <list file>              copy

List file: one survey per line, 'zone phase cycle upc', e.g.  C 3 1 N/02002/05001/MH

    from  <source>/N0200205001MH/<files> + <any>.zip
    to    <dest>/Zone C/Phase 3/Cycle 1/N_02002_05001_MH/Deliverable 2 - Comparison/<D2 comparison file>
                                                        /Deliverable 4 - .../<Defect Report, NHAI ONE file>
                                                                            /Pothole Images/L1/<image>

Files are recognised by words in their name. LRMS, RIS and Visual Condition are not used by the pipeline, and of a zip
only the folder with 'pothole' in its name is copied; everything left out is printed. A survey without exactly one D2
and one Defect Report is not copied. Run again: the same files are written again, files of an earlier copy that are no
longer in the source are removed from the survey's folder in <dest>. The source is only read.

Then the usual extraction, with this copy as the source:
    RAW_S3_ROOT=<dest> PIPELINE_ENV=<settings file> python tools/extract_list.py <list file> --name <run name>
"""
import argparse
import re
import sys
import zipfile
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
from extract_list import read_list  # noqa: E402
from wfm_flow.migrate import DELIVERABLE_FOLDERS, stage_folder  # noqa: E402
from wfm_flow.report_storage import open_s3_file  # noqa: E402

SOURCE = "s3://nhai-dhms-uat/nsv-bcg-downloads"
DEST = "s3://dhms-new-stgae/DHMS/NSV/BCG_Raw"
# kind -> (deliverable, words in the file name without spaces / _ / -); needed: exactly one, else nothing is copied
KINDS = {"D2": ("d2", "comparison"), "Defect Report": ("d4", "defectreport"), "NHAI ONE": ("d4", "nhaione")}
NEEDED = ("D2", "Defect Report")
NOT_USED = ("lrms", "ris", "visualcondition")
EXCEL = (".xlsx", ".xlsm", ".xls")
IMAGES = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp")     # as bronze/settings.py IMAGE_EXTENSIONS
BATCH = 32                  # images in memory / uploaded at the same time


def plain(text):
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def split(uri):
    bucket, _, prefix = uri[len("s3://"):].partition("/")
    return bucket, prefix.rstrip("/")


def listing(s3, bucket, prefix):
    """{path below prefix: size}"""
    out = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix + "/"):
        out.update({o["Key"][len(prefix) + 1:]: o["Size"] for o in page.get("Contents", []) if not o["Key"].endswith("/")})
    return out


def sort_files(names):
    """({kind: [names]}, [zips], [names of no known kind])"""
    kinds, zips, unknown = {k: [] for k in KINDS}, [], []
    for name in sorted(names):
        suffix, text = PurePosixPath(name).suffix.lower(), plain(PurePosixPath(name).stem)
        kind = next((k for k, (_, word) in KINDS.items() if word in text), None)
        if suffix == ".zip":
            zips.append(name)
        elif suffix in EXCEL and kind:
            kinds[kind].append(name)
        elif not text.startswith(NOT_USED):
            unknown.append(name)
    return kinds, zips, unknown


def pothole_images(entries):
    """([(zip entry, 'Pothole Images/L1/a.jpg')], {folder left out: files})"""
    images, other = [], Counter()
    for e in entries:
        parts = PurePosixPath(e.filename.replace("\\", "/")).parts
        if e.is_dir() or parts[0] == "__MACOSX" or parts[-1].startswith("._"):
            continue
        at = next((i for i, p in enumerate(parts[:-1]) if "pothole" in plain(p)), None)
        if at is not None and PurePosixPath(parts[-1]).suffix.lower() in IMAGES:
            images.append((e, "/".join(parts[at:])))
        else:
            other["/".join(parts[:-1]) or parts[-1]] += 1
    return images, other


def copy_survey(s3, v, source, dest, check=False):
    """(copied or, with check, can be copied; one line of text)"""
    (sb, sp), (db, dp) = split(source), split(dest)
    src = f"{sp}/{v.upc.replace('/', '')}"
    files = listing(s3, sb, src)
    if not files:
        return False, f"nothing in s3://{sb}/{src}/"
    kinds, zips, unknown = sort_files(files)
    bad = [f"{k}: {'missing' if not kinds[k] else 'several: ' + ', '.join(kinds[k])}" for k in NEEDED if len(kinds[k]) != 1]
    notes = [f"not recognised: {', '.join(unknown)}"] if unknown else []
    if not kinds["NHAI ONE"]:
        notes.append("no NHAI ONE file")

    archives, targets, twice = [], set(), 0
    for name in zips:
        try:
            z = zipfile.ZipFile(open_s3_file(s3, sb, f"{src}/{name}", files[name]))
        except zipfile.BadZipFile as e:
            bad.append(f"{name} cannot be opened ({e})")
            continue
        images, other = pothole_images(z.infolist())
        twice += len(images) - len({t for _, t in images} - targets)
        archives.append((z, [(e, t) for e, t in dict((t, (e, t)) for e, t in images if t not in targets).values()]))
        targets |= {t for _, t in images}
        if other:
            notes.append("left out of the zip: " + ", ".join(f"{f} ({n})" for f, n in sorted(other.items())))
    if twice:
        bad.append(f"{twice} images have the same lane and name as another image")
    if not targets:
        notes.append("no pothole images")
    lanes = Counter(t.split("/")[-2] for t in targets)
    found = f"{len(targets)} pothole images" + (f" ({', '.join(f'{k} {n}' for k, n in sorted(lanes.items()))})" if lanes else "")
    if bad or check:
        return not bad, " | ".join([*bad, found, *notes])

    folder = f"{dp}/{stage_folder(v.zone, v.phase, v.cycle, v.upc)}"
    written, unreadable = set(), []

    def put(rel, data):
        s3.put_object(Bucket=db, Key=f"{folder}/{rel}", Body=data)
        written.add(rel)

    with ThreadPoolExecutor(max_workers=BATCH) as pool:
        for kind, names in kinds.items():
            for name in names:
                put(f"{DELIVERABLE_FOLDERS[KINDS[kind][0]]}/{PurePosixPath(name).name}",
                    s3.get_object(Bucket=sb, Key=f"{src}/{name}")["Body"].read())
        for z, images in archives:
            for i in range(0, len(images), BATCH):
                jobs = []
                for entry, target in images[i:i + BATCH]:
                    try:
                        data = z.read(entry)                                # checks the CRC of the image
                    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error) as e:
                        unreadable.append(f"{target}: {type(e).__name__}")
                        continue
                    jobs.append(pool.submit(put, f"{DELIVERABLE_FOLDERS['d4']}/{target}", data))
                for j in jobs:
                    j.result()
    old = sorted(set(listing(s3, db, folder)) - written)                    # only this survey's folder in <dest>
    for i in range(0, len(old), 1000):
        gone = s3.delete_objects(Bucket=db, Delete={"Objects": [{"Key": f"{folder}/{r}"} for r in old[i:i + 1000]]})
        if gone.get("Errors"):
            raise RuntimeError(f"old files not removed: {gone['Errors'][:3]}")
    if old:
        notes.append(f"{len(old)} files of an earlier copy removed")
    if unreadable:
        notes.append(f"{len(unreadable)} images UNREADABLE: {', '.join(unreadable[:3])}")
    return True, " | ".join([found, *notes])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("list")
    ap.add_argument("--check", action="store_true", help="show what is there, copy nothing")
    ap.add_argument("--source", default=SOURCE)
    ap.add_argument("--dest", default=DEST)
    a = ap.parse_args(argv)
    surveys = read_list(a.list)
    if not split(a.dest)[1] or f"{a.dest.rstrip('/')}/".startswith(f"{a.source.rstrip('/')}/"):
        raise SystemExit("--dest must be a folder of its own, not a whole bucket and not inside --source")
    import boto3
    s3, ok = boto3.client("s3"), 0
    print(f"{len(surveys)} surveys | {a.source} -> {'check only, nothing is copied' if a.check else a.dest}", flush=True)
    for n, v in enumerate(surveys, 1):
        try:
            good, text = copy_survey(s3, v, a.source, a.dest, a.check)
        except Exception as e:                     # noqa: BLE001 - one survey does not stop the list
            good, text = False, f"{type(e).__name__}: {e}"
        ok += good
        state = ("READY" if good else "NOT READY") if a.check else ("COPIED" if good else "NOT COPIED")
        print(f"{n}/{len(surveys)} {v.upc} P{v.phase} C{v.cycle} {state} | {text}", flush=True)
    print(f"Finished: {ok} {'ready' if a.check else 'copied'}, {len(surveys) - ok} not")
    return 0 if ok == len(surveys) else 1


if __name__ == "__main__":
    sys.exit(main())
