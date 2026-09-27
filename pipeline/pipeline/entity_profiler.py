"""Entity profiler — builds rich descriptions and history for each entity via LLM.

Étage 0 of the alias resolution pipeline. For each entity in the database,
aggregates all mention contexts across turns and asks the LLM to produce:
  - A factual description
  - A chronological history
  - Any known aliases/alternative names found in the text

These profiles enrich the wiki AND feed into alias detection (alias_resolver.py).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from . import llm_stats
from .db import get_connection, update_progress
from .domain_profile import CIV_PROFILE, DomainProfile
from .llm_provider import LLMProvider, OllamaProvider


# Fixed vocabulary for entity semantic tags.
# domain tags: what role/sphere does the entity belong to?
# status tags: what is the entity's current state in the game world?
ENTITY_TAG_VOCAB: list[str] = [
    # domain
    "militaire", "religieux", "politique", "economique",
    "culturel", "diplomatique", "technologique", "mythologique",
    # status
    "actif", "disparu", "emergent", "legendaire",
]


@dataclass
class EntityProfile:
    """Rich profile for a single entity, built from all its mentions."""
    entity_id: int
    canonical_name: str
    entity_type: str
    civ_id: int | None
    description: str = ""
    history: list[str] = field(default_factory=list)
    aliases_suggested: list[str] = field(default_factory=list)
    raw_relations: list[dict] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    mention_count: int = 0
    mention_contexts: list[str] = field(default_factory=list)


DEFAULT_MODEL = "llama3.1:8b"
NUM_CTX = 8192
RICH_CONTEXT_WINDOW = 800

PROFILE_PROMPT = """Tu es un archiviste expert pour un JDR de civilisation.

Voici les passages complets mentionnant l'entité "{name}" (type: {entity_type}) dans la partie :

{mentions}

Produis :
1. **description** : Description factuelle de cette entité (3-6 phrases). Qui/quoi est-ce ? Quel rôle joue-t-elle ? Quelles sont ses caractéristiques notables ?
2. **turn_summaries** : Pour CHAQUE tour où l'entité apparaît, un résumé de 2-4 phrases expliquant ce qui se passe avec/autour de cette entité dans ce tour. Format : {{"Tour X": "résumé..."}}
3. **aliases** : Les autres noms/appellations utilisés pour cette MÊME entité dans les extraits
4. **relations** : Les relations avec d'autres entités NOMMÉES dans les extraits. Types possibles : located_in, member_of, created_by, allied_with, controls, part_of, produces, worships, enemy_of, trades_with. Format : [{{"target": "Nom exact de l'autre entité", "type": "type_relation", "description": "brève explication"}}]
5. **tags** : Parmi ces tags uniquement : {tag_vocab} — choisis ceux qui s'appliquent à cette entité (0 à 4 max). Format : ["tag1", "tag2"]

Règles :
- Base-toi UNIQUEMENT sur les extraits fournis, n'invente rien
- Sois précis et factuel, cite les détails importants (noms, lieux, événements)
- Pour turn_summaries : résume le CONTEXTE et le RÔLE de l'entité, pas juste "elle est mentionnée"
- Pour les alias : ne liste que ceux EXPLICITEMENT présents dans les extraits
- Pour les relations : ne liste que des relations EXPLICITES dans les extraits, avec le nom exact de l'entité cible
- Pour les tags : choisis uniquement parmi la liste fournie, sois conservateur (mieux vaut moins que trop)

Réponds UNIQUEMENT en JSON :
{{"description": "...", "turn_summaries": {{"Tour 1": "...", "Tour 5": "..."}}, "aliases": ["..."], "relations": [{{"target": "...", "type": "...", "description": "..."}}], "tags": ["..."]}}"""


# Novel-domain profiling prompt (customer #1). Same JSON shape as the civ prompt
# (so the parser is unchanged) but framed for a narrative and using the novel
# relation vocabulary — filiation / mentorat / héritier-du-geste are the heart of
# the story, so we ask for them explicitly. Refined against real chapters in a
# later LLM pass; this is the structural starting point.
NOVEL_PROFILE_PROMPT = """Tu es un archiviste expert pour un roman.

