"""Agent data editing: create / update / delete game data, deletes go to the trash.

WHAT: the backend of the agent tools createData / updateData / deleteData /
listTrash / restoreData. One module, one spec per data KIND:

  kind            create  update  delete   target (how the agent designates it)
  entity            x       x       x      name (+civName) | id
  alias             x               x      entity + alias
  entityRelation    x       x       x      source + target (+type)
  subject           x       x       x      id (shown as #N by the read tools)
  note              x       x       x      id (shown as [#N] by the read tools)
  civRelation       x       x       x      sourceCiv + targetCiv (update = upsert)
  civAlias          x               x      alias
  turn                      x              civName + turnNumber

WHY targets by NAME: the read tools show names, not row ids (except subjects,
notes and trash items). Designating by name is what the GM says ("corrige la
description de l'Argile Vivante"); an ambiguous name is refused with the
candidates listed, never guessed.

WHY every edit sets a lock: the pipeline re-profiles entities, rebuilds
relations and re-detects subject resolutions at each sync. Without a lock the
next sync silently undoes what the GM asked for. Locks used:
  entity / turn / subject -> gm_fields (JSON list of protected fields)
  entityRelation / civRelation / civAlias -> gm_lock = 1

WHY deletes never destroy: see bot/trash.py — the row and its whole FK cascade
are snapshotted and restorable. Turns and civilizations cannot be deleted by the
agent: a turn/civ delete cascades over most of the database.

Every function returns a short French Markdown line for the agent (and, through
it, the GM). Errors are returned as text (the agent reads them), never raised.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from . import trash

# Entity types offered to the agent. The ontology is profile-aware (civ/novel),
# so types already present in the DB are accepted too (see _valid_entity_type).
DEFAULT_ENTITY_TYPES = (
    "person", "place", "technology", "institution", "resource", "creature",
    "event", "civilization", "caste", "belief",
)
SUBJECT_DIRECTIONS = ("mj_to_pj", "pj_to_mj")
SUBJECT_CATEGORIES = ("choice", "question", "initiative", "request")
SUBJECT_STATUSES = ("open", "resolved", "superseded", "abandoned")
CIV_OPINIONS = ("allied", "friendly", "neutral", "suspicious", "hostile", "unknown")

# Fields each kind accepts, per operation. Anything else is refused with this
# list, so the agent can correct itself in one step.
FIELDS = {
    "entity": {
        "create": ("name", "type", "civName", "description", "tags"),
        "update": ("name", "type", "description", "tags", "disabled"),
    },
    "alias": {"create": ("entity", "alias", "civName")},
    "entityRelation": {
        "create": ("source", "target", "type", "description", "civName"),
        "update": ("type", "description", "active"),
    },
    "subject": {
        "create": ("civName", "title", "description", "direction", "category",
                   "status", "tags", "turnNumber"),
        "update": ("title", "description", "direction", "category", "status", "tags"),
    },
    "note": {
        "create": ("title", "content", "pinned", "entity", "subjectId", "civName",
                   "turnNumber"),
        "update": ("title", "content", "pinned"),
    },
    "civRelation": {
        "create": ("sourceCiv", "targetCiv", "opinion", "description", "treaties"),
        "update": ("opinion", "description", "treaties"),
    },
    "civAlias": {"create": ("civName", "alias")},
    "turn": {"update": ("title", "summary")},
}
DELETABLE = ("entity", "alias", "entityRelation", "subject", "note", "civRelation", "civAlias")
KINDS = tuple(FIELDS)


class EditError(Exception):
    """A refused edit — its message is returned to the agent as is."""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _now() -> str:
    return datetime.now().isoformat()


def _check_kind(kind: str, op: str) -> None:
    if kind not in FIELDS:
        raise EditError(f"Type inconnu « {kind} ». Types possibles : {', '.join(KINDS)}.")
    if op == "delete":
        if kind not in DELETABLE:
            raise EditError(
                f"Suppression impossible pour « {kind} » (un {kind} supprimé emporterait "
                f"une grande partie de la base). Supprimables : {', '.join(DELETABLE)}.")
        return
    if op not in FIELDS[kind]:
        ops = ", ".join(FIELDS[kind])
        raise EditError(f"« {kind} » ne supporte pas {op} (seulement : {ops}).")


def _check_fields(kind: str, op: str, fields: dict) -> None:
    allowed = FIELDS[kind][op]
    unknown = [k for k in fields if k not in allowed]
    if unknown:
        raise EditError(
            f"Champ(s) non modifiable(s) pour {kind} ({op}) : {', '.join(unknown)}. "
            f"Champs possibles : {', '.join(allowed)}.")
    if op == "update" and not fields:
        raise EditError(f"Aucun champ à modifier. Champs possibles : {', '.join(allowed)}.")


def _enum(value, allowed: tuple, what: str) -> str:
    v = str(value).strip().lower()
    if v not in allowed:
        raise EditError(f"{what} invalide « {value} ». Valeurs possibles : {', '.join(allowed)}.")
    return v


def _str_list(value, what: str) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise EditError(f"{what} doit être une liste de textes.")
    return [str(v).strip() for v in value if str(v).strip()]


def _add_gm_fields(conn, table: str, row_id: int, names: set[str]) -> None:
    """Union [names] into the row's gm_fields JSON lock list."""
    if not names:
        return
    raw = conn.execute(f"SELECT gm_fields FROM {table} WHERE id = ?", (row_id,)).fetchone()
    current: set[str] = set()
    if raw and raw[0]:
        try:
            current = set(json.loads(raw[0]))
        except (TypeError, json.JSONDecodeError):
            current = set()
    conn.execute(f"UPDATE {table} SET gm_fields = ? WHERE id = ?",
                 (json.dumps(sorted(current | names)), row_id))


