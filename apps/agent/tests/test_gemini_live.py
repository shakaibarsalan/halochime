import numpy as np
import pytest
from livekit import rtc

from talkfront_agent import agent as agent_mod
from talkfront_agent import gemini_live, greeting_cache
from talkfront_agent.api import parse_runtime_config

from .test_metadata import runtime_payload

REALTIME = {"engine": "realtime", "realtimeModel": "gpt-realtime-2.1-mini", "realtimeVoice": "marin"}


def _runtime(mode="voice", voice=REALTIME, live=None):
    data = runtime_payload()
    data["mode"] = mode
    data["agent"]["voice"] = voice
    if live is not None:
        data["agent"]["live"] = live
    return parse_runtime_config(data)


def _health(monkeypatch, *, gemini: bool, openai: bool) -> None:
    monkeypatch.delenv("REALTIME_ENGINES", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setitem(gemini_live._health, "model", "gemini-3.8-live" if gemini else None)
    monkeypatch.setitem(agent_mod._openai_health, "ok", openai)
    for health in (gemini_live._health, agent_mod._openai_health):
        monkeypatch.setitem(health, "checked_at", 1e18)  # fresh: no check over the network


@pytest.mark.parametrize(
    ("gemini", "openai", "engine"),
    [(True, True, "gemini"), (True, False, "gemini"), (False, True, "openai"), (False, False, None)],
)
def test_the_first_healthy_realtime_voice_takes_the_call(monkeypatch, gemini, openai, engine):
    _health(monkeypatch, gemini=gemini, openai=openai)
    assert agent_mod.realtime_engine(_runtime()) == engine


def test_order_can_be_changed_and_text_or_classic_voices_never_use_it(monkeypatch):
    _health(monkeypatch, gemini=True, openai=True)
    monkeypatch.setenv("REALTIME_ENGINES", "openai,gemini")
    assert agent_mod.realtime_engine(_runtime()) == "openai"
    assert agent_mod.realtime_engine(_runtime(mode="text")) is None
    assert agent_mod.realtime_engine(_runtime(voice={**REALTIME, "engine": "classic"})) is None


def test_only_chosen_workspaces_use_gemini_when_it_is_limited(monkeypatch):
    _health(monkeypatch, gemini=True, openai=False)
    monkeypatch.setenv("GEMINI_LIVE_WORKSPACES", "org_demo, org_two")
    assert agent_mod.realtime_engine(_runtime(), "org_demo") == "gemini"
    assert agent_mod.realtime_engine(_runtime(), "org_other") is None


def test_a_failed_call_sends_the_next_ones_elsewhere(monkeypatch):
    _health(monkeypatch, gemini=True, openai=True)
    monkeypatch.setattr(gemini_live, "_probe", lambda model: False)
    gemini_live.mark_failed()
    assert agent_mod.realtime_engine(_runtime()) == "openai"


def test_a_stale_check_is_redone_first(monkeypatch):
    _health(monkeypatch, gemini=True, openai=False)
    monkeypatch.setitem(gemini_live._health, "checked_at", -1e9)
    monkeypatch.setattr(gemini_live, "_probe", lambda model: False)
    assert agent_mod.realtime_engine(_runtime()) is None


def test_the_next_model_takes_over_when_the_first_is_out_of_quota(monkeypatch):
    _health(monkeypatch, gemini=False, openai=False)
    monkeypatch.setitem(gemini_live._health, "checked_at", -1e9)
    monkeypatch.setattr(gemini_live, "_probe", lambda model: model == "gemini-4-live")
    assert agent_mod.realtime_engine(_runtime()) == "gemini"
    assert gemini_live._health["model"] == "gemini-4-live"


def test_live_prompt_is_read_and_optional():
    assert _runtime().agent.live is None
    assert _runtime(live={"prompt": "  "}).agent.live is None
    live = _runtime(live={"prompt": "Talk like a person.", "knowledgeComplete": True}).agent.live
    assert live.prompt == "Talk like a person." and live.knowledge_complete is True
    assert _runtime(live={"prompt": "x"}).agent.live.knowledge_complete is False


def test_every_dashboard_voice_has_a_gemini_voice_and_unknown_ones_a_default():
    assert {gemini_live.voice_for(v) for v in ("marin", "coral", "sage", "cedar", "ash", "verse")} == set(gemini_live.VOICES.values())
    assert gemini_live.voice_for("something-new") == gemini_live.DEFAULT_VOICE


def test_gemini_greeting_is_asked_for_without_reading_the_style_out(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    url, headers, body = greeting_cache._request("gemini:Sulafat", "Hi there!")
    assert "generativelanguage" in url and headers == {"x-goog-api-key": "test"}
    assert body["contents"][0]["parts"][0]["text"] == f"{greeting_cache.GEMINI_STYLE} Hi there!"
    # In square brackets: the speech model reads anything else out loud.
    assert greeting_cache.GEMINI_STYLE.startswith("[") and greeting_cache.GEMINI_STYLE.endswith("]")
    assert greeting_cache._key("gemini:Sulafat", "Hi") != greeting_cache._key("marin", "Hi")


def _frame(level: float) -> rtc.AudioFrame:
    pcm = (np.sin(np.arange(480) * 0.2) * level).astype(np.int16)
    return rtc.AudioFrame(pcm.tobytes(), 24000, 1, 480)


def test_speech_meter_hears_a_voice_but_not_a_click_or_the_room():
    meter = gemini_live.SpeechMeter()
    assert not any(meter.hear(_frame(60)) for _ in range(100))  # a quiet room
    assert not any(meter.hear(_frame(9000)) for _ in range(4))  # a click: 80 ms
    assert not any(meter.hear(_frame(60)) for _ in range(20))
    assert any(meter.hear(_frame(4000)) for _ in range(25))  # half a second of voice


def test_worker_load_counts_calls(monkeypatch):
    class Worker:
        active_jobs = [1, 2, 3]

    monkeypatch.delenv("MAX_CONVERSATIONS", raising=False)
    assert agent_mod._load(Worker()) == 3 / agent_mod.MAX_CONVERSATIONS_DEFAULT
    monkeypatch.setenv("MAX_CONVERSATIONS", "6")
    assert agent_mod._load(Worker()) == 0.5


RATE = 16000


def _voice(level: float, seconds: float) -> list[np.ndarray]:
    n = RATE // 100
    return [(np.sin(np.arange(n) * 0.3) * level * 1.414 * 32768).astype(np.int16) for _ in range(int(seconds * 100))]


def _run(gate, frames, start):
    out, now = [], start
    for f in frames:
        out.append(gate.process(f, RATE, now))
        now += 0.01
    return out, now


def _heard(out) -> float:
    """Seconds of sound that got through."""
    return sum(len(p) for frames in out for p in frames if np.abs(p).max() > 100) / RATE


def test_echo_gate_silences_the_agents_own_voice_and_passes_everything_else():
    gate = gemini_live.EchoGate()
    out, now = _run(gate, _voice(0.05, 1), 0.0)  # the agent is quiet: the visitor is heard as is
    assert _heard(out) == pytest.approx(1.0)
    gate.set_speaking(True, now)
    out, now = _run(gate, _voice(0.015, 5), now)  # its echo, for as long as it talks
    assert _heard(out) == 0
    gate.set_speaking(False, now)
    out, now = _run(gate, _voice(0.015, 0.6), now)  # and the end of it, still arriving
    assert _heard(out) == 0
    out, now = _run(gate, _voice(0.005, 1.5), now + 0.3)
    assert _heard(out) == pytest.approx(1.5)


def test_echo_gate_lets_the_visitor_talk_over_the_agent_from_their_first_word():
    gate = gemini_live.EchoGate()
    gate.set_speaking(True, 0.0)
    out, now = _run(gate, _voice(0.015, 3), 0.0)
    assert _heard(out) == 0
    out, now = _run(gate, _voice(0.1, 1), now)
    assert gate.open and _heard(out) >= 1.0  # all of it, the part before it was recognised included
    # A quiet voice on headphones, where there is no echo to tell it from.
    headphones = gemini_live.EchoGate()
    headphones.set_speaking(True, 0.0)
    _, now = _run(headphones, _voice(0.0005, 2), 0.0)
    out, _ = _run(headphones, _voice(0.045, 1), now)
    assert _heard(out) >= 1.0


def test_echo_gate_ignores_a_click():
    gate = gemini_live.EchoGate()
    gate.set_speaking(True, 0.0)
    _, now = _run(gate, _voice(0.002, 2), 0.0)
    out, _ = _run(gate, _voice(0.3, 0.05) + _voice(0.002, 1), now)
    assert _heard(out) == 0


def test_echo_gate_opens_for_a_normal_voice_once_the_echo_is_cancelled():
    gate = gemini_live.EchoGate()
    gate.set_speaking(True, 0.0)
    _, now = _run(gate, _voice(0.025, 4), 0.0)
    out, now = _run(gate, _voice(0.06, 1), now)
    assert _heard(out) == 0  # too close to the echo to tell them apart
    gate.echo_removed()
    out, now = _run(gate, _voice(0.0005, 1), now)
    out, now = _run(gate, _voice(0.06, 1), now)
    assert _heard(out) >= 1.0


def test_words_begun_while_the_agent_finishes_are_kept():
    gate = gemini_live.EchoGate()
    gate.set_speaking(True, 0.0)
    _, now = _run(gate, _voice(0.0005, 2), 0.0)
    gate.set_speaking(False, now)
    _, now = _run(gate, _voice(0.0005, 0.65), now)
    out, _ = _run(gate, _voice(0.1, 0.5), now)  # begins 0.15 s before the guard ends
    assert _heard(out) == pytest.approx(0.5, abs=0.06)


def test_a_phone_number_that_was_cut_is_asked_for_again_once():
    import asyncio

    import httpx

    from talkfront_agent.api import ApiSettings, TalkfrontApi
    from talkfront_agent.lifecycle import HandoffDraft, TurnCounter
    from talkfront_agent.tools import build_tools

    api = TalkfrontApi(
        ApiSettings(base_url="http://web.test", secret="test-secret-not-real"),
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})),
    )
    turns = TurnCounter()
    draft = HandoffDraft(turns)
    tool = next(t for t in build_tools(api, _runtime(), turns, draft, live=True) if t.info.name == "request_human")
    ask = lambda phone: asyncio.run(tool(message="Wants a demo.", phone=phone))  # noqa: E731
    assert "only 7 digits" in ask("0300123") and not draft.pending
    assert "Prepared, not sent yet" in ask("03001234567") and draft.pending
    assert "only 6 digits" in ask("123456")
    assert "Prepared" in ask("123456")  # they said that is all of it


def test_what_the_agent_is_asked_to_say_is_never_sent_as_its_own_words():
    """23 Dec: sent as the model's own words, Gemini read the note for a quiet visitor out loud."""
    from types import SimpleNamespace as N

    sent = []

    class Session:
        def _send_client_event(self, event):
            sent.append(event)

        def generate_reply(self, *, instructions=None):
            turns = [N(role="model", parts=[N(text=instructions)])] if instructions else []
            self._send_client_event(N(turns=turns, turn_complete=True))
            return "reply"

    session = Session()
    gemini_live.send_notes_as_system(session)

    assert session.generate_reply(instructions="Check in casually.") == "reply"
    turn = sent[0].turns[0]
    assert (turn.role, turn.parts[0].text) == ("user", gemini_live.note("Check in casually."))

    session.generate_reply()
    assert sent[1].turns == []

    # The agent's real words in the history stay its own.
    session._send_client_event(N(turns=[N(role="model", parts=[N(text="Hi, I'm Tara.")])]))
    assert (sent[2].turns[0].role, sent[2].turns[0].parts[0].text) == ("model", "Hi, I'm Tara.")