Voici les passages complets mentionnant l'entité "{name}" (type: {entity_type}) dans le récit :

{mentions}

Produis :
1. **description** : Description factuelle de cette entité (3-6 phrases). Qui/quoi est-ce ? Quel rôle joue-t-elle dans le récit ? Quelles sont ses caractéristiques notables ?
2. **turn_summaries** : Pour CHAQUE chapitre où l'entité apparaît, un résumé de 2-4 phrases expliquant ce qui se passe avec/autour de cette entité. Format : {{"Tour X": "résumé..."}}
3. **aliases** : Les autres noms/appellations utilisés pour cette MÊME entité dans les extraits
4. **relations** : Les liens entre "{name}" et d'AUTRES PERSONNAGES NOMMÉS (des personnes). Format : [{{"target": "Nom exact de l'autre personnage", "type": "type_relation", "description": "brève explication citant le texte"}}]

   RÈGLE ABSOLUE : une relation ne relie QUE deux personnages (des personnes nommées). N'établis JAMAIS de relation vers un objet, un lieu, un outil, une plante, une chose ou un concept. Seule exception : "même-peuple" peut relier deux peuples/lignées.

   La source de la relation est TOUJOURS "{name}". Choisis le type selon cette direction exacte :
   - **parent-de** : "{name}" est le parent de la cible (la cible est son enfant)
   - **enfant-de** : "{name}" est l'enfant de la cible
   - **marié-à** : "{name}" est marié(e)/uni(e) à la cible
   - **amant-de** : "{name}" et la cible sont amants/en couple (amour réciproque)
   - **aime** : "{name}" aime/désire la cible (amour éventuellement non partagé, secret)
   - **mentor-de** : "{name}" enseigne/guide la cible (la cible est l'apprenti·e)
   - **apprenti-de** : "{name}" est l'apprenti·e/l'élève de la cible (la cible est le maître)
   - **héritier-du-geste** : "{name}" reçoit d'une AUTRE PERSONNE un geste, un savoir ou un rôle transmis. RARE : à n'utiliser QUE si le texte décrit explicitement une transmission d'une personne à une autre. Jamais vers un objet.
   - **même-peuple** : "{name}" et la cible appartiennent au même peuple/lignée
   - **observe** : "{name}" observe/surveille la cible (typiquement l'immortel qui regarde les mortels)
   - **ami-de** / **ennemi-de** : "{name}" est ami(e) / ennemi(e) de la cible
5. **tags** : Parmi ces tags uniquement : {tag_vocab} — choisis ceux qui s'appliquent à cette entité (0 à 4 max). Format : ["tag1", "tag2"]

Règles :
- Base-toi UNIQUEMENT sur les extraits fournis, n'invente rien
- Les extraits peuvent mentionner d'AUTRES personnages (contexte). Décris UNIQUEMENT "{name}" : n'attribue JAMAIS à "{name}" un trait physique, une action, un rôle ou un nom qui appartient à un autre personnage nommé
- Extrais TOUTES les relations EXPLICITES entre "{name}" et d'autres personnages (ne te limite pas à une seule) — mais uniquement celles que le texte établit
- Relations : uniquement PERSONNE↔PERSONNE (voir la règle absolue ci-dessus). Si "{name}" n'est pas un personnage, laisse "relations" vide.
- Ne devine JAMAIS un lien de parenté, de mariage ou d'amour : ne l'affirme que si le texte l'établit explicitement. Une romance secrète ou un amour non partagé = "aime" (pas "amant-de")
- "héritier-du-geste" est RARE et thématique (transmission d'un geste/savoir entre deux personnes) — dans le doute, ne l'utilise pas
- Pour les alias : ne liste que ceux EXPLICITEMENT présents dans les extraits

Réponds UNIQUEMENT en JSON :
{{"description": "...", "turn_summaries": {{"Tour 1": "...", "Tour 5": "..."}}, "aliases": ["..."], "relations": [{{"target": "...", "type": "...", "description": "..."}}], "tags": ["..."]}}"""


# Profiling prompt per domain profile name — selected by build_entity_profiles.
_PROFILE_PROMPTS: dict[str, str] = {
    "civ": PROFILE_PROMPT,
    "novel": NOVEL_PROFILE_PROMPT,
}


# Sentence terminator (incl. French guillemets/ellipsis) followed by space, or a
# line break — used to scope a mention's context to its own sentence.
_SENT_BOUNDARY = re.compile(r"[.!?…»]\s|\n")


# Tight-mode context floor. The sentence containing the mention alone was too
# narrow: it prevented DESCRIPTION bleed but also killed RELATION extraction (a
# link needs two characters co-occurring). We keep the mention's sentence and
# extend FORWARD by whole sentences up to this many chars — enough co-occurrence
# for relations, still far below the ±400 window's cross-character bleed, and
# backward expansion is avoided so a preceding neighbour's trait doesn't leak in.
#
# DO NOT bump this to "get more relations": measured 320 vs 550 on the T05 gold
# chapter (feedback P-relations) — identical 2 relations, the central romance
# (Pluie-Menue ⟷ Front-Levé) missed at BOTH. Root cause is not window size: in
# literary prose the two characters refer to each other by PRONOUNS ("il/elle/la"),
# so their NAMES never co-occur in any forward window — the profiler sees the bond
# (Front-Levé's description says "cette autre personne") but can't name the target.
# The real lever is a chapter-level, coreference-aware relation pass, not this
# floor. Kept at 320 (the proven, tighter, bleed-safe setting).
TIGHT_CONTEXT_MIN = 320


def _sentence_around(text: str, pos: int, mention_len: int, min_chars: int = 0) -> str:
    """Return the sentence containing the mention, optionally extended forward.

    Walks back to the previous sentence terminator and forward to the next so the
    excerpt starts on the entity's own sentence (no backward bleed). If
    ``min_chars`` is set, whole following sentences are appended until the excerpt
    reaches that length — restoring the local co-occurrence context relations need.
    """
    start = 0
    for m in _SENT_BOUNDARY.finditer(text[:pos]):
        start = m.end()
    mention_end = pos + mention_len
    m = _SENT_BOUNDARY.search(text, mention_end)
    end = m.end() if m else len(text)
    # Extend forward by whole sentences until the min length is reached.
    while end - start < min_chars and end < len(text):
        nxt = _SENT_BOUNDARY.search(text, end)
        if not nxt or nxt.end() <= end:
            end = len(text)
            break
        end = nxt.end()
    return text[start:end].strip()


def _find_rich_context_for_mention(
    conn,
    mention_text: str,
    turn_number: int,
    fallback_context: str | None,
    segment_cache: dict[int, list[str]],
    sentence_scope: bool = False,
) -> str:
    """Find a rich context excerpt for a mention by searching turn segments.

    ``sentence_scope=True`` (novel profiles) narrows the excerpt to the sentence
    containing the mention instead of a fixed ±RICH_CONTEXT_WINDOW/2 window,
    preventing cross-character bleed. Civ keeps the proven wider window.
    """
    if turn_number not in segment_cache:
        segments = conn.execute(
            """SELECT s.content FROM turn_segments s
               JOIN turn_turns t ON s.turn_id = t.id
               WHERE t.turn_number = ?
               ORDER BY s.segment_order""",
            (turn_number,),
        ).fetchall()
        segment_cache[turn_number] = [s["content"] for s in segments]

    mention_lower = mention_text.lower()
    for seg_content in segment_cache[turn_number]:
        pos = seg_content.lower().find(mention_lower)
        if pos != -1:
            if sentence_scope:
                return _sentence_around(seg_content, pos, len(mention_text),
                                        min_chars=TIGHT_CONTEXT_MIN)
            half = RICH_CONTEXT_WINDOW // 2
            start = max(0, pos - half)
            end = min(len(seg_content), pos + len(mention_text) + half)
            return seg_content[start:end].strip()

    return (fallback_context or "").strip()


def _get_existing_turn_summaries(history_json: str | None) -> dict[int, str]:
    """Parse existing history JSON to extract turn number -> summary mapping."""
    if not history_json:
        return {}

    try:
        history = json.loads(history_json)
    except json.JSONDecodeError:
        return {}

    turn_map = {}
    for entry in history:
        if not isinstance(entry, str):
            continue
        # Format: "Tour X: résumé"
        match = re.match(r"Tour (\d+):\s*(.*)", entry)
        if match:
            turn_num = int(match.group(1))
            summary = match.group(2)
            turn_map[turn_num] = summary

    return turn_map


def _merge_turn_summaries(existing: dict[int, str], new: dict[int, str]) -> list[str]:
    """Merge existing and new turn summaries, sorted by turn number."""
    merged = {**existing, **new}  # new overwrites existing if duplicate
    return [f"Tour {k}: {v}" for k, v in sorted(merged.items())]


def build_entity_profiles(
    db_path: str,
    model: str = DEFAULT_MODEL,
    use_llm: bool = True,
    incremental: bool = True,
    run_id: int | None = None,
    track_progress: bool = False,
    provider: LLMProvider | None = None,
    domain_profile: DomainProfile = CIV_PROFILE,
) -> list[EntityProfile]:
    """Build rich profiles for all active entities in the database.

    Makes 1 LLM call per entity with full segment context. Returns profiles
    and stores description + turn_summaries in entity_entities.

    Args:
        db_path: Path to database
        model: Ollama model name
        use_llm: Whether to use LLM (if False, skip profiling)
        incremental: If True, only process entities with new mentions in recently processed turns
        run_id: Pipeline run ID for progress tracking
        track_progress: Whether to track progress in pipeline_progress table
        domain_profile: Domain profile — selects the profiling prompt and the
            relation ontology gate. Defaults to civ (historical behaviour
            unchanged). Named domain_profile (not profile) to avoid shadowing the
            per-entity ``profile`` loop variable (an EntityProfile) below.
    """
    conn = get_connection(db_path)

    effective_run_id: int | None = None
    if incremental:
        # Get entities that have mentions in newly processed turns (last pipeline run)
        # Use provided run_id, or fall back to the most recent pipeline_run_id
        if run_id is None:
            row = conn.execute("SELECT MAX(pipeline_run_id) as max_id FROM pipeline_turn_status").fetchone()
            effective_run_id = row["max_id"] if row and row["max_id"] is not None else 0
        else:
            effective_run_id = run_id
        # Primary set: entities with mentions in the current pipeline run.
        # Also include never-profiled entities (description IS NULL) regardless of
        # pipeline_turn_status — these were extracted in runs that crashed before
        # stage 8, so their turns may not appear in pipeline_turn_status at all.
        entities = conn.execute("""
            SELECT DISTINCT e.id, e.canonical_name, e.entity_type, e.civ_id, e.history, e.description
            FROM entity_entities e
            JOIN entity_mentions m ON e.id = m.entity_id
            JOIN turn_turns t ON m.turn_id = t.id
            LEFT JOIN pipeline_turn_status pts ON t.id = pts.turn_id
            WHERE e.is_active = 1
            AND (pts.pipeline_run_id = ? OR e.description IS NULL)
            ORDER BY e.id
        """, (effective_run_id,)).fetchall()
    else:
        # Full reprocess: all entities
        entities = conn.execute("""
            SELECT e.id, e.canonical_name, e.entity_type, e.civ_id, e.history, e.description
            FROM entity_entities e
            WHERE e.is_active = 1
            ORDER BY e.id
        """).fetchall()

    # Shared segment cache across all entities
    segment_cache: dict[int, list[str]] = {}

    profiles: list[EntityProfile] = []
    total = len(entities)

    for i, row in enumerate(entities):
        entity_id = row["id"]
        name = row["canonical_name"]
        entity_type = row["entity_type"]
        civ_id = row["civ_id"]
        existing_history = row["history"]
        existing_description = row["description"]

        # In incremental mode, get only mentions from newly processed turns.
        # Exception: if this entity has never been profiled (no description), load
        # ALL its mentions so the LLM has full context even on first profile.
        if incremental and effective_run_id and existing_description:
            mentions = conn.execute("""
                SELECT m.mention_text, m.context, t.turn_number
                FROM entity_mentions m
                JOIN turn_turns t ON m.turn_id = t.id
                JOIN pipeline_turn_status pts ON t.id = pts.turn_id
                WHERE m.entity_id = ?
                AND pts.pipeline_run_id = ?
                ORDER BY t.turn_number
            """, (entity_id, effective_run_id)).fetchall()
        else:
            mentions = conn.execute("""
                SELECT m.mention_text, m.context, t.turn_number
                FROM entity_mentions m
                JOIN turn_turns t ON m.turn_id = t.id
                WHERE m.entity_id = ?
                ORDER BY t.turn_number
            """, (entity_id,)).fetchall()

        mention_contexts = [m["context"] for m in mentions if m["context"]]

        profile = EntityProfile(
            entity_id=entity_id,
            canonical_name=name,
            entity_type=entity_type,
            civ_id=civ_id,
            mention_count=len(mentions),
            mention_contexts=mention_contexts,
            # Always populate description from DB — even when use_llm=False
            # (alias resolver needs descriptions to confirm candidates)
            description=existing_description or "",
        )

        if use_llm and mentions:
            # Build rich contexts from segments, grouped by turn, deduplicated
            by_turn: dict[int, list[str]] = {}
            for m in mentions:
                turn_num = m["turn_number"]
                rich_ctx = _find_rich_context_for_mention(
                    conn, m["mention_text"], turn_num,
                    m["context"], segment_cache,
                    sentence_scope=domain_profile.tight_profiling_context,
                )
                if not rich_ctx:
                    continue
                by_turn.setdefault(turn_num, []).append(rich_ctx)

            # Deduplicate and format per turn
            mention_lines = []
            for turn_num in sorted(by_turn.keys()):
                seen: set[str] = set()
                for ctx in by_turn[turn_num]:
                    # Deduplicate by first 100 chars
                    key = ctx[:100].lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    mention_lines.append(f"--- Tour {turn_num} ---\n{ctx}")

            if mention_lines:
                mentions_text = "\n\n".join(mention_lines)
                # Trim if too long for context window
                if len(mentions_text) > 6000:
                    mentions_text = mentions_text[:6000] + "\n[...tronqué...]"

                # Pick the profiling prompt for the active domain (civ default).
                prompt = _PROFILE_PROMPTS.get(domain_profile.name, PROFILE_PROMPT).format(
                    name=name,
                    entity_type=entity_type,
                    mentions=mentions_text,
                    tag_vocab=", ".join(ENTITY_TAG_VOCAB),
                )

                # Use provided provider or fall back to default Ollama
                llm = provider or OllamaProvider()
                max_retries = 3
                for attempt in range(max_retries):
                    try:
                        data = _call_llm(llm, model, prompt)
                        profile.description = data.get("description") or ""

                        # Convert turn_summaries dict to sorted list
                        turn_summaries = data.get("turn_summaries", {})
                        if isinstance(turn_summaries, dict):
                            profile.history = [
                                f"{k}: {v}" for k, v in sorted(
                                    turn_summaries.items(),
                                    key=lambda x: _extract_turn_number(x[0]),
                                )
                            ]
                        elif isinstance(turn_summaries, list):
                            profile.history = turn_summaries
                        else:
                            # Fallback to old format
                            profile.history = data.get("history", [])

                        raw_aliases = data.get("aliases", [])
                        profile.aliases_suggested = [
                            a.strip() for a in raw_aliases
                            if isinstance(a, str) and a.strip() and a.strip().lower() != name.lower()
                        ]

                        raw_relations = data.get("relations", [])
                        if isinstance(raw_relations, list):
                            profile.raw_relations = [
                                r for r in raw_relations
                                if isinstance(r, dict) and r.get("target") and r.get("type")
                            ]

                        # Parse tags — validate against fixed vocab to avoid LLM hallucinations
                        raw_tags = data.get("tags", [])
                        if isinstance(raw_tags, list):
                            profile.tags = [
                                t for t in raw_tags
                                if isinstance(t, str) and t in ENTITY_TAG_VOCAB
                            ]

                        break  # Success, exit retry loop
                    except Exception as e:
                        if attempt < max_retries - 1:
                            import time
                            wait = 5 * (attempt + 1)
                            print(f"       RETRY {attempt+1}/{max_retries} for '{name}' in {wait}s: {e}")
                            time.sleep(wait)
                        else:
                            print(f"       WARNING: LLM failed for '{name}' after {max_retries} attempts: {e}")

        profiles.append(profile)

        # Store in DB - merge with existing if incremental
        if profile.description or profile.history:
            if incremental and existing_history:
                # Merge new turn summaries with existing ones
                existing_turns = _get_existing_turn_summaries(existing_history)

                # Parse new summaries from profile.history
                new_turns = {}
                for entry in profile.history:
                    match = re.match(r"Tour (\d+):\s*(.*)", entry)
                    if match:
                        turn_num = int(match.group(1))
                        summary = match.group(2)
                        new_turns[turn_num] = summary

                # Merge
                merged_history = _merge_turn_summaries(existing_turns, new_turns)
                history_json = json.dumps(merged_history, ensure_ascii=False) if merged_history else existing_history

                # Keep existing description if we didn't generate a new one
                final_description = profile.description if profile.description else existing_description
            else:
                # Full mode: replace everything (but keep existing description if LLM returned empty)
                history_json = json.dumps(profile.history, ensure_ascii=False) if profile.history else None
                final_description = profile.description if profile.description else existing_description

            tags_json = json.dumps(profile.tags, ensure_ascii=False) if profile.tags else None

            # Respect GM field locks — skip any field the GM has marked as protected.
            # gm_fields is a JSON array e.g. ["description", "tags"]. Pipeline never
            # touches locked fields so GM edits survive re-profiling runs.
            gm_row = conn.execute(
                "SELECT gm_fields FROM entity_entities WHERE id = ?", (entity_id,)
            ).fetchone()
            gm_fields: set[str] = set()
            if gm_row and gm_row["gm_fields"]:
                try:
                    gm_fields = set(json.loads(gm_row["gm_fields"]))
                except json.JSONDecodeError:
                    pass

            # Build the UPDATE dynamically, skipping GM-locked fields.
            # history is always updated (pure pipeline data, never GM-edited).
            update_cols = ["history = ?", "updated_at = datetime('now')"]
            update_vals: list = [history_json]

            if "description" not in gm_fields:
                update_cols.insert(0, "description = ?")
                update_vals.insert(0, final_description)
            else:
                print(f"       -> '{name}': description locked by GM, skipping")

            if "tags" not in gm_fields:
                # Insert tags at the same index in both cols and vals so they align.
                # Using len(update_cols) - 1 for cols but len(update_vals) - 1 for vals
                # would give different positions (vals has one less element at this point).
                pos = len(update_cols) - 1
                update_cols.insert(pos, "tags = ?")
                update_vals.insert(pos, tags_json)
            else:
                print(f"       -> '{name}': tags locked by GM, skipping")

            conn.execute(
                f"UPDATE entity_entities SET {', '.join(update_cols)} WHERE id = ?",
                (*update_vals, entity_id),
            )

        # Commit every 10 entities to avoid losing progress on crash
        if (i + 1) % 10 == 0 or i == total - 1:
            conn.commit()
            print(f"       -> Profiled {i + 1}/{total} entities (committed)")

            # Update progress tracking
            if track_progress and run_id:
                update_progress(
                    conn, run_id, "profiler", civ_id, None,
                    i + 1, total, "entity", "running"
                )

    # Mark profiler phase as completed
    if track_progress and run_id and total > 0:
        # Get a civ_id for progress tracking (use first entity's civ_id)
        first_civ_id = entities[0]["civ_id"] if entities else None
        update_progress(
            conn, run_id, "profiler", first_civ_id, None,
            total, total, "entity", "completed"
        )

    # Resolve and insert relations
    if use_llm:
        relations_count = _resolve_and_insert_relations(
            conn, profiles, incremental=incremental,
            relation_types=domain_profile.relation_types,
            endpoint_types=domain_profile.relation_endpoint_types,
            inverse_relations=dict(domain_profile.inverse_relations),
        )
        print(f"       -> {relations_count} relations inserted")

    conn.close()

    described = sum(1 for p in profiles if p.description)
    print(f"       -> {described}/{total} entities got LLM descriptions")

    return profiles


# Valid relation types — sourced from the civ domain profile (single source of
# truth). Kept as a module name for backward compatibility. The profile-aware
# gate in _resolve_and_insert_relations uses the ACTIVE profile's set; this alias
# is the civ default.
VALID_RELATION_TYPES = CIV_PROFILE.relation_types


def _resolve_and_insert_relations(
    conn,
    profiles: list[EntityProfile],
    incremental: bool = False,
    relation_types: frozenset[str] | None = None,
    endpoint_types: frozenset[str] | None = None,
    inverse_relations: dict[str, str] | None = None,
) -> int:
    """Resolve raw LLM relations to entity IDs and insert into entity_relations.

    ``relation_types`` is the ontology gate for the active domain profile; None
    falls back to the civ set (VALID_RELATION_TYPES) for backward compatibility.
    ``endpoint_types`` (if set) restricts BOTH ends of a relation to those entity
    types — a hard deterministic gate (e.g. person↔person for a novel). None = any.
    ``inverse_relations`` (if set) maps an inverse relation type to its canonical
    one; such a relation is flipped (source/target swapped) and stored canonically
    so the graph is consistently oriented regardless of which entity was profiled.

    Uses fuzzy matching: exact match on canonical_name first, then case-insensitive
    LIKE match, then alias lookup. Deduplicates (source, target, type) pairs.

    In incremental mode, only removes/replaces relations for the entities in the current
    batch (preserving relations from prior runs for unaffected entities).
    In full mode, clears all relations before reinserting.
    """
    allowed_relation_types = relation_types or VALID_RELATION_TYPES
    # Build entity name -> id lookup (canonical + aliases) and id -> type map.
    all_entities = conn.execute(
        "SELECT id, canonical_name, entity_type, civ_id FROM entity_entities WHERE is_active = 1"
    ).fetchall()
    name_to_id: dict[str, int] = {}
    id_to_type: dict[int, str] = {}
    for e in all_entities:
        name_to_id[e["canonical_name"].lower()] = e["id"]
        id_to_type[e["id"]] = e["entity_type"]

    all_aliases = conn.execute(
        "SELECT entity_id, alias FROM entity_aliases"
    ).fetchall()
    for a in all_aliases:
        name_to_id[a["alias"].lower()] = a["entity_id"]

    # gm_lock = 1 marks a relation the GM (or the agent on his behalf) created or
    # corrected (migration 045): it is NEVER deleted here, and the LLM never adds
    # a duplicate of it — otherwise every sync silently undid the GM's edit.
    if incremental:
        # Only delete relations for entities we are about to reprocess
        source_ids = [p.entity_id for p in profiles if p.raw_relations]
        if source_ids:
            placeholders = ",".join("?" * len(source_ids))
            conn.execute(
                f"DELETE FROM entity_relations WHERE source_entity_id IN ({placeholders}) "
                "AND gm_lock = 0",
                source_ids,
            )
    else:
        # Full mode: clear all pipeline relations (regenerate from scratch)
        conn.execute("DELETE FROM entity_relations WHERE gm_lock = 0")

    inserted = 0
    # Pre-seed dedup with the locked relations so the LLM can't re-add them.
    seen: set[tuple[int, int, str]] = {
        (r[0], r[1], r[2]) for r in conn.execute(
            "SELECT source_entity_id, target_entity_id, relation_type "
            "FROM entity_relations WHERE gm_lock = 1")
    }

    for profile in profiles:
        source_id = profile.entity_id
        for rel in profile.raw_relations:
            target_name = rel["target"].strip()
            rel_type = rel["type"].strip().lower()
            description = rel.get("description", "")

            # Normalize an inverse-direction relation to its canonical type; the
            # source/target are swapped at insertion (flip) so e.g. an apprentice's
            # "apprenti-de X" becomes "X mentor-de apprentice".
            flip = bool(inverse_relations and rel_type in inverse_relations)
            if flip:
                rel_type = inverse_relations[rel_type]

            # Validate relation type against the active profile's ontology
            if rel_type not in allowed_relation_types:
                continue

            # Resolve target entity
            target_id = name_to_id.get(target_name.lower())
            if target_id is None:
                # Fuzzy: try LIKE match
                row = conn.execute(
                    "SELECT id FROM entity_entities WHERE LOWER(canonical_name) LIKE ? AND is_active = 1 LIMIT 1",
                    (f"%{target_name.lower()}%",),
                ).fetchone()
                if row:
                    target_id = row["id"]

            if target_id is None or target_id == source_id:
                continue

            # Endpoint-type gate: keep only relations whose BOTH ends are of an
            # allowed type (e.g. person↔person for a novel). Deterministic — drops
            # what the profiling prompt asked for but the LLM ignored.
            if endpoint_types is not None:
                if (id_to_type.get(source_id) not in endpoint_types
                        or id_to_type.get(target_id) not in endpoint_types):
                    continue

            # Apply the inverse flip (swap ends) for canonical orientation.
            src_id, tgt_id = (target_id, source_id) if flip else (source_id, target_id)

            # Deduplicate
            key = (src_id, tgt_id, rel_type)
            if key in seen:
                continue
            seen.add(key)

            conn.execute(
                """INSERT INTO entity_relations (source_entity_id, target_entity_id, relation_type, description)
                   VALUES (?, ?, ?, ?)""",
                (src_id, tgt_id, rel_type, description),
            )
            inserted += 1

    conn.commit()
    return inserted


def _extract_turn_number(key: str) -> int:
    """Extract turn number from a key like 'Tour 14'."""
    match = re.search(r'\d+', key)
    return int(match.group()) if match else 0


def _call_llm(provider: LLMProvider, model: str, prompt: str) -> dict:
    """Call LLM via provider and parse JSON response."""
    llm_stats.increment("entity_profiling")
    raw = provider.chat(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        num_ctx=NUM_CTX,
        json_mode=True,
    )
    return _parse_json_response(raw)


def _parse_json_response(raw: str) -> dict:
    """Parse JSON from LLM response, handling common formatting issues."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass
    return {}