def _civ(conn, name) -> tuple[int, str]:
    """Resolve a civ name (fuzzy, via the shared resolver) -> (id, name)."""
    from .tools import resolve_civ_name
    if not name:
        raise EditError("civName est requis.")
    res = resolve_civ_name(conn, str(name))
    if "error" in res:
        raise EditError(res["error"])
    return res["civ"]["id"], res["civ"]["name"]


def _entity(conn, name=None, civ_name=None, entity_id=None) -> tuple[int, str]:
    """Resolve ONE entity: id, else exact name, else exact alias, else a unique
    partial match. Ambiguity is refused with the candidates, never guessed."""
    if entity_id is not None:
        row = conn.execute("SELECT id, canonical_name FROM entity_entities WHERE id = ?",
                           (int(entity_id),)).fetchone()
        if not row:
            raise EditError(f"Entité #{entity_id} introuvable.")
        return row[0], row[1]
    if not name:
        raise EditError("Précise l'entité (name, ou id).")
    civ_sql, civ_params = "", []
    if civ_name:
        civ_sql, civ_params = " AND e.civ_id = ?", [_civ(conn, civ_name)[0]]
    base = "SELECT DISTINCT e.id, e.canonical_name, c.name FROM entity_entities e " \
           "LEFT JOIN civ_civilizations c ON c.id = e.civ_id "
    attempts = (
        ("WHERE LOWER(e.canonical_name) = LOWER(?)", [name]),
        ("JOIN entity_aliases a ON a.entity_id = e.id WHERE LOWER(a.alias) = LOWER(?)", [name]),
        ("WHERE e.canonical_name LIKE ?", [f"%{name}%"]),
    )
    for where, params in attempts:
        rows = conn.execute(base + where + civ_sql + " LIMIT 10", params + civ_params).fetchall()
        if len(rows) == 1:
            return rows[0][0], rows[0][1]
        if len(rows) > 1:
            cands = "; ".join(f"{r[1]} (id {r[0]}, {r[2] or 'sans civ'})" for r in rows)
            raise EditError(f"« {name} » est ambigu : {cands}. Précise civName ou id.")
    raise EditError(f"Entité « {name} » introuvable.")


