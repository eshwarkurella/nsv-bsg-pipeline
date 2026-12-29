"""Geometry already in the database is not pushed again; missing geometry is pushed; incomplete geometry stops the push."""
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import push  # noqa: E402
from dhms_push import geometry_present  # noqa: E402
from dhms_push.schema import TableDef  # noqa: E402

UPC = "N/01002/01001/GJ"
P11, P12 = "N_01002_01001_GJ_P1C1_geometry_parent", "N_01002_01001_GJ_P1C2_geometry_parent"
OTHER = "N_01002_01002_GJ_P1C1_geometry_parent"


class Result(list):
    def scalar(self):
        return self[0][0] if self else None


class Conn:
    """geometry_parent = [(upc, id, is_deleted)], geometry_child = [(parent_id, is_deleted)]; answers the module's SQL."""

    def __init__(self, parent=(), child=(), tables=True, index=False):
        self.index = index
        self.parent, self.child, self.tables = list(parent), list(child), tables

    def execute(self, sql, p=None):
        s = str(sql)
        if "information_schema" in s:
            cols = {"geometry_parent": ["id", "upc", "is_deleted"], "geometry_child": ["id", "parent_id", "is_deleted"]}
            return Result((c,) for c in (cols.get(p["t"], []) if self.tables else []))
        if "pg_index" in s:
            return Result([(1,)] if self.index else [])                    # no index: conditions stay regular expressions
        if "WITH RECURSIVE" in s:
            return Result({(u,) for u, _, _ in self.parent} if '"geometry_parent"' in s else {(i,) for i, _ in self.child})
        if "SELECT DISTINCT" in s:
            assert "NOT coalesce(is_deleted, false)" in s
            if "scope_values" in p:
                assert "= ANY(:scope_values)" in s
                rows = self.parent if '"geometry_parent"' in s else [(i, i, d) for i, d in self.child]
                return Result({(i,) for v, i, gone in rows if v in p["scope_values"] and not gone})
            if '"geometry_parent"' in s:
                key = lambda u: re.sub("[^0-9a-z]", "", u.lower())
                return Result({(i,) for u, i, gone in self.parent if key(u) == p["upc_key"] and not gone})
            return Result({(i,) for i, gone in self.child if not gone
                           and (re.search(p["scope_value"], i) or i in p.get("scope_ids", ()))})
        return Result([(0,)])

    def rollback(self):
        pass

    close = rollback


@pytest.mark.parametrize("index", [False, True])
@pytest.mark.parametrize("parent, child, state", [
    ([], [], "missing"),
    ([("N/01002/01002/GJ", OTHER, False)], [(OTHER, False)], "missing"),               # another road
    ([(UPC, P11, False)], [(P11, False)], "present"),
    ([("N_01002_01001_GJ", P12, False)], [(P12, False), (P11, False)], "present"),     # another cycle, other spelling
    ([(UPC, "N_09999_01001_GJ_P1C1_geometry_parent", False)], [("N_09999_01001_GJ_P1C1_geometry_parent", False)], "present"),
    ([(UPC, P11, False)], [], "incomplete"),
    ([], [(P12, False)], "incomplete"),                                                # points left without their parent
    ([(UPC, P12, False)], [(P11, False)], "incomplete"),                               # points of another parent only
    ([(UPC, P11, True)], [(P11, True)], "missing"),                                    # disabled survey
    ([(UPC, P11, False)], [(P11, True)], "incomplete"),
])
def test_state(parent, child, state, index):
    assert geometry_present.geometry_in_db(Conn(parent, child, index=index), "public", UPC)[0] == state


def test_no_geometry_table():
    assert geometry_present.geometry_in_db(Conn(tables=False), "public", UPC)[0] == "no table"


def run(monkeypatch, tmp_path, conn, *extra):
    """push.py --apply with the database replaced: (exit code, tables written)."""
    frames = {t: pd.DataFrame({"id": [t], "upc": [UPC], "phase": ["1"], "cycle": ["1"]})
              for t in ("master_roughness_parent", "geometry_parent", "geometry_child")}
    written = []
    engine = SimpleNamespace(connect=lambda: conn, dispose=lambda: None)
    monkeypatch.setattr(push.config, "load_db_settings", lambda *a: SimpleNamespace(
        name="db", schema="public", host="h", master_table="m"))
    monkeypatch.setattr(push.config, "get_engine", lambda db: engine)
    monkeypatch.setattr(push, "silver_folder", lambda s: s)
    monkeypatch.setattr(push, "read_silver", lambda folder, name: (frames.get(name), name))
    monkeypatch.setattr(push, "lookup_ids", lambda *a: {"found": True, "how": "test", "ids": {}, "missing": []})
    monkeypatch.setattr(push, "read_table_def", lambda c, s, t: TableDef(s, t, True, [{"name": "id"}, {"name": "upc"}]))
    monkeypatch.setattr(push, "create_table_sql", lambda t: "")
    monkeypatch.setattr(push, "resolve_foreign_keys", lambda *a: [])
    monkeypatch.setattr(push, "compare", lambda *a, **k: ([], []))
    monkeypatch.setattr(push, "push", lambda e, db, targets, defs, prepared, *a: (
        written.extend(t for t, _, _ in targets if t in prepared), ("PUSHED to db", []))[1])
    monkeypatch.setattr(sys, "argv", ["push.py", "--silver", "x", "--apply", "--out", str(tmp_path / "r"), *extra])
    return push.main(), written


ALL = ["master_roughness_parent", "geometry_parent", "geometry_child"]
THERE = dict(parent=[(UPC, P12, False)], child=[(P12, False)])


def test_push_skips_geometry_that_is_there(monkeypatch, tmp_path, capsys):
    assert run(monkeypatch, tmp_path, Conn(**THERE)) == (0, ["master_roughness_parent"])
    out = capsys.readouterr().out
    assert "Geometry already in db: skipped" in out and out.count("skipped (already in DB)") == 2


def test_push_writes_missing_geometry(monkeypatch, tmp_path):
    assert run(monkeypatch, tmp_path, Conn()) == (0, ALL)


def test_incomplete_geometry_stops_the_survey(monkeypatch, tmp_path, capsys):
    assert run(monkeypatch, tmp_path, Conn(parent=[(UPC, P11, False)])) == (1, [])
    assert "!! Geometry incomplete in db" in capsys.readouterr().out


def test_named_geometry_tables_are_still_replaced(monkeypatch, tmp_path):
    assert run(monkeypatch, tmp_path, Conn(**THERE), "--tables", "geometry_parent,geometry_child") == (0, ALL[1:])
