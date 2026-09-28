"""Agent data editing (create / update / delete) + the trash (corbeille).

WHAT is locked here:
  - every game-data kind the agent may touch can be created, updated and
    deleted through dispatch_tool (createData / updateData / deleteData);
  - a delete NEVER destroys data: the row and everything its FK cascade would
    take down go to the trash as one snapshot, and restoreData puts them back
    with their original ids (so every link survives the round trip);
  - an agent edit is protected from the next pipeline sync (gm_fields /
    gm_lock), otherwise the sync silently undoes what the GM asked for.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from bot.migrations import apply_migrations
from bot.tools import dispatch_tool


# --------------------------------------------------------------------------- #
# Fixture: a small but FK-complete game DB
# --------------------------------------------------------------------------- #

@pytest.fixture
def conn(tmp_path):
    db = str(tmp_path / "edit.db")
    apply_migrations(db)
    c = sqlite3.connect(db)
    c.row_factory = None
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("INSERT INTO civ_civilizations (id, name, player_name) VALUES (1, 'Confluence', 'Rubanc')")
    c.execute("INSERT INTO civ_civilizations (id, name, player_name) VALUES (2, 'Cheveux de Sang', 'X')")
    c.execute("INSERT INTO turn_turns (id, civ_id, turn_number, title, summary, raw_message_ids) VALUES (10, 1, 3, 'T3', 'Resume T3', '[]')")
    c.execute("INSERT INTO entity_entities (id, canonical_name, entity_type, civ_id, description) "
              "VALUES (100, 'Argile Vivante', 'technology', 1, 'Durcit a l air')")
    c.execute("INSERT INTO entity_entities (id, canonical_name, entity_type, civ_id, description) "
              "VALUES (101, 'Caste du Feu', 'caste', 1, 'Artisans')")
    c.execute("INSERT INTO entity_aliases (entity_id, alias) VALUES (100, 'argile')")
    c.execute("INSERT INTO entity_mentions (entity_id, turn_id, mention_text) VALUES (100, 10, 'argile vivante')")
    c.execute("INSERT INTO entity_relations (source_entity_id, target_entity_id, relation_type) "
              "VALUES (101, 100, 'produces')")
    c.execute("INSERT INTO notes (id, entity_id, title, content) VALUES (500, 100, 'Note', 'Texte')")
    c.execute("INSERT INTO subject_subjects (id, civ_id, direction, title, category, status, created_at, updated_at) "
              "VALUES (7, 1, 'mj_to_pj', 'Choix du metal', 'choice', 'open', 'x', 'x')")
    c.execute("INSERT INTO subject_options (subject_id, option_number, label) VALUES (7, 1, 'Bronze')")
    c.commit()
    yield c
    c.close()


def _call(conn, tool, **inp) -> str:
    return dispatch_tool(conn, tool, inp)


def _one(conn, sql, *params):
    return conn.execute(sql, params).fetchone()


def _count(conn, table) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _trash_id(out: str) -> int:
    """The delete confirmation names its trash id as 'corbeille #N'."""
    import re
    m = re.search(r"corbeille #(\d+)", out)
    assert m, f"no trash id in: {out}"
    return int(m.group(1))


# --------------------------------------------------------------------------- #
# Entities
# --------------------------------------------------------------------------- #

def test_create_entity_and_lock_its_fields(conn):
    out = _call(conn, "createData", kind="entity", fields={
        "name": "Bronze", "type": "resource", "civName": "Confluence",
        "description": "Alliage cuivre-etain", "tags": ["metal"]})
    row = _one(conn, "SELECT entity_type, civ_id, description, tags, gm_fields "
                     "FROM entity_entities WHERE canonical_name = 'Bronze'")
    assert row is not None, out
    assert row[:3] == ("resource", 1, "Alliage cuivre-etain")
    assert json.loads(row[3]) == ["metal"]
    assert {"description", "tags"} <= set(json.loads(row[4]))


def test_update_entity_description_locks_it_and_rename_keeps_old_name_as_alias(conn):
    out = _call(conn, "updateData", kind="entity", target={"name": "Argile Vivante"},
                fields={"description": "Nouvelle description", "name": "Argile Sacree"})
    row = _one(conn, "SELECT canonical_name, description, gm_fields FROM entity_entities WHERE id = 100")
    assert row[0] == "Argile Sacree" and row[1] == "Nouvelle description", out
    assert {"description", "canonical_name"} <= set(json.loads(row[2]))
    assert _one(conn, "SELECT 1 FROM entity_aliases WHERE entity_id = 100 AND alias = 'Argile Vivante'")


def test_update_unknown_field_is_refused_with_the_allowed_list(conn):
    out = _call(conn, "updateData", kind="entity", target={"name": "Argile Vivante"},
                fields={"history": "x"})
    assert "history" in out and "description" in out
    assert _one(conn, "SELECT description FROM entity_entities WHERE id = 100")[0] == "Durcit a l air"


def test_ambiguous_target_is_refused_and_lists_candidates(conn):
    conn.execute("INSERT INTO entity_entities (canonical_name, entity_type, civ_id) VALUES ('Argile Rouge', 'resource', 1)")
    conn.commit()
    out = _call(conn, "deleteData", kind="entity", target={"name": "Argil"})
    assert "Argile Vivante" in out and "Argile Rouge" in out
    assert _count(conn, "entity_entities") == 3  # nothing deleted


def test_delete_entity_goes_to_trash_and_restore_brings_everything_back(conn):
    before = {t: _count(conn, t) for t in
              ("entity_entities", "entity_aliases", "entity_mentions", "entity_relations", "notes")}
    out = _call(conn, "deleteData", kind="entity", target={"name": "Argile Vivante"}, reason="doublon")
    tid = _trash_id(out)
    assert _one(conn, "SELECT 1 FROM entity_entities WHERE id = 100") is None
    assert _count(conn, "entity_aliases") == 0 and _count(conn, "notes") == 0  # cascaded

    listing = _call(conn, "listTrash")
    assert f"#{tid}" in listing and "Argile Vivante" in listing

    out = _call(conn, "restoreData", trashId=tid)
    after = {t: _count(conn, t) for t in before}
    assert after == before, out
    # Original ids are back, so the links still point at the right rows.
    assert _one(conn, "SELECT entity_id FROM notes WHERE id = 500")[0] == 100
    assert _one(conn, "SELECT restored_at FROM trash_items WHERE id = ?", tid)[0] is not None
    assert "#%d" % tid not in _call(conn, "listTrash")  # restored items leave the list


def test_restore_twice_is_refused(conn):
    tid = _trash_id(_call(conn, "deleteData", kind="note", target={"id": 500}))
    _call(conn, "restoreData", trashId=tid)
    out = _call(conn, "restoreData", trashId=tid)
    assert "déjà restaur" in out
    assert _count(conn, "notes") == 1


def test_restore_conflict_is_reported_and_changes_nothing(conn):
    tid = _trash_id(_call(conn, "deleteData", kind="entity", target={"name": "Caste du Feu"}))
    # The pipeline re-created an entity with the same (name, civ) meanwhile.
    conn.execute("INSERT INTO entity_entities (canonical_name, entity_type, civ_id) VALUES ('Caste du Feu', 'caste', 1)")
    conn.commit()
    n = _count(conn, "entity_entities")
    out = _call(conn, "restoreData", trashId=tid)
    assert "conflit" in out.lower()
    assert _count(conn, "entity_entities") == n
    assert _one(conn, "SELECT restored_at FROM trash_items WHERE id = ?", tid)[0] is None


def test_set_null_references_are_restored(conn):
    """map_cells.entity_id is ON DELETE SET NULL: the restore must re-link it."""
    conn.execute("INSERT INTO map_maps (id, name, grid_type, grid_cols, grid_rows) VALUES (1, 'Monde', 'hex', 2, 2)")
    conn.execute("INSERT INTO map_cells (map_id, q, r, terrain_type, entity_id) VALUES (1, 0, 0, 'plain', 100)")
    conn.commit()
    tid = _trash_id(_call(conn, "deleteData", kind="entity", target={"name": "Argile Vivante"}))
    assert _one(conn, "SELECT entity_id FROM map_cells WHERE map_id=1 AND q=0 AND r=0")[0] is None
    _call(conn, "restoreData", trashId=tid)
    assert _one(conn, "SELECT entity_id FROM map_cells WHERE map_id=1 AND q=0 AND r=0")[0] == 100


# --------------------------------------------------------------------------- #
# Other kinds
# --------------------------------------------------------------------------- #

def test_alias_create_and_delete(conn):
    _call(conn, "createData", kind="alias", fields={"entity": "Caste du Feu", "alias": "Forgerons"})
    assert _one(conn, "SELECT 1 FROM entity_aliases WHERE entity_id = 101 AND alias = 'Forgerons'")
    tid = _trash_id(_call(conn, "deleteData", kind="alias",
                          target={"entity": "Caste du Feu", "alias": "Forgerons"}))
    assert not _one(conn, "SELECT 1 FROM entity_aliases WHERE alias = 'Forgerons'")
    _call(conn, "restoreData", trashId=tid)
    assert _one(conn, "SELECT 1 FROM entity_aliases WHERE alias = 'Forgerons'")


def test_entity_relation_crud_is_gm_locked(conn):
    _call(conn, "createData", kind="entityRelation", fields={
        "source": "Argile Vivante", "target": "Caste du Feu", "type": "controls", "description": "x"})
    row = _one(conn, "SELECT gm_lock FROM entity_relations WHERE source_entity_id=100 AND relation_type='controls'")
    assert row == (1,)
    _call(conn, "updateData", kind="entityRelation",
          target={"source": "Argile Vivante", "target": "Caste du Feu", "type": "controls"},
          fields={"description": "revu"})
    assert _one(conn, "SELECT description FROM entity_relations WHERE relation_type='controls'")[0] == "revu"
    _trash_id(_call(conn, "deleteData", kind="entityRelation",
                    target={"source": "Argile Vivante", "target": "Caste du Feu", "type": "controls"}))
    assert not _one(conn, "SELECT 1 FROM entity_relations WHERE relation_type='controls'")


def test_subject_crud_and_status_lock(conn):
    out = _call(conn, "createData", kind="subject", fields={
        "civName": "Confluence", "title": "Alliance ?", "category": "question"})
    row = _one(conn, "SELECT id, status, direction FROM subject_subjects WHERE title = 'Alliance ?'")
    assert row is not None and row[1:] == ("open", "mj_to_pj"), out
    _call(conn, "updateData", kind="subject", target={"id": 7}, fields={"status": "abandoned"})
    st, gm = _one(conn, "SELECT status, gm_fields FROM subject_subjects WHERE id = 7")
    assert st == "abandoned" and "status" in json.loads(gm)
    bad = _call(conn, "updateData", kind="subject", target={"id": 7}, fields={"status": "fini"})
    assert "open" in bad and "resolved" in bad  # allowed values listed
    tid = _trash_id(_call(conn, "deleteData", kind="subject", target={"id": 7}))
    assert _count(conn, "subject_options") == 0
    _call(conn, "restoreData", trashId=tid)
    assert _count(conn, "subject_options") == 1


def test_note_crud(conn):
    out = _call(conn, "createData", kind="note", fields={
        "title": "Rappel", "content": "Pas de bronze avant T20", "entity": "Argile Vivante", "pinned": True})
    row = _one(conn, "SELECT entity_id, pinned, note_type FROM notes WHERE title = 'Rappel'")
    assert row == (100, 1, "gm"), out
    _call(conn, "updateData", kind="note", target={"id": 500}, fields={"content": "Modifie"})
    assert _one(conn, "SELECT content FROM notes WHERE id = 500")[0] == "Modifie"


def test_civ_relation_upsert_is_locked(conn):
    _call(conn, "updateData", kind="civRelation",
          target={"sourceCiv": "Confluence", "targetCiv": "Cheveux de Sang"},
          fields={"opinion": "hostile", "treaties": ["Traite du fleuve"]})
    row = _one(conn, "SELECT opinion, treaties, gm_lock FROM civ_relations WHERE source_civ_id=1 AND target_civ_id=2")
    assert row[0] == "hostile" and json.loads(row[1]) == ["Traite du fleuve"] and row[2] == 1


def test_civ_alias_create_is_locked(conn):
    _call(conn, "createData", kind="civAlias", fields={"civName": "Confluence", "alias": "Les Confluents"})
    assert _one(conn, "SELECT civ_id, gm_lock FROM civ_aliases WHERE alias_name = 'Les Confluents'") == (1, 1)


def test_turn_update_locks_summary_and_turn_delete_is_refused(conn):
    _call(conn, "updateData", kind="turn", target={"civName": "Confluence", "turnNumber": 3},
          fields={"summary": "Resume corrige"})
    s, gm = _one(conn, "SELECT summary, gm_fields FROM turn_turns WHERE id = 10")
    assert s == "Resume corrige" and "summary" in json.loads(gm)
    out = _call(conn, "deleteData", kind="turn", target={"civName": "Confluence", "turnNumber": 3})
    assert _one(conn, "SELECT 1 FROM turn_turns WHERE id = 10")
    assert "turn" in out or "tour" in out.lower()


def test_unknown_kind_lists_kinds(conn):
    out = _call(conn, "createData", kind="planet", fields={})
    for k in ("entity", "subject", "note", "civRelation"):
        assert k in out


def test_write_tools_are_declared_for_the_agent():
    from bot.tool_definitions import TOOL_DEFINITIONS
    names = {t["name"] for t in TOOL_DEFINITIONS}
    assert {"createData", "updateData", "deleteData", "listTrash", "restoreData"} <= names


# --------------------------------------------------------------------------- #
# Pipeline must not undo agent edits
# --------------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def _isolate_pipeline_modules():
    """These tests import `pipeline.pipeline.*` (the bot's production path),
    while other bot tests import `pipeline.*` with pipeline/ on sys.path. Both
    bind sys.modules['pipeline'] to a different package: undo ours afterwards
    so test order never decides which one the next test gets."""
    import sys
    before = {k for k in sys.modules if k == "pipeline" or k.startswith("pipeline.")}
    yield
    for k in [k for k in sys.modules if (k == "pipeline" or k.startswith("pipeline.")) and k not in before]:
        del sys.modules[k]

def test_profiler_keeps_gm_locked_relations(conn):
    """The profiler deletes the relations of the entities it re-profiles
    (incremental) or all of them (full) — a GM/agent-made relation
    (gm_lock=1) must survive both."""
    from types import SimpleNamespace
    from pipeline.pipeline import entity_profiler as ep

    _call(conn, "createData", kind="entityRelation", fields={
        "source": "Caste du Feu", "target": "Argile Vivante", "type": "controls"})
    conn.row_factory = sqlite3.Row
    profile = SimpleNamespace(entity_id=101, raw_relations=[
        {"target": "Argile Vivante", "type": "produces", "description": "llm"}])
    for incremental in (True, False):
        ep._resolve_and_insert_relations(conn, [profile], incremental=incremental)
        types = [r[0] for r in conn.execute(
            "SELECT relation_type FROM entity_relations WHERE source_entity_id = 101")]
        assert "controls" in types, f"locked relation lost (incremental={incremental})"
        assert types.count("controls") == 1
    conn.row_factory = None


def test_subject_resolution_respects_status_lock(conn):
    """A sync that detects a resolution must not reopen/resolve a subject
    whose status the GM (or the agent on his behalf) set by hand."""
    from pipeline.pipeline import subject_helpers as sh
    _call(conn, "updateData", kind="subject", target={"id": 7}, fields={"status": "abandoned"})
    conn.row_factory = sqlite3.Row
    sh.apply_resolutions(conn, [{"subject_id": 7, "resolution_text": "choisi bronze",
                                 "confidence": 0.99}], turn_id=10)
    conn.row_factory = None
    assert _one(conn, "SELECT status FROM subject_subjects WHERE id = 7")[0] == "abandoned"


# --------------------------------------------------------------------------- #
# HTTP routes used by the Flutter "Corbeille" screen
# --------------------------------------------------------------------------- #

def test_trash_http_routes_list_and_restore(conn, tmp_path):
    import asyncio
    from types import SimpleNamespace
    from bot.config import BotConfig
    from bot.server import BotServer

    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    tid = _trash_id(_call(conn, "deleteData", kind="note", target={"id": 500}))
    server = BotServer(BotConfig(db_path=db_path))
    routes = {(r.method, r.resource.canonical) for r in server._app.router.routes()}
    assert ("GET", "/trash") in routes and ("POST", "/trash/{trash_id}/restore") in routes

    resp = asyncio.run(server._trash_list(SimpleNamespace(query={})))
    items = json.loads(resp.body)["items"]
    assert [i["id"] for i in items] == [tid] and items[0]["kind"] == "note"

    resp = asyncio.run(server._trash_restore(SimpleNamespace(match_info={"trash_id": str(tid)})))
    assert resp.status == 200 and json.loads(resp.body)["label"].startswith("Note #500")
    assert _one(conn, "SELECT 1 FROM notes WHERE id = 500")

    resp = asyncio.run(server._trash_restore(SimpleNamespace(match_info={"trash_id": str(tid)})))
    assert resp.status == 409 and "déjà restauré" in json.loads(resp.body)["error"]


# --------------------------------------------------------------------------- #
# GM deletes from the app go through the trash too (POST /trash/delete)
# --------------------------------------------------------------------------- #

def _server_for(conn):
    from bot.config import BotConfig
    from bot.server import BotServer
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    return BotServer(BotConfig(db_path=db_path))


def _gm_delete(server, table, row_id):
    import asyncio

    class _Req:
        async def json(self):
            return {"table": table, "id": row_id}
    resp = asyncio.run(server._trash_delete(_Req()))
    return resp.status, json.loads(resp.body)


@pytest.mark.parametrize("table,row_id,check_sql", [
    ("notes", 500, "SELECT 1 FROM notes WHERE id = 500"),
    ("entity_aliases", None, "SELECT 1 FROM entity_aliases WHERE alias = 'argile'"),
    ("agent_memory", None, "SELECT 1 FROM agent_memory WHERE mem_key = 'k'"),
])
def test_gm_delete_goes_to_trash_and_restores(conn, table, row_id, check_sql):
    conn.execute("INSERT INTO agent_memory (mem_key, description, content) VALUES ('k', 'd', 'c')")
    conn.commit()
    if row_id is None:
        col = {"entity_aliases": "alias = 'argile'", "agent_memory": "mem_key = 'k'"}[table]
        row_id = _one(conn, f"SELECT id FROM {table} WHERE {col}")[0]
    server = _server_for(conn)
    status, body = _gm_delete(server, table, row_id)
    assert status == 200, body
    assert _one(conn, check_sql) is None
    item = _one(conn, "SELECT deleted_by, label FROM trash_items WHERE id = ?", body["trash_id"])
    assert item[0] == "mj" and item[1] == body["label"]
    _call(conn, "restoreData", trashId=body["trash_id"])
    assert _one(conn, check_sql)


def test_gm_civ_delete_keeps_raw_messages_restorable(conn):
    """Deleting a civ also wipes its Discord raw messages (linked by channel,
    no FK): they must be in the snapshot, or a restore loses the source text."""
    conn.execute("UPDATE civ_civilizations SET discord_channel_id = '999' WHERE id = 1")
    conn.execute("INSERT INTO turn_raw_messages (discord_message_id, discord_channel_id, author_id, "
                 "author_name, content, timestamp) VALUES ('m1', '999', 'a', 'MJ', 'Tour 1', '2026-01-01')")
    conn.commit()
    server = _server_for(conn)
    status, body = _gm_delete(server, "civ_civilizations", 1)
    assert status == 200, body
    assert _count(conn, "turn_raw_messages") == 0 and _count(conn, "entity_entities") == 0
    assert "Confluence" in body["label"]
    _call(conn, "restoreData", trashId=body["trash_id"])
    assert _count(conn, "turn_raw_messages") == 1
    assert _count(conn, "entity_entities") == 2 and _count(conn, "turn_turns") == 1


def test_gm_delete_refuses_tables_outside_the_allow_list(conn):
    server = _server_for(conn)
    status, body = _gm_delete(server, "turn_turns", 10)
    assert status == 400 and "notes" in body["error"]
    assert _one(conn, "SELECT 1 FROM turn_turns WHERE id = 10")