def _turn(conn, civ_name, turn_number) -> tuple[int, int, str]:
    civ_id, civ = _civ(conn, civ_name)
    if turn_number is None:
        raise EditError("turnNumber est requis.")
    row = conn.execute("SELECT id FROM turn_turns WHERE civ_id = ? AND turn_number = ?",
                       (civ_id, int(turn_number))).fetchone()
    if not row:
        raise EditError(f"Tour {turn_number} de {civ} introuvable.")
    return row[0], civ_id, civ


def _relation(conn, target: dict) -> tuple[int, str]:
    src_id, src = _entity(conn, target.get("source"), target.get("civName"))
    tgt_id, tgt = _entity(conn, target.get("target"), target.get("civName"))
    sql = ("SELECT id, relation_type FROM entity_relations "
           "WHERE source_entity_id = ? AND target_entity_id = ?")
    params: list = [src_id, tgt_id]
    if target.get("type"):
        sql += " AND relation_type = ?"
        params.append(str(target["type"]).strip().lower())
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        raise EditError(f"Aucune relation {src} → {tgt}"
                        + (f" de type {target['type']}" if target.get("type") else "") + ".")
    if len(rows) > 1:
        types = ", ".join(sorted({r[1] for r in rows}))
        raise EditError(f"Plusieurs relations {src} → {tgt} ({types}) : précise type.")
    return rows[0][0], f"{src} —{rows[0][1]}→ {tgt}"


def _civ_pair(conn, target: dict) -> tuple[int, int, str]:
    a, an = _civ(conn, target.get("sourceCiv"))
    b, bn = _civ(conn, target.get("targetCiv"))
    if a == b:
        raise EditError("sourceCiv et targetCiv doivent être deux civs différentes.")
    return a, b, f"{an} → {bn}"


# --------------------------------------------------------------------------- #
# CREATE
# --------------------------------------------------------------------------- #

