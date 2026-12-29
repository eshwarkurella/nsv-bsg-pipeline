"""
Run the NSV silver layer for ONE survey stored in S3, in memory: the bronze tables are read from S3 into memory, main.py
runs on them, and the silver tables are written from memory to S3. Nothing is saved on this machine.

  input : s3://<bucket>/DHMS/NSV/Bronze/Zone=A/Phase=2/Cycle=1/UPC=N_02007_11001_HR/     (images and d1 are not read)
  output: s3://<bucket>/DHMS/NSV/Silver/Zone=A/Phase=2/Cycle=1/UPC=N_02007_11001_HR/
          (overwritten: files of an earlier run that this run did not write are deleted)

  ./run_silver_s3.sh --zone A --phase 2 --cycle 1 --upc N-02007-11001-HR   (or N/02007/11001/HR, N_02007_11001_HR)
  ... --tracker s3://bucket/path/NSV_Activity_Tracker.xlsx | --excel | --no-csv

Survey dates: NSV_SURVEY_END_DATE / NSV_SURVEY_START_DATE when set (the WFM trigger sets them), else looked up in the
wfm_survey_schedule export next to the project master in S3 (WFM_SCHEDULE_S3 = another file; set but empty = no lookup).

DQ vs D2 (roughness, rutting, potholes): a FAILED DQ does not hold the silver tables back. Every run adds one line
upc,zone,phase,cycle,dq_status,log_path  to  s3://<bucket>/<silver>/_dq/dq_status.csv  (PASSED / FAILED; NOT RUN = no D2
data to compare); log_path = this run's log, with its dq_mismatches.csv next to it.

Exit code: 0 ok, 1 uploaded but DQ FAILED, 2 usage, 3 tables failed or no bronze (nothing uploaded, the earlier silver
stays), 4 download failed, 5 no output, 6 upload failed.
"""
import argparse
import io
import mimetypes
import os
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from common import files as fs

IN, OUT, OTHER = 'mem:/bronze', 'mem:/silver', 'mem:/other'
IMAGES = ('.jpg', '.jpeg', '.png')
DQ_FAILED_EXIT = 10          # main.py: tables fine, only the DQ vs D2 failed -> uploaded as usual
WORKERS = 10


class S3:
    """Whole objects, between S3 and memory."""

    def __init__(self, client):
        self.client = client

    @staticmethod
    def split(uri):
        bucket, _, key = uri[len('s3://'):].partition('/')
        return bucket, key

    def list(self, uri):
        """The keys below s3://bucket/prefix/, relative to it."""
        bucket, prefix = self.split(uri)
        return [o['Key'][len(prefix):] for page in self.client.get_paginator('list_objects_v2').paginate(
            Bucket=bucket, Prefix=prefix) for o in page.get('Contents', []) if not o['Key'].endswith('/')]

    def read(self, uri):
        bucket, key = self.split(uri)
        buffer = io.BytesIO()
        self.client.download_fileobj(bucket, key, buffer)
        return buffer.getvalue()

    def write(self, uri, data):
        bucket, key = self.split(uri)
        kind = mimetypes.guess_type(key)[0]
        self.client.upload_fileobj(io.BytesIO(data), bucket, key, ExtraArgs={'ContentType': kind} if kind else {})

    def delete(self, uri):
        bucket, key = self.split(uri)
        self.client.delete_object(Bucket=bucket, Key=key)

    def replace(self, folder, new):
        """The S3 folder holds exactly the files of new {name: bytes}: written first, then the older ones removed."""
        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(lambda n: self.write(folder + n, new[n]), new))
            list(pool.map(lambda n: self.delete(folder + n), [n for n in self.list(folder) if n not in new]))


def is_missing(error):
    """S3 says the object does not exist (not: no access, no connection)."""
    return str(getattr(error, 'response', {}).get('Error', {}).get('Code', '')) in ('404', 'NoSuchKey')


def parse_args(argv):
    env = os.environ.get
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)
    ap.add_argument('--zone', default='A')
    ap.add_argument('--phase', default='2')
    ap.add_argument('--cycle', default='1')
    ap.add_argument('--upc', default='N-02007-11001-HR')
    ap.add_argument('--bucket', default=env('BUCKET') or 'dhms-new-stgae')
    ap.add_argument('--tracker', default=env('TRACKER_S3', ''))
    ap.add_argument('--master-project', default=env('MASTER_PROJECT_S3', ''))
    ap.add_argument('--excel', action='store_true')
    ap.add_argument('--csv', dest='csv', action='store_true', default=True)
    ap.add_argument('--no-csv', dest='csv', action='store_false')
    ap.add_argument('--no-previous', action='store_true', help='not used any more (accepted for older commands)')
    a = ap.parse_args(argv)
    a.upc_code = re.sub(r'^UPC=', '', re.sub(r'[/\- ]', '_', a.upc).upper())          # N_02007_11001_HR
    a.upc_code = re.sub(r'_RCW$', '-RCW', a.upc_code)                                # N_08005_02001_WB-RCW
    if not all(re.fullmatch(r'\w+(-RCW)?', x) for x in (a.zone, a.phase, a.cycle, a.upc_code)):
        ap.error('zone, phase, cycle and upc are needed')
    return a


