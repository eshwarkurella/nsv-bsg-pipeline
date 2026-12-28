"""Where push_gold reads the KPI CSVs of a survey: <survey folder>/Latest, or the folder itself."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "push_gold")]
import push_to_db  # noqa: E402
from pipeline import settings, stages  # noqa: E402
from pipeline.surveys import make_survey  # noqa: E402

SURVEY = "s3://b/Gold/Processed_surveys/Zone=D/Phase=2/Cycle=1/UPC=N_04018_03004_CG"


@pytest.mark.parametrize("line, folder", [("", f"{SURVEY}/Latest"), ("RIS_KPI_LATEST_FOLDER=\n", SURVEY)])
def test_folder_from_the_settings_file(tmp_path, monkeypatch, line, folder):
    for k in ("RIS_KPI_LATEST_FOLDER", "GOLD_SURVEY_ROOT", "S3_GOLD_OUTPUT_DIR"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / "prod.env"
    env.write_text("S3_GOLD_OUTPUT_DIR=s3://b/Gold\nGOLD_SURVEY_ROOT=s3://b/Gold/Processed_surveys\n" + line)
    s = settings.Settings(settings.read_env_file(env))
    for step in stages.steps_for("push_gold", s, [make_survey("D", "2", "1", "N/04018/03004/CG")], None):
        with monkeypatch.context() as m:                     # check and write read the same folder
            for k in ("RIS_KPI_LATEST_FOLDER", "S3_GOLD_OUTPUT_DIR"):
                if k in step.env:
                    m.setenv(k, step.env[k])
            assert push_to_db.source_dir() == folder


def test_shared_gold_is_unchanged(monkeypatch):
    monkeypatch.delenv("RIS_KPI_LATEST_FOLDER", raising=False)
    monkeypatch.setenv("S3_GOLD_OUTPUT_DIR", "s3://b/Gold/")
    assert push_to_db.source_dir() == "s3://b/Gold/Latest"
