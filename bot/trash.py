"""The trash (corbeille): recoverable deletes for game data.

WHAT: move_to_trash() deletes a row but first SNAPSHOTS it together with
everything SQLite's FK cascade would take down with it, and the links an
ON DELETE SET NULL would cut. restore() puts the snapshot back with the
original ids. list_pending() lists what can still be restored.

WHY generic (driven by PRAGMA foreign_key_list, no table list here): the
cascade graph of this schema is deep (entity -> aliases, mentions, relations,
notes, favorites, map pawns, memory links...) and grows with each migration. A
hand-written list would miss the next table and silently lose its rows on
restore. Reading the FK graph keeps the snapshot exactly equal to what the
DELETE removes.

HOW:
  - snapshot = depth-first walk from the root row: parents are listed before
    their children (so plain order is a valid insert order), each row once.
  - restore runs in ONE transaction with `PRAGMA defer_foreign_keys = ON`, so a
    row with two parents in the snapshot (a relation between two deleted
    entities) is checked at COMMIT, not at insert. Any failure (e.g. the
    pipeline re-created an entity with the same unique name meanwhile) rolls
    everything back and is reported — never a half-restore.
  - original ids are re-inserted: AUTOINCREMENT never reuses an id, so they are
    free, and every reference to them (notes, memories...) stays correct.
"""

from __future__ import annotations

import base64
import json
import sqlite3


# --------------------------------------------------------------------------- #
# Schema introspection
# --------------------------------------------------------------------------- #

def _pk_cols(conn: sqlite3.Connection, table: str) -> list[str]:
    """Primary-key columns of [table] in key order; [] = rowid table."""
    cols = [(r[5], r[1]) for r in conn.execute(f"PRAGMA table_info({table})") if r[5]]
    return [name for _, name in sorted(cols)]


def _children(conn: sqlite3.Connection, table: str) -> list[tuple[str, str, str, str]]:
    """Every (child_table, child_col, parent_col, on_delete) referencing [table]."""
    out = []
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for child in tables:
        for fk in conn.execute(f"PRAGMA foreign_key_list({child})"):
            # fk: (id, seq, table, from, to, on_update, on_delete, match)
            if fk[2] == table:
                out.append((child, fk[3], fk[4] or "id", (fk[6] or "").upper()))
    return out


def _encode(v):
    """JSON-safe value (BLOBs, e.g. map assets, are base64-wrapped)."""
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"__b64__": base64.b64encode(bytes(v)).decode("ascii")}
    return v


def _decode(v):
    if isinstance(v, dict) and "__b64__" in v:
        return base64.b64decode(v["__b64__"])
    return v


# --------------------------------------------------------------------------- #
# Snapshot
# --------------------------------------------------------------------------- #

