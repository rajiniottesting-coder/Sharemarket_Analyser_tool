"""
database/track_group.py — v17.24 · Gold picks vs the comparison group

gold_recommendations.track_group is 'GOLD' for every Gold pick (and for every
row logged before v17.24) and 'CONTROL' for stocks that passed every Gold gate
except the DEEP VALUE one. The tracker walks both the same way; everything that
shows, sizes or counts positions uses the Gold rows only.
"""
GOLD, CONTROL = "GOLD", "CONTROL"


def gold_only(conn, alias: str = "r") -> str:
    """SQL condition (starting with AND) that keeps Gold rows only; '' on a
    table from before v17.24, where every row is a Gold row."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(gold_recommendations)")}
    return f" AND COALESCE({alias}.track_group, '') <> '{CONTROL}'" if "track_group" in cols else ""
