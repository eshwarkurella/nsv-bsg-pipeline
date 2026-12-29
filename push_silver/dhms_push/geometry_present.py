"""Is the geometry of a road already in the database? Then a push leaves it as it is (push.py).

Geometry is per road, not per survey: geometry_parent has no phase / cycle. So the rows of ANY phase / cycle of the
UPC count, in every form of the id (<UPC>_P1C2_, <UPC>_P1_C2_, <UPC>_geometry_parent) and multi-stretch rows.
Rows marked is_deleted do not count.
"""

from sqlalchemy import text

from .survey import scope_sql, scope_values

TABLES = ("geometry_parent", "geometry_child")


def geometry_in_db(conn, schema: str, upc: str):
    """(state, detail):
       'present'     every geometry_parent row of the UPC has geometry_child rows
       'missing'     no row of the UPC in either table
       'incomplete'  only one of the two, or a parent row without child rows
       'no table'    a geometry table (or its id columns) is not in this database: nothing to compare"""
    def ids(table, col, parent_ids=None):
        cols = [c for (c,) in conn.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"),
            {"s": schema, "t": table})]
        road = {"upc": upc, "phase": None, "cycle": None, "parent_ids": {table: parent_ids or set()}}
        scope = scope_sql(table, cols, road, values=scope_values(conn, schema, table, cols)) if col in cols else None
        if scope is None:
            return None
        active = " AND NOT coalesce(is_deleted, false)" if "is_deleted" in cols else ""
        return {r[0] for r in conn.execute(text(
            f'SELECT DISTINCT "{col}"::text FROM "{schema}"."{table}" WHERE ({scope[0]}){active}'), scope[1])}

    parents = ids("geometry_parent", "id")
    children = None if parents is None else ids("geometry_child", "parent_id", parents)
    if parents is None or children is None:
        return "no table", ""
    if not parents and not children:
        return "missing", ""
    if not parents:
        return "incomplete", f"geometry_child has rows ({', '.join(sorted(children)[:3])}) but geometry_parent has none"
    without = sorted(parents - children)
    if without:
        return "incomplete", f"geometry_parent {', '.join(without[:3])} has no geometry_child rows"
    return "present", ", ".join(sorted(parents)[:3])