def snapshot(conn: sqlite3.Connection, table: str, where: dict) -> dict:
    """Snapshot the rows of [table] matching [where] plus their FK cascade.

    Returns {"rows": [...], "nulls": [...]} (see migration 045 for the format).
    """
    rows: list[dict] = []
    nulls: list[dict] = []
    seen: set[tuple] = set()
    children_cache: dict[str, list] = {}

    def children(t: str):
        if t not in children_cache:
            children_cache[t] = _children(conn, t)
        return children_cache[t]

    def walk(t: str, cond: dict) -> None:
        pk = _pk_cols(conn, t)
        sel = "rowid AS __rowid__, *" if not pk else "*"
        clause = " AND ".join(f"{c} = ?" for c in cond)
        cur = conn.execute(f"SELECT {sel} FROM {t} WHERE {clause}", list(cond.values()))
        names = [d[0] for d in cur.description]
        for raw in cur.fetchall():
            row = dict(zip(names, raw))
            key = (t,) + (tuple(row[c] for c in pk) if pk else (row["__rowid__"],))
            if key in seen:
                continue
            seen.add(key)
            if not pk:  # keep the rowid so the restore re-creates the same row
                row["rowid"] = row.pop("__rowid__")
            rows.append({"table": t, "row": {k: _encode(v) for k, v in row.items()}})
            for child, col, parent_col, action in children(t):
                value = row.get(parent_col)
                if value is None:
                    continue
                if action == "CASCADE":
                    walk(child, {col: value})
                elif action == "SET NULL":
                    cpk = _pk_cols(conn, child) or ["rowid"]
                    for k in conn.execute(
                        f"SELECT {', '.join(cpk)} FROM {child} WHERE {col} = ?", (value,)
                    ).fetchall():
                        nulls.append({"table": child, "key": dict(zip(cpk, k)),
                                      "column": col, "value": value})

    walk(table, where)
    return {"rows": rows, "nulls": nulls}


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def move_to_trash(conn: sqlite3.Connection, *, kind: str, label: str, table: str,
                  where: dict, reason: str | None = None, deleted_by: str = "agent",
                  extra: list[tuple[str, dict]] | None = None) -> int:
    """Snapshot then delete the row(s) of [table] matching [where]. Returns the trash id.

    [extra]: other (table, where) sets deleted together with the root that no
    FK links to it — e.g. a civ's Discord raw messages (linked by channel id).
    They are snapshotted (with their own cascade) into the same trash item, so
    one restore brings everything back.
    Snapshot + trash row + DELETEs are committed together: a crash in between
    can never delete without having kept the copy.
    """
    snap = snapshot(conn, table, where)
    if not snap["rows"]:
        raise LookupError("nothing to delete")
    for x_table, x_where in extra or []:
        x = snapshot(conn, x_table, x_where)
        snap["rows"] += x["rows"]
        snap["nulls"] += x["nulls"]
    try:
        cur = conn.execute(
            "INSERT INTO trash_items (kind, label, root_table, payload, reason, deleted_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (kind, label, table, json.dumps(snap, ensure_ascii=False), reason, deleted_by),
        )
        for d_table, d_where in [(table, where), *(extra or [])]:
            clause = " AND ".join(f"{c} = ?" for c in d_where)
            conn.execute(f"DELETE FROM {d_table} WHERE {clause}", list(d_where.values()))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return cur.lastrowid


class RestoreError(Exception):
    """A restore that could not be applied (nothing was changed)."""


def restore(conn: sqlite3.Connection, trash_id: int) -> dict:
    """Re-insert trash item [trash_id]. Returns the trash row as a dict.

    Raises RestoreError (with a French, GM-readable message) when the item does
    not exist, was already restored, or conflicts with the current data.
    """
    item = conn.execute(
        "SELECT id, kind, label, payload, restored_at FROM trash_items WHERE id = ?",
        (trash_id,),
    ).fetchone()
    if item is None:
        raise RestoreError(f"Élément de corbeille #{trash_id} introuvable.")
    if item[4] is not None:
        raise RestoreError(f"L'élément #{trash_id} est déjà restauré (le {item[4]}).")
    snap = json.loads(item[3])

    conn.commit()  # close any implicit transaction before we open ours
    try:
        conn.execute("BEGIN")
        conn.execute("PRAGMA defer_foreign_keys = ON")
        for entry in snap["rows"]:
            row = {k: _decode(v) for k, v in entry["row"].items()}
            cols = list(row)
            conn.execute(
                f"INSERT INTO {entry['table']} ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})",
                [row[c] for c in cols],
            )
        for n in snap["nulls"]:
            # Re-link only if the row still exists and nobody re-pointed it since.
            clause = " AND ".join(f"{c} = ?" for c in n["key"])
            conn.execute(
                f"UPDATE {n['table']} SET {n['column']} = ? "
                f"WHERE {clause} AND {n['column']} IS NULL",
                [n["value"], *n["key"].values()],
            )
        conn.execute(
            "UPDATE trash_items SET restored_at = datetime('now') WHERE id = ?", (trash_id,))
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise RestoreError(
            f"Restauration impossible (conflit avec les données actuelles : {exc}). "
            "Rien n'a été modifié — un élément du même nom a probablement été recréé "
            "depuis (par exemple par une synchro)."
        ) from exc
    except Exception:
        conn.rollback()
        raise
    return {"id": item[0], "kind": item[1], "label": item[2]}


def list_pending(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """Trash items not yet restored, newest first."""
    rows = conn.execute(
        "SELECT id, kind, label, reason, deleted_by, deleted_at, payload FROM trash_items "
        "WHERE restored_at IS NULL ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    out = []
    for r in rows:
        snap = json.loads(r[6])
        out.append({
            "id": r[0], "kind": r[1], "label": r[2], "reason": r[3],
            "deleted_by": r[4], "deleted_at": r[5],
            # How much the delete took down with it — shown so the GM sees the stakes.
            "rows": len(snap["rows"]),
        })
    return out