def create(conn: sqlite3.Connection, kind: str, fields: dict) -> str:
    _check_kind(kind, "create")
    _check_fields(kind, "create", fields)
    f = fields

    if kind == "entity":
        name = str(f.get("name") or "").strip()
        if not name:
            raise EditError("name est requis.")
        etype = str(f.get("type") or "").strip().lower()
        if not etype:
            raise EditError(f"type est requis ({', '.join(DEFAULT_ENTITY_TYPES)}).")
        known = set(DEFAULT_ENTITY_TYPES) | {r[0] for r in conn.execute(
            "SELECT DISTINCT entity_type FROM entity_entities")}
        if etype not in known:
            raise EditError(f"type invalide « {etype} ». Valeurs possibles : {', '.join(sorted(known))}.")
        civ_id, civ = (None, None)
        if f.get("civName"):
            civ_id, civ = _civ(conn, f["civName"])
        tags = _str_list(f["tags"], "tags") if "tags" in f else None
        try:
            cur = conn.execute(
                "INSERT INTO entity_entities (canonical_name, entity_type, civ_id, description, tags) "
                "VALUES (?, ?, ?, ?, ?)",
                (name, etype, civ_id, f.get("description"),
                 json.dumps(tags, ensure_ascii=False) if tags is not None else None))
        except sqlite3.IntegrityError:
            raise EditError(f"L'entité « {name} » existe déjà{' pour ' + civ if civ else ''}.")
        # Protect what the GM gave from the next re-profiling.
        _add_gm_fields(conn, "entity_entities", cur.lastrowid,
                       {"canonical_name"} | ({"description"} if f.get("description") else set())
                       | ({"tags"} if tags is not None else set()))
        conn.commit()
        return f"✅ Entité créée : **{name}** ({etype}{', ' + civ if civ else ''}) — id {cur.lastrowid}."

    if kind == "alias":
        eid, ename = _entity(conn, f.get("entity"), f.get("civName"))
        alias = str(f.get("alias") or "").strip()
        if not alias:
            raise EditError("alias est requis.")
        try:
            conn.execute("INSERT INTO entity_aliases (entity_id, alias) VALUES (?, ?)", (eid, alias))
        except sqlite3.IntegrityError:
            raise EditError(f"« {alias} » est déjà un alias de {ename}.")
        conn.commit()
        return f"✅ Alias ajouté : **{alias}** → {ename}."

    if kind == "entityRelation":
        src_id, src = _entity(conn, f.get("source"), f.get("civName"))
        tgt_id, tgt = _entity(conn, f.get("target"), f.get("civName"))
        rtype = str(f.get("type") or "").strip().lower()
        if not rtype:
            raise EditError("type est requis (ex : allied_with, controls, produces, member_of).")
        if conn.execute("SELECT 1 FROM entity_relations WHERE source_entity_id = ? "
                        "AND target_entity_id = ? AND relation_type = ?",
                        (src_id, tgt_id, rtype)).fetchone():
            raise EditError(f"La relation {src} —{rtype}→ {tgt} existe déjà (utilise updateData).")
        conn.execute("INSERT INTO entity_relations (source_entity_id, target_entity_id, "
                     "relation_type, description, gm_lock) VALUES (?, ?, ?, ?, 1)",
                     (src_id, tgt_id, rtype, f.get("description")))
        conn.commit()
        return f"✅ Relation créée : {src} —{rtype}→ {tgt}."

    if kind == "subject":
        civ_id, civ = _civ(conn, f.get("civName"))
        title = str(f.get("title") or "").strip()
        if not title:
            raise EditError("title est requis.")
        direction = _enum(f.get("direction", "mj_to_pj"), SUBJECT_DIRECTIONS, "direction")
        category = _enum(f.get("category", "question"), SUBJECT_CATEGORIES, "category")
        status = _enum(f.get("status", "open"), SUBJECT_STATUSES, "status")
        tags = _str_list(f.get("tags", []), "tags")
        turn_id = None
        if f.get("turnNumber") is not None:
            turn_id = _turn(conn, civ, f["turnNumber"])[0]
        now = _now()
        cur = conn.execute(
            "INSERT INTO subject_subjects (civ_id, source_turn_id, direction, title, description, "
            "category, status, tags, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (civ_id, turn_id, direction, title, f.get("description"), category, status,
             json.dumps(tags, ensure_ascii=False), now, now))
        _add_gm_fields(conn, "subject_subjects", cur.lastrowid, {"title", "description", "status"})
        conn.commit()
        return f"✅ Sujet créé : **#{cur.lastrowid} {title}** ({civ}, {category}, {status})."

    if kind == "note":
        title = str(f.get("title") or "").strip()
        content = str(f.get("content") or "").strip()
        if not title and not content:
            raise EditError("title ou content est requis.")
        entity_id = subject_id = turn_id = civ_id = None
        where = "note libre"
        if f.get("entity"):
            entity_id, en = _entity(conn, f["entity"], f.get("civName"))
            where = f"sur {en}"
        elif f.get("subjectId") is not None:
            subject_id = int(f["subjectId"])
            if not conn.execute("SELECT 1 FROM subject_subjects WHERE id = ?", (subject_id,)).fetchone():
                raise EditError(f"Sujet #{subject_id} introuvable.")
            where = f"sur le sujet #{subject_id}"
        elif f.get("turnNumber") is not None:
            turn_id, _, civ = _turn(conn, f.get("civName"), f["turnNumber"])
            where = f"sur le tour {f['turnNumber']} de {civ}"
        elif f.get("civName"):
            civ_id, civ = _civ(conn, f["civName"])
            where = f"sur {civ}"
        cur = conn.execute(
            "INSERT INTO notes (entity_id, subject_id, turn_id, civ_id, title, content, pinned, note_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'gm')",
            (entity_id, subject_id, turn_id, civ_id, title, content, 1 if f.get("pinned") else 0))
        conn.commit()
        return f"✅ Note créée ({where}) — id {cur.lastrowid}."

    if kind == "civRelation":
        return _upsert_civ_relation(conn, {"sourceCiv": f.get("sourceCiv"),
                                           "targetCiv": f.get("targetCiv")},
                                    {k: v for k, v in f.items() if k not in ("sourceCiv", "targetCiv")})

    if kind == "civAlias":
        civ_id, civ = _civ(conn, f.get("civName"))
        alias = str(f.get("alias") or "").strip()
        if not alias:
            raise EditError("alias est requis.")
        try:
            conn.execute("INSERT INTO civ_aliases (civ_id, alias_name, gm_lock) VALUES (?, ?, 1)",
                         (civ_id, alias))
        except sqlite3.IntegrityError:
            raise EditError(f"L'alias « {alias} » est déjà attribué à une civ.")
        conn.commit()
        return f"✅ Alias de civ ajouté : **{alias}** → {civ}."

    raise EditError(f"create non géré pour {kind}.")  # pragma: no cover


