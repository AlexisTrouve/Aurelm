"""Regression tests: chat session compaction must never drop conversation content.

WHY: measured on 2026-09-26 — after the 2nd automatic compaction the agent's
history (build_llm_history) no longer contained ANY trace of messages 1-20:
  - only the LATEST checkpoint block is injected, and each compress block
    summarized only its own batch, so the previous summary was silently dropped;
  - the 10 "kept recent" messages of a compaction were never summarized by the
    next one (it only looked at messages AFTER the checkpoint), so they fell out
    of the window without a trace.
On a long session Arthur's agent forgot the start of the conversation.

HOW these tests isolate the bug: a fake summarizer returns everything it is
given (previous summary + batch), verbatim. Any message missing from the final
history was therefore dropped by the compaction plumbing, not by an LLM.
"""
from __future__ import annotations

import asyncio

import pytest

from bot.migrations import apply_migrations
from bot.sessions import ChatMessage, SessionManager


# --------------------------------------------------------------------------- #
# Fixtures / helpers
# --------------------------------------------------------------------------- #

@pytest.fixture
def sm(tmp_path):
    db = str(tmp_path / "compaction.db")
    apply_migrations(db)
    return SessionManager(db)


def _say(sm: SessionManager, sid: str, i: int, content: str | None = None) -> None:
    """Persist message #i, alternating user/assistant like a real chat."""
    sm.save_message(sid, ChatMessage(
        role="user" if i % 2 else "assistant",
        content=content or f"MSG{i:02d}",
    ))


def _fake_summary(previous: str | None, batch: list[ChatMessage]) -> str:
    """Lossless stand-in for the LLM summarizer: keeps everything it is given."""
    parts = [previous] if previous else []
    parts += [m.content for m in batch]
    return "SUMMARY[" + " ".join(parts) + "]"


def _compact(sm: SessionManager, sid: str) -> None:
    """One compaction step, as the server does it (compress phase)."""
    batch = sm.get_messages_for_compression(sid)
    assert batch, "compaction triggered with nothing to compress"
    previous = sm.get_latest_checkpoint_summary(sid)
    sm.add_compress_block(sid, _fake_summary(previous, batch))


def _history_text(sm: SessionManager, sid: str) -> str:
    return " ".join(m["content"] for m in sm.build_llm_history(sid))


def _missing(text: str, upto: int) -> list[str]:
    return [f"MSG{i:02d}" for i in range(1, upto + 1) if f"MSG{i:02d}" not in text]


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #

def test_two_message_triggered_compactions_lose_nothing(sm):
    """The exact scenario measured: 20 msgs, compact, 20 more, compact."""
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i)
    _compact(sm, sid)
    for i in range(21, 41):
        _say(sm, sid, i)
    _compact(sm, sid)

    assert _missing(_history_text(sm, sid), 40) == []


def test_many_compactions_lose_nothing(sm):
    """Five rounds — the loss compounds with every round in the old code."""
    sid = sm.create_session("t").session_id
    n = 0
    for _ in range(5):
        for _ in range(20):
            n += 1
            _say(sm, sid, n)
        _compact(sm, sid)

    assert _missing(_history_text(sm, sid), n) == []


def test_token_triggered_compaction_with_few_new_messages_loses_nothing(sm):
    """The token threshold can fire with only a handful of new (huge) messages,
    so the messages kept raw by a compaction straddle the previous checkpoint.
    They must still be either raw in the history or inside the summary."""
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i)
    _compact(sm, sid)
    for i in range(21, 25):  # only 4 new messages, as a token-triggered run would
        _say(sm, sid, i, content=f"MSG{i:02d} " + "x" * 40_000)
    _compact(sm, sid)

    assert _missing(_history_text(sm, sid), 24) == []


def test_history_keeps_recent_messages_raw_not_only_summarized(sm):
    """Compaction must still bound the context: the most recent messages stay
    raw, the older ones live only in the summary block (no duplication)."""
    sid = sm.create_session("t").session_id
    for i in range(1, 41):
        _say(sm, sid, i)
        if i in (20, 40):
            _compact(sm, sid)

    history = sm.build_llm_history(sid)
    raw = [m["content"] for m in history[2:]]  # [summary, ack, raw...]
    assert raw == [f"MSG{i:02d}" for i in range(31, 41)]


def test_server_feeds_previous_summary_to_summarizer(sm):
    """The server's compaction must hand the previous checkpoint summary to
    the summarizer, otherwise the new block replaces it and drops it."""
    from bot.config import BotConfig
    from bot.server import BotServer

    calls: list[dict] = []

    class _FakeAgent:
        async def summarize_for_compress(self, messages, mode="compress", previous_summary=None):
            calls.append({"mode": mode, "previous": previous_summary,
                          "messages": [m["content"] for m in messages]})
            return f"BLOCK{len(calls)}"

    server = BotServer(BotConfig(db_path=sm.db_path))
    server._session_manager = sm
    server._agent = _FakeAgent()
    sid = sm.create_session("t").session_id

    async def _write(*_a, **_k):
        return None

    for i in range(1, 21):
        _say(sm, sid, i)
    asyncio.run(server._maybe_compress_session(sid, _write))
    for i in range(21, 41):
        _say(sm, sid, i)
    asyncio.run(server._maybe_compress_session(sid, _write))

    compress_calls = [c for c in calls if c["mode"] == "compress"]
    assert len(compress_calls) == 2
    assert compress_calls[0]["previous"] is None
    assert compress_calls[1]["previous"] == "BLOCK1"
    # The 2nd batch must start where the 1st one's kept-raw window started.
    assert compress_calls[1]["messages"][0] == "MSG11"