def load_other(s3, uri):
    """One S3 file (project master, schedule, tracker) into memory; its path there, None when it cannot be read."""
    path = f"{OTHER}/{uri.rsplit('/', 1)[-1]}"
    try:
        data = s3.read(uri)
    except Exception as e:
        print(f"  {uri}: {type(e).__name__}: {e}")
        return None
    fs.save(path, lambda target: target.write(data))
    return path


def schedule_files(master):
    """The WFM schedule export: WFM_SCHEDULE_S3, else next to the project master; none when it is set but empty."""
    setting = os.environ.get('WFM_SCHEDULE_S3', 'auto')
    if setting != 'auto':
        return [setting] if setting else []
    return [f"{master.rsplit('/', 1)[0]}/wfm_survey_schedule.{ext}" for ext in ('csv', 'parquet')] if master else []


def run_main(argv):
    """main.py on the files in memory; its exit code."""
    import main
    old, sys.argv = sys.argv, ['main.py', *argv]
    try:
        main.main()
        return 0
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code)
        return e.code if isinstance(e.code, int) else 0 if e.code is None else 1
    except Exception:
        traceback.print_exc(file=sys.stdout)
        return 1
    finally:
        sys.argv = old


def add_dq_line(s3, silver, part, a, status):
    """One line per run in the shared DQ status CSV; a problem here only warns, it never fails the survey."""
    run, log = f"{silver}/_dq/logs/{part}/{datetime.now():%Y%m%d_%H%M%S}/", ''
    for f in ('run.log', 'dq/dq_summary.csv', 'dq/dq_mismatches.csv'):
        if fs.exists(f'{OUT}/{part}/{f}'):
            name = f.rsplit('/', 1)[-1]
            try:
                s3.write(run + name, fs.source(f'{OUT}/{part}/{f}').getvalue())
                log = run + name if name == 'run.log' else log
            except Exception as e:
                print(f"  WARNING: {run}{name} not written ({type(e).__name__}: {e})")
    line = f"{a.upc_code.replace('_', '/')},{a.zone},{a.phase},{a.cycle},{status},{log}"
    print(f"  DQ status: {line}")
    uri = f'{silver}/_dq/dq_status.csv'
    try:
        text = s3.read(uri)
    except Exception as e:
        if not is_missing(e):                    # any other error must not replace the lines already there
            print(f"  WARNING: {uri} could not be read - line not added ({type(e).__name__}: {e})")
            return
        text = b'upc,zone,phase,cycle,dq_status,log_path\n'
    if text and not text.endswith(b'\n'):        # last line without a line end (file edited by hand)
        text += b'\n'
    try:
        s3.write(uri, text + line.encode() + b'\n')
        print(f"  added to {uri}")
    except Exception as e:
        print(f"  WARNING: {uri} not written - line not added ({type(e).__name__}: {e})")


