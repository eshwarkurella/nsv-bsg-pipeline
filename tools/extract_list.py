"""Bronze to gold for a list of surveys, one after the other. Nothing is written to the database.

    PIPELINE_ENV=<settings file> python tools/extract_list.py <list file> --name <run name>

List file: one survey per line, 'zone phase cycle upc' (tab, space or comma between them), e.g.  D 2 1 N/04008/03004/KA
A survey that stops does not stop the list. Everything is kept in S3, <silver>/_dq/reports/<name>/:
    results.csv       one line per survey (written after every survey)
    logs/<upc>.log    full log of the survey
    dq_report.xlsx    what does not match D2 (tools/dq_report.py), written at the end
Run again with the same name: surveys with result OK are skipped, the others are tried again.
"""
import argparse
import csv
import io
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
from pipeline.settings import load_settings  # noqa: E402
from pipeline.surveys import make_survey  # noqa: E402

COLUMNS = ["upc", "zone", "phase", "cycle", "result", "dq", "ca_limits", "remark"]
LOCKED = "Another pipeline run is in progress"
WAIT_S = 60


def read_list(path):
    """Surveys of the file, each once. A line that is not 'zone phase cycle upc' stops everything before the start."""
    surveys, bad = [], []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), 1):
        parts = re.split(r"[\s,]+", line.strip().strip(","))
        if parts == [""] or parts[0].lower() == "zone":
            continue
        if (len(parts) != 4 or not re.fullmatch(r"[A-Za-z]", parts[0]) or not (parts[1] + parts[2]).isdigit()
                or not re.fullmatch(r"[Nn][/_-]\d{5}[/_-]\d{5}[/_-][A-Za-z]{2}(-[Rr][Cc][Ww])?", parts[3])):
            bad.append(f"  line {n}: {line.strip()}")
            continue
        v = make_survey(*parts)
        if v not in surveys:
            surveys.append(v)
    if bad or not surveys:
        raise SystemExit("Not started. Lines that are not 'zone phase cycle upc':\n" + "\n".join(bad) if bad
                         else f"Not started. No survey in {path}")
    return surveys


def key_of(v):
    return v.upc, v.zone, v.phase, v.cycle


def outcome(code, log):
    """Result columns from the log of run.py."""
    def last(pattern):
        hits = re.findall(pattern, log, flags=re.M)
        return hits[-1].strip() if hits else ""
    remark = ""
    if code:
        lines = log.strip().splitlines()
        remark = last(r"^!! STOPPED: (.*)$") or (lines[-1] if lines else f"exit code {code}")
    if "threshold is in D2 more than once" in log:
        remark = (remark + " CHECK LIMITS: more than one in D2").strip()
    return {"result": "STOPPED" if code else "OK", "dq": last(r"DQ status: (?:[^,\n]*,){4}([^,\n]*)"),
            "ca_limits": last(r"^\s*CA +thresholds: *(.*)$"), "remark": remark}


def run_survey(v):
    """(exit code, log) of bronze to gold; waits while another pipeline run is going."""
    cmd = [sys.executable, "run.py", "--from", "bronze", "--to", "gold", "--zone", v.zone, "--phase", v.phase,
           "--cycle", v.cycle, "--upc", v.upc]
    while True:
        p = subprocess.run(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace")
        if LOCKED not in p.stdout:
            return p.returncode, p.stdout
        print(f"{v.upc} waits for another pipeline run", flush=True)
        time.sleep(WAIT_S)


class Folder:
    """The run's folder in S3."""

    def __init__(self, s3, silver_s3, name):
        self.s3, self.uri = s3, f"{silver_s3.rstrip('/')}/_dq/reports/{name}"
        self.bucket, self.prefix = self.uri[len("s3://"):].split("/", 1)

    def read(self, name):
        """Bytes of a file, None when there is none; any other S3 error stops the program."""
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=f"{self.prefix}/{name}")["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None

    def write(self, name, data):
        self.s3.put_object(Bucket=self.bucket, Key=f"{self.prefix}/{name}", Body=data)

    def results(self):
        data = self.read("results.csv")
        rows = csv.DictReader(io.StringIO(data.decode("utf-8"))) if data else []
        return {(r["upc"], r["zone"], r["phase"], r["cycle"]): r for r in rows}

    def save_results(self, results):
        f = io.StringIO()
        w = csv.DictWriter(f, COLUMNS, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        w.writerows(results.values())
        self.write("results.csv", f.getvalue().encode("utf-8"))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("list", help="survey list: zone phase cycle upc per line")
    p.add_argument("--name", required=True, help="name of the run (folder in S3)")
    a = p.parse_args(argv)
    if not re.fullmatch(r"[\w-]+", a.name):
        raise SystemExit("--name: letters, digits, _ and - only")
    surveys, s = read_list(a.list), load_settings()
    if not s.get("GOLD_SURVEY_ROOT"):
        raise SystemExit("Not started. GOLD_SURVEY_ROOT is not set: gold would go to the shared folder. "
                         "Set PIPELINE_ENV to the settings file that has it.")
    import boto3
    folder = Folder(boto3.client("s3"), s.silver_s3, a.name)
    results = folder.results()
    print(f"{len(surveys)} surveys, {sum(results.get(key_of(v), {}).get('result') == 'OK' for v in surveys)} already done "
          f"| {folder.uri}/", flush=True)
    for n, v in enumerate(surveys, 1):
        head = f"{n}/{len(surveys)} {v.upc} P{v.phase} C{v.cycle}"
        if results.get(key_of(v), {}).get("result") == "OK":
            print(f"{head} already done", flush=True)
            continue
        t0 = time.time()
        code, log = run_survey(v)
        if code == 2:
            print(f"Settings problem, stopped:\n{log}")
            return 2
        r = outcome(code, log)
        results[key_of(v)] = {**dict(zip(COLUMNS, key_of(v))), **r}
        print(f"{datetime.now():%H:%M} {head} {r['result']} | DQ {r['dq'] or '-'} | {(time.time() - t0) / 60:.1f} min"
              + (f" | {r['remark']}" if r["remark"] else ""), flush=True)
        try:
            folder.write(f"logs/{v.upc_code}_P{v.phase}C{v.cycle}.log", log.encode("utf-8"))
            folder.save_results(results)
        except Exception as e:                     # noqa: BLE001 - the next survey saves the whole table again
            print(f"  WARNING: not saved to S3: {type(e).__name__}: {e}", flush=True)
    folder.save_results(results)
    done = [results[key_of(v)] for v in surveys]
    print(f"Finished: {sum(r['result'] == 'OK' for r in done)} OK, {sum(r['result'] != 'OK' for r in done)} stopped")
    import dq_report
    dq_report.main([a.name])
    return 0


if __name__ == "__main__":
    sys.exit(main())