# --------------------------------------------------------------------------- #
# UPDATE
# --------------------------------------------------------------------------- #

def _upsert_civ_relation(conn, target: dict, f: dict) -> str:
    a, b, label = _civ_pair(conn, target)
    sets, params, changed = [], [], []
    if "opinion" in f:
        sets.append("opinion = ?"); params.append(_enum(f["opinion"], CIV_OPINIONS, "opinion"))
        changed.append("opinion")
    if "description" in f:
        sets.append("description = ?"); params.append(f["description"]); changed.append("description")
    if "treaties" in f:
        sets.append("treaties = ?")
        params.append(json.dumps(_str_list(f["treaties"], "treaties"), ensure_ascii=False))
        changed.append("traités")
    existing = conn.execute("SELECT id FROM civ_relations WHERE source_civ_id = ? AND target_civ_id = ?",
                            (a, b)).fetchone()
    if existing:
        sets += ["gm_lock = 1", "updated_at = datetime('now')"]
        conn.execute(f"UPDATE civ_relations SET {', '.join(sets)} WHERE id = ?", (*params, existing[0]))
        verb = "modifiée"
    else:
        cols = [s.split(" = ")[0] for s in sets] + ["source_civ_id", "target_civ_id", "gm_lock"]
        conn.execute(f"INSERT INTO civ_relations ({', '.join(cols)}) VALUES "
                     f"({', '.join('?' * len(cols))})", (*params, a, b, 1))
        verb = "créée"
    conn.commit()
    return f"✅ Relation entre civs {verb} : {label}" + (f" ({', '.join(changed)})" if changed else "") \
        + " — verrouillée contre la synchro."


