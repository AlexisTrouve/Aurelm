"""aiohttp HTTP server exposing /health, /status, /sync to Flutter GUI."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from typing import TYPE_CHECKING

from aiohttp import web

from .sessions import SessionManager, ChatMessage

if TYPE_CHECKING:
    from .config import BotConfig

log = logging.getLogger(__name__)


class BotServer:
    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self._app = web.Application()
        self._app.router.add_get("/health", self._health)
        self._app.router.add_get("/status", self._status)
        self._app.router.add_get("/progress", self._progress)
        self._app.router.add_post("/sync", self._sync)
        self._app.router.add_get("/sync/preview", self._sync_preview)
        self._app.router.add_post("/chat", self._chat)
        self._app.router.add_get("/chat/models", self._chat_models)
        self._app.router.add_get("/chat/sessions", self._list_sessions)
        self._app.router.add_post("/chat/sessions", self._create_session)
        self._app.router.add_post("/chat/sessions/{session_id}/rename", self._rename_session)
        self._app.router.add_post("/chat/sessions/{session_id}/archive", self._archive_session)
        self._app.router.add_delete("/chat/sessions/{session_id}", self._delete_session)
        self._app.router.add_post("/chat/sessions/{session_id}/duplicate", self._duplicate_session)
        self._app.router.add_post("/chat/sessions/{session_id}/tags", self._add_tag)
        self._app.router.add_delete("/chat/sessions/{session_id}/tags/{tag}", self._remove_tag)
        # Session message history (Fix 1: load messages on session switch)
        self._app.router.add_get("/chat/sessions/{session_id}/messages", self._get_session_messages)
        self._app.router.add_delete("/chat/sessions/{session_id}/messages", self._delete_session_messages)
        self._app.router.add_post("/chat/sessions/{session_id}/messages/{order}/edit", self._edit_message)
        self._app.router.add_get("/chat/sessions/{session_id}/context_size", self._get_context_size)
        # Manual compaction (the chat's "Compacter" button)
        self._app.router.add_post("/chat/sessions/{session_id}/compact", self._compact_session_route)
        # Trash (corbeille) of agent deletes — list + restore for the Flutter screen
        self._app.router.add_get("/trash", self._trash_list)
        self._app.router.add_post("/trash/{trash_id}/restore", self._trash_restore)
        self._app.router.add_post("/trash/delete", self._trash_delete)
        # Hot-reload DB path at runtime (Fix 3)
        self._app.router.add_post("/bot/reload-db", self._reload_db)
        # Reload config from disk (e.g. after Flutter saves gm_discord_ids)
        self._app.router.add_post("/reload-config", self._reload_config)
        # Notes CRUD
        self._app.router.add_get("/notes", self._list_notes)
        self._app.router.add_post("/notes", self._create_note)
        self._app.router.add_put("/notes/{note_id}", self._update_note)
        self._app.router.add_delete("/notes/{note_id}", self._delete_note)
        # Discord channel listing for Flutter config UI
        self._app.router.add_get("/discord/channels", self._discord_channels)
        # Per-channel: preview pending messages + sync
        self._app.router.add_get("/discord/channels/{channel_id}/pending", self._channel_pending)
        self._app.router.add_post("/discord/channels/{channel_id}/sync", self._channel_sync)
        self._runner: web.AppRunner | None = None

        self._last_sync: float | None = None
        self._sync_running = False
        self._last_sync_result: dict | None = None
        self._discord_connected = False

        # Agent wired by main.py when API key is available
        self._agent: "Agent | None" = None
        # Discord client reference — set by main.py for /discord/channels
        self._discord_client: "AurelmBot | None" = None
        # Session manager for persistent conversation history
        self._session_manager = SessionManager(config.db_path)
        # Legacy in-memory conversation histories keyed by UUID (deprecated, kept for backwards compatibility)
        self._conversations: dict[str, list[dict]] = {}
        # Sessions with a compaction pass in flight (single-flight guard).
        self._compacting: set[str] = set()

        # Callables set by main.py
        self.on_sync: asyncio.coroutines | None = None  # async callable

    def set_discord_connected(self, connected: bool) -> None:
        self._discord_connected = connected

    def set_agent(self, agent) -> None:
        """Attach the LLM agent for /chat endpoint."""
        self._agent = agent

    def set_discord_client(self, client) -> None:
        """Attach the Discord client for /discord/channels endpoint."""
        self._discord_client = client

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self.config.bot_port)
        await site.start()
        log.info("HTTP server listening on http://127.0.0.1:%d", self.config.bot_port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    # ---------------------------------------------------------------------- #
    # Endpoints
    # ---------------------------------------------------------------------- #

    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _status(self, _request: web.Request) -> web.Response:
        # Pipeline run info from DB
        pipeline_info = self._get_last_pipeline_run()
        return web.json_response({
            "discord_connected": self._discord_connected,
            "sync_running": self._sync_running,
            "last_sync": self._last_sync,
            "last_sync_result": self._last_sync_result,
            "last_pipeline_run": pipeline_info,
        })

    async def _discord_channels(self, _request: web.Request) -> web.Response:
        """Return text channels the bot can see, grouped by guild."""
        if not self._discord_client or not self._discord_connected:
            return web.json_response(
                {"error": "Discord not connected"}, status=503)

        channels = []
        for guild in self._discord_client.guilds:
            for ch in guild.text_channels:
                channels.append({
                    "id": str(ch.id),
                    "name": ch.name,
                    "guild_id": str(guild.id),
                    "guild_name": guild.name,
                })
        return web.json_response({"channels": channels})

    async def _channel_pending(self, request: web.Request) -> web.Response:
        """Preview pending Discord messages for a channel — detect turns without storing."""
        if not self._discord_client or not self._discord_connected:
            return web.json_response({"error": "Discord not connected"}, status=503)

        channel_id = request.match_info["channel_id"]
        # fetch_channel() makes a REST call — works even if not in cache.
        # get_channel() only hits the local cache and returns None right after
        # the gateway connects (e.g. straight out of the setup wizard), which
        # made a fresh install's per-civ sync silently 404 while the global
        # sync (bot/main.py, already using fetch_channel()) worked fine.
        try:
            channel = await self._discord_client.fetch_channel(int(channel_id))
        except Exception:
            return web.json_response({"error": "Channel not found"}, status=404)

        # Find last known message timestamp for this channel
        conn = sqlite3.connect(self.config.db_path)
        row = conn.execute(
            "SELECT MAX(timestamp) FROM turn_raw_messages WHERE discord_channel_id = ?",
            (channel_id,),
        ).fetchone()
        conn.close()

        after_dt = None
        if row and row[0]:
            try:
                from datetime import datetime, timezone
                after_dt = datetime.fromisoformat(row[0]).replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                pass

        # Fetch new messages from Discord (without storing)
        messages = []
        async for msg in channel.history(limit=None, after=after_dt, oldest_first=True):
            # Don't filter bots/webhooks — GM turns are often posted via bots
            if not msg.content and not msg.attachments:
                continue
            messages.append({
                "id": str(msg.id),
                "author": msg.author.display_name,
                "author_id": str(msg.author.id),
                "content": msg.content[:200] if msg.content else "",
                "timestamp": msg.created_at.isoformat(),
            })

        # Turn detection: group consecutive messages by author type (GM vs player)
        # Check by Discord user ID first (immutable), then fallback to name prefix
        gm_ids = set(self.config.gm_discord_ids)
        gm_names_lower = [g.lower() for g in self.config.gm_authors]
        def _is_gm(author_id: str, name: str) -> bool:
            if author_id in gm_ids:
                return True
            nl = name.lower()
            return any(nl.startswith(g) for g in gm_names_lower)

        # Debug: log unique authors and their GM status
        unique_authors = {(m["author_id"], m["author"]) for m in messages}
        for aid, aname in sorted(unique_authors):
            log.info("Author: %r (id=%s) -> is_gm=%s", aname, aid, _is_gm(aid, aname))

        turns = []
        last_is_gm = None
        for m in messages:
            is_gm = _is_gm(m["author_id"], m["author"])
            if is_gm != last_is_gm:
                turns.append({"is_gm": is_gm, "messages": [m]})
                last_is_gm = is_gm
            else:
                turns[-1]["messages"].append(m)

        gm_turns = [t for t in turns if t["is_gm"]]
        player_turns = [t for t in turns if not t["is_gm"]]

        # Build a readable turn summary for preview
        turn_preview = []
        for t in turns:
            first_msg = t["messages"][0]
            content_preview = first_msg["content"][:150]
            turn_preview.append({
                "type": "MJ" if t["is_gm"] else "PJ",
                "author": first_msg["author"],
                "messages": len(t["messages"]),
                "preview": content_preview,
            })

        # Include unique authors with IDs so Flutter can offer "set as GM" action
        unique_authors = []
        seen = set()
        for m in messages:
            key = m["author_id"]
            if key not in seen:
                seen.add(key)
                unique_authors.append({
                    "id": m["author_id"],
                    "name": m["author"],
                    "is_gm": _is_gm(m["author_id"], m["author"]),
                })

        return web.json_response({
            "channel_id": channel_id,
            "new_messages": len(messages),
            "gm_turns": len(gm_turns),
            "player_turns": len(player_turns),
            "turns": turn_preview,
            "authors": unique_authors,
        })

    async def _channel_sync(self, request: web.Request) -> web.Response:
        """Fetch + pipeline for a single channel — returns 202 immediately, runs in background.
        Query params:
          turns=0,1,2  — only import specific turn indices (from /pending)
          If omitted, imports all.
        Flutter polls /progress to track completion.
        """
        if self._sync_running:
            return web.json_response({"error": "Sync already running"}, status=409)

        channel_id = request.match_info["channel_id"]
        turns_param = request.query.get("turns")  # e.g. "0,2,3"

        if not self._discord_client or not self._discord_connected:
            return web.json_response({"error": "Discord not connected"}, status=503)

        # fetch_channel() makes a REST call — works even if not in cache (see
        # the identical comment in _channel_pending above).
        try:
            channel = await self._discord_client.fetch_channel(int(channel_id))
        except Exception:
            return web.json_response({"error": "Channel not found"}, status=404)

        # Validate turn indices before launching background task
        selected_indices: set[int] | None = None
        if turns_param is not None:
            if not turns_param.strip():
                return web.json_response({"error": "turns parameter cannot be empty"}, status=400)
            try:
                selected_indices = set(int(x) for x in turns_param.split(",") if x.strip())
            except ValueError:
                return web.json_response({"error": "Invalid turn indices"}, status=400)

        self._sync_running = True

        async def _run_bg():
            try:
                if selected_indices is not None:
                    count = await self._selective_fetch(channel, channel_id, selected_indices)
                else:
                    from .fetcher import fetch_and_store
                    count = await fetch_and_store(channel, self.config.db_path)

                import sys
                def _pipeline() -> dict:
                    try:
                        sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
                        from pipeline.pipeline.runner import run_pipeline
                        from pipeline.pipeline.llm_provider import create_provider
                        from pipeline.pipeline.ingestion import fetch_unprocessed_messages
                        from pipeline.pipeline.db import get_connection
                        import pipeline.pipeline.runner as _runner
                        if self.config.gm_authors:
                            _runner.GM_AUTHORS = set(self.config.gm_authors)

                        # Look up the civ associated with this channel — isolate to this civ only
                        _conn = get_connection(self.config.db_path)
                        row = _conn.execute(
                            "SELECT id, name, player_name FROM civ_civilizations WHERE discord_channel_id = ?",
                            (channel_id,)
                        ).fetchone()
                        _conn.close()
                        if row is None:
                            return {"error": f"No civ associated with channel {channel_id}"}

                        civ_id, civ_name, player_name = row["id"], row["name"], row["player_name"]
                        messages = fetch_unprocessed_messages(self.config.db_path, channel_id)
                        if not messages:
                            return {"turns_created": 0, "entities_extracted": 0, "skipped": "no_new_messages"}

                        provider = create_provider(
                            self.config.llm_provider, api_key=self.config.pipeline_llm_key)
                        return run_pipeline(
                            db_path=self.config.db_path,
                            civ_name=civ_name,
                            player_name=player_name,
                            use_llm=True,
                            wiki_dir=self.config.wiki_dir,
                            track_progress=True,
                            model=self.config.ollama_model,
                            provider=provider,
                            extraction_version=self.config.extraction_version,
                            # Bot mode — skip steps 1-4
                            messages=messages,
                            civ_id=civ_id,
                            channel_id=channel_id,
                            civ_index=1,
                            civ_total=1,
                        )
                    except ImportError:
                        return {"error": "pipeline not available"}

                try:
                    pipeline_result = await asyncio.to_thread(_pipeline)
                except Exception as exc:
                    log.exception("Pipeline failed")
                    self._last_sync_result = {"error": str(exc)}
                    return

                self._last_sync = time.time()
                self._last_sync_result = {"messages_fetched": count, "pipeline": pipeline_result}
                log.info("Channel sync completed: %d messages fetched", count)
            except Exception as exc:
                log.exception("Background channel sync failed")
                self._last_sync_result = {"error": str(exc)}
            finally:
                # Always reset sync flag — no matter what happens
                self._sync_running = False

        asyncio.ensure_future(_run_bg())
        return web.json_response({"status": "started"}, status=202)

    async def _selective_fetch(self, channel, channel_id: str,
                                selected_indices: set[int]) -> int:
        """Fetch messages from Discord, group into turns, store only selected turn indices."""
        conn = sqlite3.connect(self.config.db_path)
        try:
            row = conn.execute(
                "SELECT MAX(timestamp) FROM turn_raw_messages WHERE discord_channel_id = ?",
                (channel_id,),
            ).fetchone()

            after_dt = None
            if row and row[0]:
                try:
                    from datetime import datetime, timezone
                    after_dt = datetime.fromisoformat(row[0]).replace(tzinfo=timezone.utc)
                except (ValueError, TypeError):
                    pass

            # Fetch all messages — filter empty BEFORE grouping (same as _channel_pending)
            all_msgs = []
            async for msg in channel.history(limit=None, after=after_dt, oldest_first=True):
                if not msg.content and not msg.attachments:
                    continue
                all_msgs.append(msg)

            # Group into turns (same logic as _channel_pending)
            gm_ids = set(self.config.gm_discord_ids)
            gm_names_lower = [g.lower() for g in self.config.gm_authors]
            turns: list[list] = []
            last_is_gm = None
            for msg in all_msgs:
                aid = str(msg.author.id)
                nl = msg.author.display_name.lower()
                is_gm = aid in gm_ids or any(nl.startswith(g) for g in gm_names_lower)
                if is_gm != last_is_gm:
                    turns.append([msg])
                    last_is_gm = is_gm
                else:
                    turns[-1].append(msg)

            # Store only messages from selected turns
            count = 0
            for idx in selected_indices:
                if idx >= len(turns):
                    continue
                for msg in turns[idx]:
                    try:
                        conn.execute(
                            """INSERT OR IGNORE INTO turn_raw_messages
                               (discord_message_id, discord_channel_id, author_id, author_name,
                                content, timestamp, attachments)
                               VALUES (?, ?, ?, ?, ?, ?, ?)""",
                            (
                                str(msg.id),
                                channel_id,
                                str(msg.author.id),
                                msg.author.display_name,
                                msg.content or "",
                                msg.created_at.isoformat(),
                                json.dumps([a.url for a in msg.attachments]) if msg.attachments else None,
                            ),
                        )
                        count += 1
                    except Exception:
                        pass
            conn.commit()
            return count
        finally:
            conn.close()

    async def _progress(self, _request: web.Request) -> web.Response:
        """Return current pipeline progress for UI polling.
        Always includes sync_running so Flutter can detect completion.
        """
        progress_info = self._get_current_progress()
        progress_info["sync_running"] = self._sync_running
        return web.json_response(progress_info)

    async def _sync_preview(self, _request: web.Request) -> web.Response:
        """GET /sync/preview — per-civ count of unprocessed messages already in DB.
        Does NOT fetch from Discord. Fast, synchronous.
        Returns: {"civs": [{"name": "Confluence", "channel_id": "...", "pending_messages": 42}]}
        """
        conn = sqlite3.connect(self.config.db_path)
        conn.row_factory = sqlite3.Row
        try:
            civs = conn.execute(
                "SELECT id, name, discord_channel_id FROM civ_civilizations "
                "WHERE discord_channel_id IS NOT NULL AND discord_channel_id != ''"
            ).fetchall()

            result = []
            for civ in civs:
                # Count messages for this channel not yet assigned to any turn.
                # Mirrors fetch_unprocessed_messages() in pipeline/ingestion.py.
                count = conn.execute(
                    """SELECT COUNT(*) FROM turn_raw_messages
                       WHERE discord_channel_id = ?
                         AND id NOT IN (
                           SELECT value FROM turn_turns, json_each(turn_turns.raw_message_ids)
                         )""",
                    (civ["discord_channel_id"],),
                ).fetchone()[0]
                result.append({
                    "civ_id": civ["id"],
                    "name": civ["name"],
                    "channel_id": civ["discord_channel_id"],
                    "pending_messages": count,
                })
        finally:
            conn.close()

        return web.json_response({"civs": result})

    async def _sync(self, _request: web.Request) -> web.Response:
        """Global sync — returns 202 immediately, runs in background.
        Flutter polls /progress to track completion.
        """
        if self._sync_running:
            return web.json_response({"error": "Sync already in progress"}, status=409)

        if not self.on_sync:
            return web.json_response({"error": "No sync handler configured"}, status=503)

        self._sync_running = True

        async def _run_bg():
            try:
                result = await self.on_sync()
                self._last_sync = time.time()
                self._last_sync_result = result
                log.info("Global sync completed")
            except Exception as exc:
                log.exception("Global sync failed")
                self._last_sync_result = {"error": str(exc)}
            finally:
                self._sync_running = False

        asyncio.ensure_future(_run_bg())
        return web.json_response({"status": "started"}, status=202)

    async def _chat(self, request: web.Request) -> web.StreamResponse:
        """POST /chat — NDJSON stream of agent events during a turn.

        Request body: {"message": "...", "session_id": "optional-uuid"}

        One JSON object per line, streamed as events happen:
            {"type": "tool_start", "name": "...", "input_summary": "..."}
            {"type": "tool_result", "name": "...", "result": "...", ...}
            {"type": "thinking", "content": "..."}
            {"type": "text", "content": "..."}
            {"type": "done", "session_id": "uuid"}
            {"type": "error", "message": "..."}
        """
        if self._agent is None:
            return web.json_response(
                {"error": "Agent not configured (missing ETHERYALE_API_KEY?)"},
                status=503,
            )

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        message = body.get("message", "").strip()
        if not message:
            return web.json_response({"error": "Empty message"}, status=400)

        session_id = body.get("session_id")
        # Optional per-request overrides from the Flutter chat pickers; each falls back
        # to the configured default when absent.
        model = body.get("model") or None
        effort = body.get("effort") or None            # low|medium|high|xhigh|max
        show_thinking = bool(body.get("show_thinking"))  # ask for a readable reasoning summary

        # Load or create session
        if session_id:
            session = self._session_manager.load_session(session_id)
            if not session:
                return web.json_response({"error": f"Session {session_id} not found"}, status=404)
        else:
            # Create anonymous session scoped to current game DB (Fix 2)
            # Note: create_session generates its own UUID internally —
            # we must use session.session_id, not a local UUID.
            temp_label = str(uuid.uuid4())[:8]
            session = self._session_manager.create_session(
                f"Conversation {temp_label}",
                db_path=self.config.db_path,
            )
            session_id = session.session_id

        # Build optimized history: uses latest compress/resume as checkpoint
        # instead of sending ALL messages to the LLM
        history = self._session_manager.build_llm_history(session.session_id)

        # NDJSON stream — each event is one JSON line
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "application/x-ndjson",
                "Cache-Control": "no-cache",
            },
        )
        await resp.prepare(request)

        async def _write(event_type: str, data: dict) -> None:
            payload = {"type": event_type, **data}
            line = json.dumps(payload, ensure_ascii=False) + "\n"
            await resp.write(line.encode("utf-8"))

        # Bound BEFORE the loop: they were only assigned inside the `event_type ==
        # "text"` branch, yet used after it (_auto_tag_civs). A turn that ends without a
        # final text — which is exactly what an upstream proxy failure does — then raised
        # UnboundLocalError, and that replaced the real cause in the error sent to the
        # user. The failure masked its own diagnosis.
        tool_calls: list[dict] = []
        response_text = ""

        try:
            # Stream events from the async generator in real time
            async for event_type, data in self._agent.answer_streaming(
                history, message, model=model, effort=effort, show_thinking=show_thinking,
            ):
                await _write(event_type, data)

                # When we get the final text, persist conversation in DB
                if event_type == "text":
                    response_text = data.get("content", "")
                    tool_calls = data.get("tool_calls", [])

                    # Persist user message
                    self._session_manager.save_message(
                        session_id,
                        ChatMessage(role="user", content=message)
                    )

                    # Persist assistant response — fold tool result summaries
                    # into the content so they're part of the LLM context on reload.
                    # Raw tool_use/tool_result blocks are NOT persisted; only the
                    # compact text summary survives in the conversation history.
                    enriched_content = response_text
                    if tool_calls:
                        tc_lines = []
                        for tc in tool_calls:
                            name = tc.get("name", "tool")
                            inp = tc.get("input_summary", "")
                            res = tc.get("result_summary", "")
                            tc_lines.append(f"[{name}({inp}) -> {res}]")
                        # Prepend tool context before the response text
                        enriched_content = "\n".join(tc_lines) + "\n\n" + response_text

                    self._session_manager.save_message(
                        session_id,
                        ChatMessage(
                            role="assistant",
                            content=enriched_content,
                            tool_calls=tool_calls
                        )
                    )

            # Auto-compaction when the history sent to the model got too big.
            compaction = await self._compact_session(session_id, manual=False)
            if compaction["status"] == "compacted":
                await _write("compress", {"content": compaction["summary"]})

            # Emit final context estimate based on persisted history — the accurate
            # token count for the NEXT message. The persisted history is already
            # plain {role, content} text (checkpoint-compressed), so there is no
            # separate "compressed" figure: raw == compressed.
            from .agent import _estimate_tokens
            final_history = self._session_manager.build_llm_history(session_id)
            final_tokens = _estimate_tokens(final_history)
            await _write("context_estimate", {
                "raw_tokens": final_tokens,
                "compressed_tokens": final_tokens,
                "round": -1,  # -1 = post-response final estimate
            })

            # Include session name + tags in done event for AppBar display
            session = self._session_manager.load_session(session_id)
            session_name = session.name if session else ""
            session_tags = session.tags if session else []
            await _write("done", {
                "session_id": session_id,
                "session_name": session_name,
                "session_tags": session_tags,
            })

            # Auto-tag session with civilizations referenced in this turn
            self._auto_tag_civs(session_id, tool_calls)

        except Exception as exc:
            log.exception("Agent error in /chat")
            await _write("error", {"message": str(exc)})

        await resp.write_eof()
        return resp

    async def _chat_models(self, request: web.Request) -> web.Response:
        """GET /chat/models — models the proxy serves + effort levels + defaults.

        Powers the Flutter model and effort pickers, so the UI never hardcodes the
        lists. Returns {models, default, efforts, default_effort}.
        """
        from .agent import EFFORT_LEVELS

        payload = {
            "models": [],
            "default": self.config.model,
            "efforts": list(EFFORT_LEVELS),
            "default_effort": self.config.default_effort,
        }
        if self._agent is not None:
            payload["models"] = await self._agent.list_models()
        return web.json_response(payload)

    async def _list_sessions(self, request: web.Request) -> web.Response:
        """GET /chat/sessions — List all active sessions.

        Only returns sessions scoped to the currently active game DB,
        so switching databases shows the right conversation history.
        """
        archived = request.query.get("archived", "false").lower() == "true"
        tag_filter = request.query.get("tag")

        # Filter sessions by the current game DB path (Fix 2)
        sessions = self._session_manager.list_sessions(
            archived=archived,
            tag_filter=tag_filter,
            db_path=self.config.db_path,
        )

        result = []
        for session in sessions:
            last_msg = session.messages[-1] if session.messages else None
            result.append({
                "session_id": session.session_id,
                "name": session.name,
                "message_count": len(session.messages),
                "tags": session.tags,
                "archived": session.archived,
                "created_at": session.created_at,
                "updated_at": session.updated_at,
                "last_message": last_msg.content[:100] if last_msg else None,
            })

        return web.json_response({"sessions": result, "total": len(result)})

    async def _create_session(self, request: web.Request) -> web.Response:
        """POST /chat/sessions — Create a new session."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        name = body.get("name", "").strip()
        if not name:
            return web.json_response({"error": "Session name required"}, status=400)

        # Scope the new session to the current game DB (Fix 2)
        session = self._session_manager.create_session(name, db_path=self.config.db_path)

        return web.json_response({
            "session_id": session.session_id,
            "name": session.name,
            "created_at": session.created_at,
        }, status=201)

    async def _rename_session(self, request: web.Request) -> web.Response:
        """POST /chat/sessions/{session_id}/rename — Rename a session."""
        session_id = request.match_info.get("session_id")

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        new_name = body.get("name", "").strip()
        if not new_name:
            return web.json_response({"error": "New name required"}, status=400)

        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": f"Session {session_id} not found"}, status=404)

        self._session_manager.rename_session(session_id, new_name)

        return web.json_response({"session_id": session_id, "name": new_name})

    async def _archive_session(self, request: web.Request) -> web.Response:
        """POST /chat/sessions/{session_id}/archive — Archive/unarchive a session."""
        session_id = request.match_info.get("session_id")

        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": f"Session {session_id} not found"}, status=404)

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        archived = body.get("archived", not session.archived)
        self._session_manager.toggle_archive(session_id, archived)

        return web.json_response({"session_id": session_id, "archived": archived})

    async def _delete_session(self, request: web.Request) -> web.Response:
        """DELETE /chat/sessions/{session_id} — Delete a session."""
        session_id = request.match_info.get("session_id")

        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": f"Session {session_id} not found"}, status=404)

        self._session_manager.delete_session(session_id)

        return web.json_response({"deleted": session_id})

    async def _duplicate_session(self, request: web.Request) -> web.Response:
        """POST /chat/sessions/{session_id}/duplicate — Clone une session avec tous ses messages."""
        session_id = request.match_info.get("session_id")
        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": f"Session {session_id} not found"}, status=404)

        # Crée une nouvelle session avec le même nom + " (copie)"
        new_name = f"{session.name} (copie)"
        new_session = self._session_manager.create_session(new_name, db_path=self.config.db_path)

        # Copie tous les messages dans l'ordre
        for msg in session.messages:
            self._session_manager.save_message(new_session.session_id, msg)

        # Copie les tags
        for tag in session.tags:
            self._session_manager.add_tag(new_session.session_id, tag)

        return web.json_response({
            "session_id": new_session.session_id,
            "name": new_name,
            "message_count": len(session.messages),
        }, status=201)

    async def _add_tag(self, request: web.Request) -> web.Response:
        """POST /chat/sessions/{session_id}/tags — Add a tag to a session."""
        session_id = request.match_info.get("session_id")

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        tag = body.get("tag", "").strip()
        if not tag:
            return web.json_response({"error": "Tag required"}, status=400)

        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": f"Session {session_id} not found"}, status=404)

        self._session_manager.add_tag(session_id, tag)

        return web.json_response({"session_id": session_id, "tag": tag})

    async def _remove_tag(self, request: web.Request) -> web.Response:
        """DELETE /chat/sessions/{session_id}/tags/{tag} — Remove a tag from a session."""
        session_id = request.match_info.get("session_id")
        tag = request.match_info.get("tag")

        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": f"Session {session_id} not found"}, status=404)

        if tag not in session.tags:
            return web.json_response({"error": f"Tag {tag} not in session"}, status=400)

        self._session_manager.remove_tag(session_id, tag)

        return web.json_response({"session_id": session_id, "removed_tag": tag})

    async def _get_session_messages(self, request: web.Request) -> web.Response:
        """GET /chat/sessions/{session_id}/messages — Load full message history for a session.

        Used by Flutter when switching sessions: loads past messages so the
        chat UI can display the conversation history from where it was left.
        """
        session_id = request.match_info["session_id"]
        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": "Session not found"}, status=404)

        messages = [
            {
                "role": msg.role,
                "content": msg.content,
                "message_type": msg.message_type,
                "tool_calls": msg.tool_calls,  # already a list of dicts
                "created_at": msg.created_at,
            }
            for msg in session.messages
        ]
        return web.json_response({"session_id": session_id, "messages": messages})

    async def _edit_message(self, request: web.Request) -> web.Response:
        """POST /chat/sessions/{session_id}/messages/{order}/edit

        Updates the content of a message at position {order}.
        Body: {"content": "new text"}
        """
        session_id = request.match_info["session_id"]
        try:
            order = int(request.match_info["order"])
        except ValueError:
            return web.json_response({"error": "order must be an integer"}, status=400)

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        content = body.get("content", "")
        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": "Session not found"}, status=404)

        self._session_manager.edit_message(session_id, order, content)
        return web.json_response({"ok": True, "order": order})

    async def _delete_session_messages(self, request: web.Request) -> web.Response:
        """DELETE /chat/sessions/{session_id}/messages?from_order=N

        Deletes all messages with message_order >= from_order.
        from_order defaults to 0 (deletes everything).
        Used by Flutter to truncate history after editing or retrying.
        """
        session_id = request.match_info["session_id"]
        try:
            from_order = int(request.rel_url.query.get("from_order", "0"))
        except ValueError:
            return web.json_response({"error": "from_order must be an integer"}, status=400)

        session = self._session_manager.load_session(session_id)
        if not session:
            return web.json_response({"error": "Session not found"}, status=404)

        deleted = self._session_manager.delete_messages_from(session_id, from_order)
        return web.json_response({"deleted": deleted, "from_order": from_order})

    async def _get_context_size(self, request: web.Request) -> web.Response:
        """GET /chat/sessions/{session_id}/context_size — Estimate context tokens.

        The persisted history is plain {role, content} text (already checkpoint-
        compressed), so raw == compressed — the proxy handles prompt caching
        server-side, there is no separate client-side compression pass.
        """
        from .agent import _estimate_tokens

        session_id = request.match_info["session_id"]
        history = self._session_manager.build_llm_history(session_id)
        if not history:
            return web.json_response({
                "raw_tokens": 0, "compressed_tokens": 0,
            })

        tokens = _estimate_tokens(history)
        return web.json_response({
            "raw_tokens": tokens,
            "compressed_tokens": tokens,
        })

    def _auto_tag_civs(self, session_id: str, tool_calls: list[dict]) -> None:
        """Tag a session with any civilization names referenced in this turn's tool calls.

        Scans input_summary and result_summary of each tool call against the
        known civ list from the active DB. Silent no-op if DB not available or
        civ table empty (e.g. pipeline hasn't run yet).
        Does not add duplicate tags — SessionManager.add_tag is idempotent.
        """
        if not tool_calls or not self.config.db_path:
            return
        try:
            conn = sqlite3.connect(self.config.db_path, check_same_thread=False)
            civ_rows = conn.execute(
                "SELECT name FROM civ_civilizations ORDER BY LENGTH(name) DESC"
            ).fetchall()
            conn.close()
        except Exception:
            return  # DB not ready or table missing — silently skip

        if not civ_rows:
            return

        # Build searchable text from ALL tool call fields (input, summaries, full result).
        # The full result is critical: the LLM often passes a short name like "Confluence"
        # while the DB stores "Civilisation de la Confluence". The tool result always
        # contains the canonical name, so searching the full result catches it reliably.
        searchable = " ".join(
            f"{tc.get('input_summary', '')} {tc.get('result_summary', '')} {tc.get('result', '')}"
            for tc in tool_calls
        ).lower()

        # For each civ, build a set of tokens to match: the full name + each significant
        # word (≥4 chars, skips stopwords like "de", "la", "les"). This handles cases
        # where the LLM passes "Confluence" but the DB name is "Civilisation de la Confluence".
        _STOPWORDS = {"de", "la", "le", "les", "du", "des", "et", "en", "un", "une"}

        for (civ_name,) in civ_rows:
            tokens = {civ_name.lower()}
            for word in civ_name.lower().split():
                if len(word) >= 4 and word not in _STOPWORDS:
                    tokens.add(word)

            if any(tok in searchable for tok in tokens):
                try:
                    self._session_manager.add_tag(session_id, civ_name)
                    log.info("Auto-tagged session %s with civ: %s", session_id[:8], civ_name)
                except Exception:
                    pass  # Don't let tagging failure bubble up

    async def _reload_db(self, request: web.Request) -> web.Response:
        """POST /bot/reload-db — Hot-swap the active game database at runtime.

        Body: {"db_path": "/path/to/aurelm.db"}

        Updates config and reinitialises the SessionManager so subsequent
        session queries target the new DB. The agent's tool calls also pick up
        the new path immediately via self.config.db_path.
        """
        import os

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        db_path = body.get("db_path", "").strip()
        if not db_path:
            return web.json_response({"error": "db_path required"}, status=400)

        if not os.path.exists(db_path):
            return web.json_response(
                {"error": f"Database not found: {db_path}"}, status=404
            )

        old_path = self.config.db_path
        # Reload full config from aurelm_config.json next to new DB
        # (gm_authors, channels, llm settings may differ per DB)
        from .config import load_config
        new_config = load_config(db_path, port_override=self.config.bot_port)
        # Preserve secrets that came from env vars (not in per-DB config)
        if not new_config.discord_token and self.config.discord_token:
            new_config.discord_token = self.config.discord_token
        if not new_config.anthropic_api_key and self.config.anthropic_api_key:
            new_config.anthropic_api_key = self.config.anthropic_api_key
        self.config = new_config
        # Reinitialise SessionManager so it points to the new DB file
        self._session_manager = SessionManager(db_path)

        log.info("Hot-reloaded database: %s -> %s", old_path, db_path)
        return web.json_response({"ok": True, "db_path": db_path})

    async def _reload_config(self, request: web.Request) -> web.Response:
        """POST /reload-config — Reload aurelm_config.json from disk.

        Used after Flutter saves new gm_discord_ids or other config changes
        so the bot picks them up without a restart.
        """
        from .config import load_config
        new_config = load_config(self.config.db_path,
                                 port_override=self.config.bot_port)
        # Preserve secrets from env vars
        if not new_config.discord_token and self.config.discord_token:
            new_config.discord_token = self.config.discord_token
        if not new_config.anthropic_api_key and self.config.anthropic_api_key:
            new_config.anthropic_api_key = self.config.anthropic_api_key
        self.config = new_config
        log.info("Reloaded config: gm_authors=%s, gm_discord_ids=%s",
                 new_config.gm_authors, new_config.gm_discord_ids)
        return web.json_response({"ok": True})

    # ---------------------------------------------------------------------- #
    # Session compaction — the Melodicode model. Contract locked by
    # bot/tests/test_session_compaction.py.
    # ---------------------------------------------------------------------- #

    # Auto-compaction fires when the history actually SENT to the model
    # (build_llm_history, estimated tokens) reaches this size. WHY 60K and not
    # a share of the model window: every proxy model has >= 200K of window, so
    # the binding constraint is cost/latency per turn, not the window. Same value
    # as the chat's token badge maximum (chat_screen.dart, maxTokens: 60000).
    AUTO_COMPACT_TOKENS = 60_000

    async def _compact_session(self, session_id: str, *, manual: bool) -> dict:
        """One compaction pass. Returns a report dict, never raises.

        Report: {status: "compacted"|"noop", reason?, tokens_before,
        tokens_after, messages_summarized, kept_raw, summary?}.
        No-op reasons (nothing is installed, messages stay intact):
          concurrentPass  — a pass is already running for this session
          underThreshold  — auto pass below AUTO_COMPACT_TOKENS
          tooFewMessages  — nothing leaves the raw window
          summaryFailed   — the summarizer errored or returned nothing
          wouldGrow       — the summary is not smaller than what it replaces
        HOW: batch = raw window minus the kept tail (KEEP_RECENT for auto, the
        weight-bounded manual_keep_count for manual); the summarizer folds the
        previous checkpoint + batch into one block, installed with kept_raw.
        """
        from .agent import _estimate_tokens

        sm = self._session_manager
        tokens_before = _estimate_tokens(sm.build_llm_history(session_id))
        report = {"status": "noop", "tokens_before": tokens_before,
                  "tokens_after": tokens_before, "messages_summarized": 0, "kept_raw": 0}

        if self._agent is None:
            return {**report, "reason": "agentUnavailable"}
        if session_id in self._compacting:
            return {**report, "reason": "concurrentPass"}
        if not manual and tokens_before < self.AUTO_COMPACT_TOKENS:
            return {**report, "reason": "underThreshold"}

        self._compacting.add(session_id)
        try:
            keep = sm.manual_keep_count(session_id) if manual else sm.KEEP_RECENT
            batch = sm.get_messages_for_compression(session_id, keep_recent=keep)
            if not batch:
                return {**report, "reason": "tooFewMessages"}
            previous = sm.get_latest_checkpoint_summary(session_id)

            summary = await self._agent.summarize_session(
                previous, [{"role": m.role, "content": m.content} for m in batch],
            )
            if not summary:
                log.warning("Session %s: compaction summary failed — nothing installed",
                            session_id[:8])
                return {**report, "reason": "summaryFailed"}

            replaced = _estimate_tokens(
                ([{"content": previous}] if previous else [])
                + [{"content": m.content} for m in batch]
            )
            if _estimate_tokens([{"content": summary}]) >= replaced:
                log.warning("Session %s: compaction summary would grow the context — "
                            "not installed", session_id[:8])
                return {**report, "reason": "wouldGrow"}

            sm.add_compress_block(session_id, summary, kept_raw=keep)
            tokens_after = _estimate_tokens(sm.build_llm_history(session_id))
            log.info("Session %s: compacted %d messages, ~%d -> ~%d tokens (%s)",
                     session_id[:8], len(batch), tokens_before, tokens_after,
                     "manual" if manual else "auto")
            return {"status": "compacted", "tokens_before": tokens_before,
                    "tokens_after": tokens_after, "messages_summarized": len(batch),
                    "kept_raw": keep, "summary": summary}
        except Exception:
            # A compaction failure must never break the chat turn.
            log.exception("Session compaction failed for %s", session_id[:8])
            return {**report, "reason": "summaryFailed"}
        finally:
            self._compacting.discard(session_id)

    # ---------------------------------------------------------------------- #
    # Trash (corbeille) — see bot/trash.py. The restore logic lives in Python
    # (FK-graph snapshot), so the Flutter screen goes through these routes
    # instead of re-implementing it in Dart.
    # ---------------------------------------------------------------------- #

    async def _trash_list(self, _request: web.Request) -> web.Response:
        """GET /trash — items still restorable, newest first."""
        from . import trash
        conn = sqlite3.connect(self.config.db_path)
        try:
            return web.json_response({"items": trash.list_pending(conn, limit=200)})
        finally:
            conn.close()

    # Tables the GM may delete from the app THROUGH the trash, with how to label
    # the item and which rows outside the FK graph go with it. Anything else is
    # refused: the app keeps its own direct deletes for UI-only data (map
    # assets, favorites), which are not game data.
    _GM_TRASH_TABLES = {
        "notes": ("note", "SELECT 'Note #' || id || ' « ' || COALESCE(NULLIF(title, ''), '(sans titre)') || ' »' FROM notes WHERE id = ?"),
        "entity_aliases": ("alias", "SELECT 'Alias « ' || a.alias || ' » de ' || e.canonical_name FROM entity_aliases a JOIN entity_entities e ON e.id = a.entity_id WHERE a.id = ?"),
        "civ_aliases": ("civAlias", "SELECT 'Alias de civ « ' || a.alias_name || ' » (' || c.name || ')' FROM civ_aliases a JOIN civ_civilizations c ON c.id = a.civ_id WHERE a.id = ?"),
        "civ_civilizations": ("civilization", "SELECT 'Civilisation « ' || name || ' » et toutes ses données' FROM civ_civilizations WHERE id = ?"),
        "agent_memory": ("memory", "SELECT 'Mémoire « ' || mem_key || ' »' FROM agent_memory WHERE id = ?"),
    }

    async def _trash_delete(self, request: web.Request) -> web.Response:
        """POST /trash/delete {table, id, reason?} — a GM delete from the app.

        Same trash as the agent's deleteData (deleted_by = 'mj'), so the
        Corbeille screen restores both. 200 {trash_id, label} | 400 | 404.
        """
        from . import trash
        try:
            body = await request.json()
            table = str(body.get("table") or "")
            row_id = int(body.get("id"))
        except Exception:
            return web.json_response({"error": "corps attendu : {table, id}"}, status=400)
        spec = self._GM_TRASH_TABLES.get(table)
        if spec is None:
            return web.json_response({
                "error": f"table non gérée par la corbeille : {table}. "
                         f"Tables possibles : {', '.join(self._GM_TRASH_TABLES)}"}, status=400)
        kind, label_sql = spec
        conn = sqlite3.connect(self.config.db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            row = conn.execute(label_sql, (row_id,)).fetchone()
            if row is None:
                return web.json_response({"error": f"{table} #{row_id} introuvable"}, status=404)
            extra = []
            if table == "civ_civilizations":
                # Raw Discord messages are linked by channel id, not by FK:
                # the app used to delete them after the civ — keep them in the
                # same trash item so a restore brings the source text back.
                ch = conn.execute("SELECT discord_channel_id FROM civ_civilizations WHERE id = ?",
                                  (row_id,)).fetchone()[0]
                if ch:
                    extra.append(("turn_raw_messages", {"discord_channel_id": ch}))
            trash_id = trash.move_to_trash(
                conn, kind=kind, label=row[0], table=table, where={"id": row_id},
                reason=body.get("reason"), deleted_by="mj", extra=extra)
            return web.json_response({"trash_id": trash_id, "label": row[0]})
        finally:
            conn.close()

    async def _trash_restore(self, request: web.Request) -> web.Response:
        """POST /trash/{trash_id}/restore — 200 {id, kind, label} | 409 {error}."""
        from . import trash
        try:
            trash_id = int(request.match_info["trash_id"])
        except ValueError:
            return web.json_response({"error": "trash_id invalide"}, status=400)
        conn = sqlite3.connect(self.config.db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            return web.json_response(trash.restore(conn, trash_id))
        except trash.RestoreError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        finally:
            conn.close()

    async def _compact_session_route(self, request: web.Request) -> web.Response:
        """POST /chat/sessions/{session_id}/compact — manual compaction ("Compacter")."""
        session_id = request.match_info["session_id"]
        if not self._session_manager.load_session(session_id):
            return web.json_response({"error": "Session not found"}, status=404)
        return web.json_response(await self._compact_session(session_id, manual=True))

    # ---------------------------------------------------------------------- #
    # Helpers
    # ---------------------------------------------------------------------- #

    def _get_last_pipeline_run(self) -> dict | None:
        conn = sqlite3.connect(self.config.db_path)
        try:
            row = conn.execute(
                "SELECT id, started_at, completed_at, status, messages_processed, turns_created, entities_extracted, error_message "
                "FROM pipeline_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            return {
                "id": row[0],
                "started_at": row[1],
                "completed_at": row[2],
                "status": row[3],
                "messages_processed": row[4],
                "turns_created": row[5],
                "entities_extracted": row[6],
                "error_message": row[7],
            }
        except Exception:
            return None
        finally:
            conn.close()

    def _get_current_progress(self) -> dict:
        """Retrieve current pipeline progress from DB.

        Returns:
            - If a pipeline run is in progress: {'status': 'running', 'run_id': ..., 'phases': [...]}
            - If no active run: {'status': 'idle'}
        """
        conn = sqlite3.connect(self.config.db_path)
        conn.row_factory = sqlite3.Row
        try:
            # Get the latest running pipeline run
            run_row = conn.execute(
                "SELECT id, started_at FROM pipeline_runs WHERE status = 'running' ORDER BY id DESC LIMIT 1"
            ).fetchone()

            if not run_row:
                return {"status": "idle"}

            run_id = run_row["id"]
            started_at = run_row["started_at"]

            # Get progress entries for this run — SELECT * to survive optional columns
            # (civ_index, civ_total, llm_model added later via ALTER TABLE)
            progress_rows = conn.execute(
                """SELECT * FROM pipeline_progress
                   WHERE pipeline_run_id = ?
                   ORDER BY updated_at DESC""",
                (run_id,),
            ).fetchall()

            phases = []
            for row in progress_rows:
                phases.append({
                    "phase": row["phase"],
                    "civ_id": row["civ_id"],
                    "civ_name": row["civ_name"],
                    "total_units": row["total_units"],
                    "current_unit": row["current_unit"],
                    "unit_type": row["unit_type"],
                    "status": row["status"],
                    "stage_name": row["stage_name"],
                    "llm_calls_done": row["llm_calls_done"],
                    "llm_calls_total": row["llm_calls_total"],
                    "turn_number": row["turn_number"],
                    "updated_at": row["updated_at"],
                    "civ_index": row["civ_index"] if "civ_index" in row.keys() else None,
                    "civ_total": row["civ_total"] if "civ_total" in row.keys() else None,
                    "llm_model": row["llm_model"] if "llm_model" in row.keys() else None,
                })

            return {
                "status": "running",
                "run_id": run_id,
                "started_at": started_at,
                "phases": phases,
            }

        except Exception as exc:
            log.exception("Failed to get progress")
            return {"status": "error", "error": str(exc)}
        finally:
            conn.close()

    # ---------------------------------------------------------------------- #
    # Notes CRUD
    # ---------------------------------------------------------------------- #

    async def _list_notes(self, request: web.Request) -> web.Response:
        """GET /notes?entity_id=X  or  ?subject_id=X  or  ?turn_id=X"""
        entity_id  = request.rel_url.query.get("entity_id")
        subject_id = request.rel_url.query.get("subject_id")
        turn_id    = request.rel_url.query.get("turn_id")

        if not any([entity_id, subject_id, turn_id]):
            return web.json_response(
                {"error": "Provide entity_id, subject_id, or turn_id"}, status=400
            )

        conditions, params = [], []
        if entity_id:
            conditions.append("entity_id = ?")
            params.append(int(entity_id))
        if subject_id:
            conditions.append("subject_id = ?")
            params.append(int(subject_id))
        if turn_id:
            conditions.append("turn_id = ?")
            params.append(int(turn_id))

        where = " OR ".join(conditions)
        conn = sqlite3.connect(self.config.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                f"SELECT id, entity_id, subject_id, turn_id, title, content, created_at, updated_at "
                f"FROM notes WHERE {where} ORDER BY created_at DESC",
                params,
            ).fetchall()
            return web.json_response([dict(r) for r in rows])
        finally:
            conn.close()

    async def _create_note(self, request: web.Request) -> web.Response:
        """POST /notes  body: {entity_id|subject_id|turn_id, title, content}"""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        entity_id  = body.get("entity_id")
        subject_id = body.get("subject_id")
        turn_id    = body.get("turn_id")
        title      = body.get("title", "").strip()
        content    = body.get("content", "").strip()

        if not any([entity_id, subject_id, turn_id]):
            return web.json_response(
                {"error": "Provide entity_id, subject_id, or turn_id"}, status=400
            )

        conn = sqlite3.connect(self.config.db_path)
        try:
            cursor = conn.execute(
                "INSERT INTO notes (entity_id, subject_id, turn_id, title, content) VALUES (?,?,?,?,?)",
                (entity_id, subject_id, turn_id, title, content),
            )
            conn.commit()
            note_id = cursor.lastrowid
            row = conn.execute(
                "SELECT id, entity_id, subject_id, turn_id, title, content, created_at, updated_at "
                "FROM notes WHERE id = ?",
                (note_id,),
            ).fetchone()
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT id, entity_id, subject_id, turn_id, title, content, created_at, updated_at "
                "FROM notes WHERE id = ?",
                (note_id,),
            ).fetchone()
            return web.json_response(dict(row), status=201)
        finally:
            conn.close()

    async def _update_note(self, request: web.Request) -> web.Response:
        """PUT /notes/{note_id}  body: {title, content}"""
        note_id = int(request.match_info["note_id"])
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        title   = body.get("title", "").strip()
        content = body.get("content", "").strip()

        conn = sqlite3.connect(self.config.db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                "UPDATE notes SET title = ?, content = ?, updated_at = datetime('now') WHERE id = ?",
                (title, content, note_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT id, entity_id, subject_id, turn_id, title, content, created_at, updated_at "
                "FROM notes WHERE id = ?",
                (note_id,),
            ).fetchone()
            if not row:
                return web.json_response({"error": "Note not found"}, status=404)
            return web.json_response(dict(row))
        finally:
            conn.close()

    async def _delete_note(self, request: web.Request) -> web.Response:
        """DELETE /notes/{note_id}"""
        note_id = int(request.match_info["note_id"])
        conn = sqlite3.connect(self.config.db_path)
        try:
            conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
            conn.commit()
            return web.json_response({"ok": True})
        finally:
            conn.close()
