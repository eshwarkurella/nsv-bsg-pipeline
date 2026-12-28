"""Which tables a DLM push touches: roughness, rutting, pothole and geometry; never cracking / ravelling by default."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dhms_push import config  # noqa: E402


def test_cracking_and_ravelling_are_left_out():
    targets = config.push_targets()
    assert {t[2] for t in targets} == {"Roughness", "Rutting", "Pothole", "Geometry"}
    assert [t[0] for t in targets] == [
        "master_roughness_parent", "master_rutting_parent", "master_pothole", "geometry_parent",
        "master_roughness_as_per_ca", "master_roughness_child_10m", "master_rutting_as_per_ca",
        "master_rutting_child_10m", "geometry_child"]


def test_named_tables_are_still_pushed():
    assert [t[0] for t in config.push_targets({"master_cracking_as_per_ca", "master_pothole"})] == [
        "master_cracking_as_per_ca", "master_pothole"]