def run(argv, client=None, silver_main=run_main):
    a = parse_args(argv)
    if client is None:
        import boto3
        client = boto3.client('s3', region_name=os.environ.get('REGION') or 'ap-south-1')
    s3, t0 = S3(client), time.time()
    fs.STORE.clear()
    part = f'Zone={a.zone}/Phase={a.phase}/Cycle={a.cycle}/UPC={a.upc_code}'
    bronze = f"s3://{a.bucket}/{os.environ.get('BRONZE_PREFIX') or 'DHMS/NSV/Bronze'}/{part}/"
    silver = f"s3://{a.bucket}/{os.environ.get('SILVER_PREFIX') or 'DHMS/NSV/Silver'}"
    target = f'{silver}/{part}/'
    print('═' * 68)
    print(f" UPC     : {a.upc} (zone={a.zone} phase={a.phase} cycle={a.cycle})")
    print(f" input   : {bronze}\n output  : {target}")
    print(f" tracker : {a.tracker or 'Not configured'}\n master  : {a.master_project or 'Not configured'}")
    print(f" python  : {sys.executable}\n" + '═' * 68)

    print("\n[1/3] Reading Bronze into memory...")
    try:
        found = s3.list(bronze)
    except Exception as e:
        print(f"  {type(e).__name__}: {e}")
        found = []
    if not found:
        print(f"ERROR: nothing found at {bronze}\nCheck zone / phase / cycle / UPC and the EC2 IAM role.")
        return 3
    # d1 (RAMS data) is not used: a d1 folder left by an older bronze run is not read
    needed = [n for n in found if not n.startswith('d1/') and not n.lower().endswith(IMAGES)]

    def load(name):
        data = s3.read(bronze + name)
        fs.save(f'{IN}/{part}/{name}', lambda t: t.write(data))
        return len(data)
    try:
        with ThreadPoolExecutor(WORKERS) as pool:
            size = sum(pool.map(load, needed))
    except Exception as e:
        print(f"ERROR: download failed ({type(e).__name__}: {e})")
        return 4
    print(f"  {len(needed)} files, {size / 1e6:.1f} MB")
    for d in ('d2', 'd4'):
        print(f"  {d}: {'ok' if fs.isdir(f'{IN}/{part}/{d}') else 'MISSING'}")

    tracker = f'{OTHER}/none.xlsx'
    if a.tracker:
        tracker = load_other(s3, a.tracker)
        if not tracker:
            print(f"ERROR: Tracker download failed: {a.tracker}")
            return 4
    args = ['--project', f'{IN}/{part}', '--out', OUT, '--tracker', tracker]
    if a.master_project:
        master = load_other(s3, a.master_project)
        if master:
            args += ['--master-project', master]
        else:
            print(f"  WARNING: project master download failed: {a.master_project}\n  project_id / region_id / piu_id / "
                  "state_id / zone_id / contractor_id / ae_ie_id will be NULL.")
    else:
        print("  WARNING: no MASTER_PROJECT_S3 configured — project ids stay NULL.")
    if not os.environ.get('NSV_SURVEY_END_DATE') and os.environ.get('WFM_SCHEDULE_S3', 'auto'):
        candidates = schedule_files(a.master_project)
        for uri in candidates:
            schedule = load_other(s3, uri)
            if schedule:
                args += ['--wfm-schedule', schedule]
                print(f"  Survey dates: looked up in {uri}")
                break
        else:
            print(f"  WARNING: WFM schedule not downloaded ({' '.join(candidates) or 'no MASTER_PROJECT_S3'}) — "
                  "set NSV_SURVEY_END_DATE")
    args += ([] if a.excel else ['--no-excel']) + (['--csv'] if a.csv else [])

    print("\n[2/3] Running Silver...")
    print(f"  formats: parquet{' + excel' if a.excel else ''}{' + csv' if a.csv else ''}", flush=True)
    # display_defect_id: the counter of a date continues after the ids the OTHER surveys already have in S3 silver
    # (common/display_ids.py), so two surveys of the same date never get the same numbers
    os.environ['SILVER_S3_ROOT'] = silver
    code = silver_main(args)
    out = {n: fs.source(f'{OUT}/{part}/{n}').getvalue() for n in fs.names(f'{OUT}/{part}')}
    batches = fs.names(f'{OUT}/_batches')
    batch = (batches[-1], fs.source(f'{OUT}/_batches/{batches[-1]}').getvalue()) if batches else None

    if code not in (0, DQ_FAILED_EXIT):
        print(f"ERROR: Silver validation failed (exit {code}); previous S3 output preserved.")
        failed = f'{silver}/_failed/{part}/'     # the dq report / batch of the failed run
        try:
            dq = {n[len('dq/'):]: d for n, d in out.items() if n.startswith('dq/')}
            if dq:
                s3.replace(f'{failed}dq/', dq)
            if batch:
                s3.write(failed + batch[0], batch[1])
            print(f"  dq report of the failed run: {failed}")
        except Exception as e:
            print(f"  WARNING: dq report not written ({type(e).__name__}: {e})")
        add_dq_line(s3, silver, part, a, 'FAILED')
        return 3

    print(f"\n[3/3] Writing to {target}...")
    if not out:
        print(f"ERROR: no output for {part}")
        return 5
    try:
        s3.replace(target, out)                  # only this survey's folder, nothing else in Silver is touched
    except Exception as e:
        print(f"ERROR: upload failed ({type(e).__name__}: {e})")
        return 6
    if batch:
        try:
            s3.write(f'{silver}/_batches/{batch[0]}', batch[1])
        except Exception as e:
            print(f"  WARNING: batch report not written ({type(e).__name__}: {e})")
    print("\nUploaded:")
    for n in sorted(out):
        print(f"  {part}/{n}")

    print("\nDQ vs D2 (roughness, rutting, potholes):")
    if code == DQ_FAILED_EXIT:
        status = 'FAILED'
    else:
        status = 'PASSED' if b',PASS,' in out.get('dq/dq_summary.csv', b'') else 'NOT RUN'
    add_dq_line(s3, silver, part, a, status)
    print(f"Finished in {time.time() - t0:.0f}s (nothing saved on this machine)")
    return 1 if code == DQ_FAILED_EXIT else 0


if __name__ == '__main__':
    sys.exit(run(sys.argv[1:]))
