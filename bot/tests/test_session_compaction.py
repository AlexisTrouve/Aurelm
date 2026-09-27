"""Chat session compaction — the Melodicode model, applied to Aurelm.

WHAT is locked here:
  - ROLLING, lossless plumbing: each compaction folds the previous summary +
    every message leaving the raw window into ONE new summary; nothing falls
    between the history and the compaction batch (measured 2026-09-26: the old
    2-tier compress/resume dropped messages 1-20 after the 2nd compaction).
  - TRIGGER on the size of what is actually sent (estimated tokens of
    build_llm_history), not on a message count.
  - GUARDS (from Melodicode): a failed summary installs nothing (the old code
    stored "(Resume indisponible.)" as the new checkpoint -> total amnesia); a
    summary bigger than what it replaces is not installed; one pass at a time.
  - MANUAL compaction (the "Compacter" button): runs below the threshold and
    shrinks the kept-raw window so it is at most half of the conversation.
  - LEGACY sessions (old 'compress'/'resume' blocks, no kept_raw) still load.

HOW the plumbing is isolated: a fake summarizer returns everything it is given
(previous summary + batch), verbatim. A message missing from the final history
was therefore dropped by the compaction plumbing, never by an LLM.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from bot.migrations import apply_migrations
from bot.sessions import ChatMessage, SessionManager


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

@pytest.fixture
def sm(tmp_path):
    db = str(tmp_path / "compaction.db")
    apply_migrations(db)
    return SessionManager(db)


def _say(sm: SessionManager, sid: str, i: int, size: int = 0) -> None:
    """Persist message #i (odd = MJ, even = agent), optionally padded to [size]."""
    content = f"MSG{i:02d}" + (" " + "x" * size if size else "")
    sm.save_message(sid, ChatMessage(role="user" if i % 2 else "assistant", content=content))


def _fake_summary(previous: str | None, batch: list[ChatMessage]) -> str:
    """Lossless stand-in for the LLM: keeps everything, but only the MSG tags
    (so a summary never 'grows' past what it replaces)."""
    parts = [previous] if previous else []
    parts += [m.content.split(" ")[0] for m in batch]
    return "SUMMARY[" + " ".join(parts) + "]"


def _compact(sm: SessionManager, sid: str, keep: int | None = None) -> None:
    """One compaction step at the sessions layer, as the server performs it."""
    keep = SessionManager.KEEP_RECENT if keep is None else keep
    batch = sm.get_messages_for_compression(sid, keep_recent=keep)
    assert batch, "compaction triggered with nothing to compress"
    previous = sm.get_latest_checkpoint_summary(sid)
    sm.add_compress_block(sid, _fake_summary(previous, batch), kept_raw=keep)


def _history_text(sm: SessionManager, sid: str) -> str:
    return " ".join(m["content"] for m in sm.build_llm_history(sid))


def _missing(text: str, upto: int) -> list[str]:
    return [f"MSG{i:02d}" for i in range(1, upto + 1) if f"MSG{i:02d}" not in text]


class _FakeAgent:
    """Records summarize_session calls; returns a lossless tag summary, or
    whatever [reply] dictates (None = failure, a string = forced output)."""

    def __init__(self, reply="lossless"):
        self.calls: list[dict] = []
        self.reply = reply

    async def summarize_session(self, previous_summary, messages):
        self.calls.append({"previous": previous_summary,
                           "messages": [m["content"] for m in messages]})
        if self.reply != "lossless":
            return self.reply
        parts = [previous_summary] if previous_summary else []
        parts += [m["content"].split(" ")[0] for m in messages]
        return "SUMMARY[" + " ".join(parts) + "]"


def _server(sm: SessionManager, agent: _FakeAgent):
    from bot.config import BotConfig
    from bot.server import BotServer
    server = BotServer(BotConfig(db_path=sm.db_path))
    server._session_manager = sm
    server._agent = agent
    return server


# --------------------------------------------------------------------------- #
# Sessions layer — lossless rolling plumbing
# --------------------------------------------------------------------------- #

def test_two_compactions_lose_nothing(sm):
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
    sid = sm.create_session("t").session_id
    n = 0
    for _ in range(5):
        for _ in range(20):
            n += 1
            _say(sm, sid, n)
        _compact(sm, sid)
    assert _missing(_history_text(sm, sid), n) == []