def update(conn: sqlite3.Connection, kind: str, target: dict, fields: dict) -> str:
    _check_kind(kind, "update")
    _check_fields(kind, "update", fields)
    f, t = fields, target or {}

    if kind == "entity":
        eid, ename = _entity(conn, t.get("name"), t.get("civName"), t.get("id"))
        sets, params, locks = [], [], set()
        if "name" in f:
            new = str(f["name"]).strip()
            if not new:
                raise EditError("name ne peut pas être vide.")
            sets.append("canonical_name = ?"); params.append(new); locks.add("canonical_name")
        if "type" in f:
            sets.append("entity_type = ?"); params.append(str(f["type"]).strip().lower())
        if "description" in f:
            sets.append("description = ?"); params.append(f["description"]); locks.add("description")
        if "tags" in f:
            sets.append("tags = ?")
            params.append(json.dumps(_str_list(f["tags"], "tags"), ensure_ascii=False))
            locks.add("tags")
        if "disabled" in f:
            off = bool(f["disabled"])
            sets += ["disabled = ?", "disabled_at = ?"]
            params += [1 if off else 0, _now() if off else None]
        sets.append("updated_at = datetime('now')")
        try:
            conn.execute(f"UPDATE entity_entities SET {', '.join(sets)} WHERE id = ?", (*params, eid))
        except sqlite3.IntegrityError:
            raise EditError(f"Une autre entité s'appelle déjà « {f.get('name')} » dans cette civ.")
        if "name" in f and str(f["name"]).strip() != ename:
            # Keep the old name findable (mentions in past turns still use it).
            conn.execute("INSERT OR IGNORE INTO entity_aliases (entity_id, alias) VALUES (?, ?)",
                         (eid, ename))
        _add_gm_fields(conn, "entity_entities", eid, locks)
        conn.commit()
        return f"✅ Entité **{f.get('name', ename)}** modifiée ({', '.join(f)})."

    if kind == "entityRelation":
        rid, label = _relation(conn, t)
        sets, params = ["gm_lock = 1"], []
        if "type" in f:
            sets.append("relation_type = ?"); params.append(str(f["type"]).strip().lower())
        if "description" in f:
            sets.append("description = ?"); params.append(f["description"])
        if "active" in f:
            sets.append("is_active = ?"); params.append(1 if f["active"] else 0)
        conn.execute(f"UPDATE entity_relations SET {', '.join(sets)} WHERE id = ?", (*params, rid))
        conn.commit()
        return f"✅ Relation {label} modifiée ({', '.join(f)}) — verrouillée contre la synchro."

    if kind == "subject":
        sid = t.get("id")
        if sid is None or not conn.execute("SELECT 1 FROM subject_subjects WHERE id = ?",
                                           (int(sid),)).fetchone():
            raise EditError(f"Sujet #{sid} introuvable (target.id = le numéro #N du sujet).")
        sid = int(sid)
        sets, params = ["updated_at = ?"], [_now()]
        for key, allowed in (("direction", SUBJECT_DIRECTIONS), ("category", SUBJECT_CATEGORIES),
                             ("status", SUBJECT_STATUSES)):
            if key in f:
                sets.append(f"{key} = ?"); params.append(_enum(f[key], allowed, key))
        for key in ("title", "description"):
            if key in f:
                sets.append(f"{key} = ?"); params.append(f[key])
        if "tags" in f:
            sets.append("tags = ?")
            params.append(json.dumps(_str_list(f["tags"], "tags"), ensure_ascii=False))
        conn.execute(f"UPDATE subject_subjects SET {', '.join(sets)} WHERE id = ?", (*params, sid))
        _add_gm_fields(conn, "subject_subjects", sid, set(f) & {"title", "description", "status"})
        conn.commit()
        return f"✅ Sujet #{sid} modifié ({', '.join(f)})."

    if kind == "note":
        nid = t.get("id")
        if nid is None or not conn.execute("SELECT 1 FROM notes WHERE id = ?", (int(nid),)).fetchone():
            raise EditError(f"Note #{nid} introuvable (target.id = le numéro [#N] de la note).")
        sets, params = ["updated_at = datetime('now')"], []
        for key in ("title", "content"):
            if key in f:
                sets.append(f"{key} = ?"); params.append(f[key])
        if "pinned" in f:
            sets.append("pinned = ?"); params.append(1 if f["pinned"] else 0)
        conn.execute(f"UPDATE notes SET {', '.join(sets)} WHERE id = ?", (*params, int(nid)))
        conn.commit()
        return f"✅ Note #{nid} modifiée ({', '.join(f)})."

    if kind == "civRelation":
        return _upsert_civ_relation(conn, t, f)

    if kind == "turn":
        tid, _, civ = _turn(conn, t.get("civName"), t.get("turnNumber"))
        sets, params = [], []
        for key in ("title", "summary"):
            if key in f:
                sets.append(f"{key} = ?"); params.append(f[key])
        conn.execute(f"UPDATE turn_turns SET {', '.join(sets)} WHERE id = ?", (*params, tid))
        _add_gm_fields(conn, "turn_turns", tid, set(f))
        conn.commit()
        return f"✅ Tour {t.get('turnNumber')} de {civ} modifié ({', '.join(f)})."

    raise EditError(f"update non géré pour {kind}.")  # pragma: no cover


# --------------------------------------------------------------------------- #
# DELETE (-> trash)
# --------------------------------------------------------------------------- #

