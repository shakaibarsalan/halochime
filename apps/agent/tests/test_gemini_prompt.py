"""Gemini's OpenAI endpoint keeps only the last system message, so it must get exactly one."""

from __future__ import annotations

import pytest
from livekit.agents import llm
from livekit.plugins import openai

from talkfront_agent import agent as agent_mod


def _ctx(*messages: tuple[str, str]) -> llm.ChatContext:
    ctx = llm.ChatContext.empty()
    for role, text in messages:
        ctx.add_message(role=role, content=text)  # type: ignore[arg-type]
    return ctx


def _pairs(ctx: llm.ChatContext) -> list[tuple[str, str]]:
    return [(i.role, i.text_content or "") for i in ctx.items if isinstance(i, llm.ChatMessage)]


def test_gemini_gets_the_rules_and_the_knowledge_in_one_message(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[llm.ChatContext] = []
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(openai.LLM, "chat", lambda self, *, chat_ctx, **kwargs: sent.append(chat_ctx))
    ctx = _ctx(("system", "Never quote a price."), ("assistant", "Hello"), ("system", "Knowledge: open 2 to 8."), ("user", "When?"))

    agent_mod._llm_for("gemini", "gemini-3.5-flash-lite", 0.4).chat(chat_ctx=ctx)

    assert _pairs(sent[0]) == [
        ("system", "Never quote a price.\n\nKnowledge: open 2 to 8."),
        ("assistant", "Hello"),
        ("user", "When?"),
    ]
    # The conversation itself keeps its messages: the next model in the chain gets them as they were.
    assert [role for role, _ in _pairs(ctx)] == ["system", "assistant", "system", "user"]


def test_one_system_message_leaves_a_single_one_alone() -> None:
    ctx = _ctx(("system", "Rules"), ("user", "Hi"))
    assert agent_mod.one_system_message(ctx) is ctx