def test_compaction_after_few_new_messages_loses_nothing(sm):
    """A size-triggered compaction can fire after only a few huge messages: the
    window it keeps raw then straddles the previous checkpoint."""
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i)
    _compact(sm, sid)
    for i in range(21, 25):
        _say(sm, sid, i, size=40_000)
    _compact(sm, sid)
    assert _missing(_history_text(sm, sid), 24) == []


def test_variable_kept_window_loses_nothing(sm):
    """A manual compaction keeps a SMALLER raw window; the next compaction must
    read that window size back from the block, not assume the default."""
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i)
    _compact(sm, sid, keep=2)
    for i in range(21, 41):
        _say(sm, sid, i)
    _compact(sm, sid)
    assert _missing(_history_text(sm, sid), 40) == []


def test_history_keeps_recent_messages_raw(sm):
    """Compaction still bounds the context: the last KEEP_RECENT messages stay
    raw, the older ones live only in the summary (no duplication)."""
    sid = sm.create_session("t").session_id
    for i in range(1, 41):
        _say(sm, sid, i)
        if i in (20, 40):
            _compact(sm, sid)
    history = sm.build_llm_history(sid)
    assert history[0]["content"].startswith("[RESUME")
    assert [m["content"] for m in history[2:]] == [f"MSG{i:02d}" for i in range(31, 41)]


def test_legacy_blocks_without_kept_raw_still_load(sm):
    """Sessions written by <=0.2.5 hold 'compress'/'resume' blocks with no
    kept_raw: they must read as checkpoints that kept the default window."""
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i)
    sm.save_message(sid, ChatMessage(role="assistant", content="OLD RESUME",
                                     message_type="resume"))
    for i in range(21, 25):
        _say(sm, sid, i)
    history = sm.build_llm_history(sid)
    assert "OLD RESUME" in history[0]["content"]
    raw = [m["content"] for m in history[2:]]
    assert raw == [f"MSG{i:02d}" for i in range(11, 25)]


def test_manual_keep_window_is_at_most_a_quarter_of_the_conversation(sm):
    """A few heavy recent messages would make the default 10-message tail most
    of the conversation — manual compaction shrinks it to <= 25% by weight,
    Melodicode's kManualCompactMaxTailShare (summarization_strategy.dart:240,
    measured there on an Aurelm chat that GREW under /compact)."""
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i, size=1_000)
    for i in range(21, 25):
        _say(sm, sid, i, size=3_000)
    keep = sm.manual_keep_count(sid)
    raw = sm.build_llm_history(sid)
    total = sum(len(m["content"]) for m in raw)
    tail = sum(len(m["content"]) for m in raw[-keep:])
    assert 2 <= keep < SessionManager.KEEP_RECENT
    assert tail <= total * 0.25


def test_manual_keep_window_never_below_last_exchange(sm):
    """Even when the last exchange alone exceeds the share, it stays raw
    (Melodicode's floor: 1 exchange) so the agent keeps the thread."""
    sid = sm.create_session("t").session_id
    for i in range(1, 11):
        _say(sm, sid, i)
    for i in range(11, 15):
        _say(sm, sid, i, size=20_000)
    assert sm.manual_keep_count(sid) == 2


# --------------------------------------------------------------------------- #
# Server layer — trigger, guards, manual endpoint
# --------------------------------------------------------------------------- #

def test_auto_compaction_does_nothing_below_threshold(sm):
    agent = _FakeAgent()
    server = _server(sm, agent)
    sid = sm.create_session("t").session_id
    for i in range(1, 31):  # many messages, few tokens: count no longer triggers
        _say(sm, sid, i)
    result = asyncio.run(server._compact_session(sid, manual=False))
    assert result["status"] == "noop" and result["reason"] == "underThreshold"
    assert agent.calls == []


def test_auto_compaction_over_threshold_folds_previous_summary(sm):
    agent = _FakeAgent()
    server = _server(sm, agent)
    server.AUTO_COMPACT_TOKENS = 1_000
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i, size=400)
    first = asyncio.run(server._compact_session(sid, manual=False))
    for i in range(21, 41):
        _say(sm, sid, i, size=400)
    second = asyncio.run(server._compact_session(sid, manual=False))

    assert first["status"] == second["status"] == "compacted"
    assert agent.calls[0]["previous"] is None
    assert agent.calls[1]["previous"].startswith("SUMMARY[")
    # 2nd batch starts where the 1st kept-raw window started.
    assert agent.calls[1]["messages"][0].startswith("MSG11")
    assert second["tokens_after"] < second["tokens_before"]
    assert _missing(_history_text(sm, sid), 40) == []