def delete(conn: sqlite3.Connection, kind: str, target: dict, reason: str | None = None) -> str:
    _check_kind(kind, "delete")
    t = target or {}

    if kind == "entity":
        eid, ename = _entity(conn, t.get("name"), t.get("civName"), t.get("id"))
        civ = conn.execute("SELECT c.name FROM entity_entities e LEFT JOIN civ_civilizations c "
                           "ON c.id = e.civ_id WHERE e.id = ?", (eid,)).fetchone()[0]
        label, table, where = f"Entité « {ename} »" + (f" ({civ})" if civ else ""), \
            "entity_entities", {"id": eid}
    elif kind == "alias":
        eid, ename = _entity(conn, t.get("entity"), t.get("civName"), t.get("entityId"))
        alias = str(t.get("alias") or "").strip()
        row = conn.execute("SELECT id FROM entity_aliases WHERE entity_id = ? AND LOWER(alias) = LOWER(?)",
                           (eid, alias)).fetchone()
        if not row:
            raise EditError(f"« {alias} » n'est pas un alias de {ename}.")
        label, table, where = f"Alias « {alias} » de {ename}", "entity_aliases", {"id": row[0]}
    elif kind == "entityRelation":
        rid, rlabel = _relation(conn, t)
        label, table, where = f"Relation {rlabel}", "entity_relations", {"id": rid}
    elif kind == "subject":
        row = conn.execute("SELECT id, title FROM subject_subjects WHERE id = ?",
                           (int(t.get("id") or 0),)).fetchone()
        if not row:
            raise EditError(f"Sujet #{t.get('id')} introuvable.")
        label, table, where = f"Sujet #{row[0]} « {row[1]} »", "subject_subjects", {"id": row[0]}
    elif kind == "note":
        row = conn.execute("SELECT id, title FROM notes WHERE id = ?", (int(t.get("id") or 0),)).fetchone()
        if not row:
            raise EditError(f"Note #{t.get('id')} introuvable.")
        label, table, where = f"Note #{row[0]} « {row[1] or '(sans titre)'} »", "notes", {"id": row[0]}
    elif kind == "civRelation":
        a, b, plabel = _civ_pair(conn, t)
        row = conn.execute("SELECT id FROM civ_relations WHERE source_civ_id = ? AND target_civ_id = ?",
                           (a, b)).fetchone()
        if not row:
            raise EditError(f"Aucune relation {plabel}.")
        label, table, where = f"Relation entre civs {plabel}", "civ_relations", {"id": row[0]}
    else:  # civAlias
        alias = str(t.get("alias") or "").strip()
        row = conn.execute("SELECT a.id, c.name FROM civ_aliases a JOIN civ_civilizations c "
                           "ON c.id = a.civ_id WHERE LOWER(a.alias_name) = LOWER(?)", (alias,)).fetchone()
        if not row:
            raise EditError(f"Alias de civ « {alias} » introuvable.")
        label, table, where = f"Alias de civ « {alias} » ({row[1]})", "civ_aliases", {"id": row[0]}

    tid = trash.move_to_trash(conn, kind=kind, label=label, table=table, where=where, reason=reason)
    # Tell how much the delete took down with it (aliases, mentions, notes...).
    pending = [i for i in trash.list_pending(conn, limit=1) if i["id"] == tid]
    extra = pending[0]["rows"] - 1 if pending else 0
    tail = f" (avec {extra} élément(s) lié(s))" if extra > 0 else ""
    return (f"🗑️ {label} mis à la corbeille #{tid}{tail}. "
            f"Restaurable avec restoreData(trashId={tid}).")


# --------------------------------------------------------------------------- #
# TRASH
# --------------------------------------------------------------------------- #

def list_trash(conn: sqlite3.Connection, limit: int = 30) -> str:
    items = trash.list_pending(conn, limit=limit)
    if not items:
        return "La corbeille est vide."
    lines = ["# Corbeille (restaurable avec restoreData)", ""]
    for i in items:
        linked = f", +{i['rows'] - 1} lié(s)" if i["rows"] > 1 else ""
        why = f" — {i['reason']}" if i["reason"] else ""
        lines.append(f"- **#{i['id']}** {i['label']} ({i['deleted_at'][:16]}, par {i['deleted_by']}"
                     f"{linked}){why}")
    return "\n".join(lines)


def restore_item(conn: sqlite3.Connection, trash_id) -> str:
    try:
        item = trash.restore(conn, int(trash_id))
    except (TypeError, ValueError):
        return "Error: trashId (entier) est requis."
    except trash.RestoreError as exc:
        return str(exc)
    return f"♻️ Restauré depuis la corbeille #{item['id']} : {item['label']}."