def test_failed_summary_installs_nothing(sm):
    """The old code stored '(Resume indisponible.)' as the new checkpoint —
    total amnesia on any proxy hiccup. A failure must keep messages intact."""
    server = _server(sm, _FakeAgent(reply=None))
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i)
    before = sm.build_llm_history(sid)
    result = asyncio.run(server._compact_session(sid, manual=True))
    assert result["status"] == "noop" and result["reason"] == "summaryFailed"
    assert sm.build_llm_history(sid) == before


def test_summary_that_would_grow_is_not_installed(sm):
    server = _server(sm, _FakeAgent(reply="Z" * 100_000))
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i)
    before = sm.build_llm_history(sid)
    result = asyncio.run(server._compact_session(sid, manual=True))
    assert result["status"] == "noop" and result["reason"] == "wouldGrow"
    assert sm.build_llm_history(sid) == before


def test_manual_compaction_runs_below_threshold_and_reports(sm):
    agent = _FakeAgent()
    server = _server(sm, agent)
    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i, size=200)
    result = asyncio.run(server._compact_session(sid, manual=True))
    assert result["status"] == "compacted"
    assert result["messages_summarized"] > 0
    assert result["tokens_after"] < result["tokens_before"]
    assert result["summary"].startswith("SUMMARY[")


def test_manual_compaction_with_too_few_messages_is_a_noop(sm):
    server = _server(sm, _FakeAgent())
    sid = sm.create_session("t").session_id
    _say(sm, sid, 1)
    result = asyncio.run(server._compact_session(sid, manual=True))
    assert result["status"] == "noop" and result["reason"] == "tooFewMessages"


def test_compact_http_route(sm):
    """POST /chat/sessions/{id}/compact is wired and returns the report."""
    server = _server(sm, _FakeAgent())
    routes = {(r.method, r.resource.canonical) for r in server._app.router.routes()}
    assert ("POST", "/chat/sessions/{session_id}/compact") in routes

    sid = sm.create_session("t").session_id
    for i in range(1, 21):
        _say(sm, sid, i, size=200)
    req = SimpleNamespace(match_info={"session_id": sid})
    resp = asyncio.run(server._compact_session_route(req))
    body = json.loads(resp.body)
    assert resp.status == 200 and body["status"] == "compacted"


# --------------------------------------------------------------------------- #
# Agent — the summarizer prompt
# --------------------------------------------------------------------------- #

def test_summarize_session_prompt_keeps_mj_verbatim_and_previous(sm):
    from bot.agent import Agent
    from bot.config import BotConfig

    captured: dict = {}

    class _Completions:
        async def create(self, **kwargs):
            captured.update(kwargs)
            msg = SimpleNamespace(content="RESUME OK")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    agent = Agent(BotConfig(db_path=None, proxy_api_key="test-key"))
    agent._aclient = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    long_mj = "Est-ce que les Confluents ont du bronze ? " * 100  # > 2000 chars
    out = asyncio.run(agent.summarize_session(
        "ANCIEN RESUME",
        [{"role": "user", "content": long_mj}, {"role": "assistant", "content": "Non."}],
    ))
    prompt = json.dumps(captured["messages"], ensure_ascii=False)
    assert out == "RESUME OK"
    assert captured["model"] == agent.config.compaction_model
    assert "ANCIEN RESUME" in prompt
    assert long_mj.strip() in json.loads(prompt)[1]["content"]  # MJ never truncated
    assert "MESSAGES DU MJ" in prompt


def test_summarize_session_returns_none_on_failure(sm):
    from bot.agent import Agent
    from bot.config import BotConfig

    class _Completions:
        async def create(self, **kwargs):
            raise RuntimeError("proxy down")

    agent = Agent(BotConfig(db_path=None, proxy_api_key="test-key"))
    agent._aclient = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    assert asyncio.run(agent.summarize_session(None, [{"role": "user", "content": "x"}])) is None
