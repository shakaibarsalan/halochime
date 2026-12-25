"""The LiveKit worker: one job per conversation room (``tf-<conversationId>``)."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import logging
import os
import re
import time
import warnings
from collections.abc import Awaitable, Callable

import numpy as np

from livekit import rtc
from livekit.agents import (
    NOT_GIVEN,
    Agent,
    AgentServer,
    AgentSession,
    CloseEvent,
    CloseReason,
    ConversationItemAddedEvent,
    FunctionToolsExecutedEvent,
    JobContext,
    JobProcess,
    RunContext,
    UserStateChangedEvent,
    function_tool,
    llm,
    room_io,
    stt,
)
from livekit.agents import tts as tts_mod
from livekit.plugins import anthropic, cartesia, deepgram, elevenlabs, groq, openai, silero

with warnings.catch_warnings():
    # The plugin is deprecated in favour of livekit.agents.inference.TurnDetector (an audio
    # end-of-turn model that prefers LiveKit Cloud). We use the pinned text-based multilingual
    # model, which runs locally. It must be imported at module level so its model is
    # registered with the worker's inference process.
    warnings.simplefilter("ignore", DeprecationWarning)
    from livekit.plugins.turn_detector.multilingual import MultilingualModel

from .api import (
    AGENT_NAME,
    ApiSettings,
    ProviderVoice,
    ContractError,
    DispatchMetadata,
    EndedReason,
    InternalApiError,
    RuntimeConfig,
    TalkfrontApi,
    build_end_request,
    parse_dispatch_metadata,
)
from .dashes import clean_dash_stream, clean_dashes
from . import gemini_live, greeting_cache
from . import aec
from .echo import EchoGuard, began_at, script_of, spoken_duration
from .lifecycle import EndReason, HandoffDraft, OnceGuard, TurnCounter
from . import phone
from .live_captions import TOPIC_REPLY_CUT, LiveCaptions, send_json
from .takeover import (
    TOPIC_NOTICE,
    TOPIC_STAFF,
    TOPIC_STAFF_REPLY,
    StaffDesk,
    back_text,
    joined_line_for_team,
    joined_note_for_model,
    joined_text,
    keep_ai_silent,
    parse_staff_command,
    released_note_for_model,
)
from .roman import romanize, romanize_stream
from .page_guide import TOPIC_PAGE, TOPIC_POINT, PageContext, instructions_with_page, page_section, read_capped
from .tools import build_tools, search_formatted
from .transcript import TranscriptBuffer, describe_tool_call

logger = logging.getLogger("talkfront.agent")

DEFAULT_LLM_MODELS = {"anthropic": "claude-haiku-5-5", "groq": "openai/gpt-oss-20b", "openai": "gpt-4o-mini"}
# Backups after the agent's own model. A model is used only if its key is set. Gemini flash-lite
# comes first (about 1 s to the first words): Groq's free tier allows 8k tokens a minute per model
# and one voice turn asks for 3-4k, so in a call all Groq models hit the limit within a few turns,
# and every model tried before a working one adds to the visitor's wait (15 Dec: replies came late
# or not at all while OpenAI had no credit). The other Groq models and GPT-4o mini follow.
FALLBACK_MODELS: list[tuple[str, str]] = [
    ("gemini", "gemini-3.5-flash-lite"),
    ("groq", "openai/gpt-oss-20b"),
    ("groq", "qwen/qwen3.8-27b"),
    ("groq", "openai/gpt-oss-120b"),
    ("openai", "gpt-4o-mini"),
]
_PROVIDER_KEYS = {"groq": "GROQ_API_KEY", "openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
# Realtime voice: who decides the visitor has finished. REALTIME_TURN env:
#   "livekit" (default)  our own voice detection + Deepgram words + turn detector. A turn needs real
#                        words, so noise, typing or the agent's own voice leaking back never become a
#                        "visitor message" (OpenAI's detector did that in real calls: "Altyazı", "好").
#   "silence:<ms>"       OpenAI answers after that much silence (faster, but reacts to noise);
#   "semantic:<low|medium|high|auto>"  OpenAI judges by meaning (fewer cut-offs, ~2 s slower in tests).
REALTIME_TURN_DEFAULT = "livekit"
# Speech probability needed to count as the visitor talking (OpenAI default 0.5). Higher ignores
# background noise and the agent's own voice leaking back, which cut replies short in real calls.
REALTIME_VAD_THRESHOLD = 0.6
# The full model (not mini): in a 4 Nov test, mini wrote spoken Urdu down as Bengali and Korean.
REALTIME_TRANSCRIBE_MODEL = "gpt-4o-transcribe"
# Instructions plus the recent part of the call: keeps each turn small and fast.
MAX_CONTEXT_ITEMS = 24
GOODBYE_TEXT = (
    "We've reached the time limit for this conversation. Thanks for chatting with us, goodbye!"
)
GOODBYE_PLAYOUT_TIMEOUT_S = 20.0
# How long the goodbye may take to start after end_call.
GOODBYE_START_TIMEOUT_S = 5.0
# After the agent's goodbye has played, wait this long before closing so the last word isn't cut.
GOODBYE_GRACE_S = 0.6
# end_call waits at most this long for the visitor's latest words to be transcribed (realtime).
END_CALL_TRANSCRIPT_WAIT_S = 2.5
VISITOR_LINK_TIMEOUT_S = 30
# Idle handling: (seconds of quiet before "are you still there?", then seconds before ending).
# An open but idle call would otherwise run to the max duration and use the business's minutes.
IDLE_LIMITS_S = {"voice": (30.0, 20.0), "text": (240.0, 60.0)}
STILL_THERE_TEXT = "Are you still there?"
IDLE_GOODBYE_TEXT = (
    "It seems you've stepped away, so I'll end our conversation now. "
    "You're welcome to reach out again anytime. Goodbye!"
)
# Words speech to text should expect when visitors spell out contact details (nova-3 keyterms).
CONTACT_KEYTERMS = ["gmail", "hotmail", "outlook", "yahoo", "icloud", "at the rate", "dot com"]
SESSION_CLOSE_WAIT_S = 3.0

# Models that still accept a non-default `temperature`. Claude 4.7+ and the 5.x family
# (including the default claude-haiku-5-5) reject anything but the default, so for those we
# leave temperature unset and let the system prompt steer the style.
_TEMPERATURE_MODELS = re.compile(r"^claude-(3[-.]|(opus|sonnet|haiku)-4(-[0-6])?(-\d{8})?$)")


def accepts_temperature(model: str) -> bool:
    return bool(_TEMPERATURE_MODELS.match(model))


def _groq_llm(model: str, temperature: float) -> groq.LLM:
    # Reads GROQ_API_KEY. gpt-oss reasons before answering ("low" keeps voice replies quick);
    # Qwen 3 must not think out loud, or the voice would read the thinking.
    effort = "low" if model.startswith("openai/gpt-oss") else "none" if model.startswith("qwen/") else NOT_GIVEN
    # No retries per model: on a rate limit the fallback moves to the next model right away.
    return groq.LLM(model=model, temperature=temperature, reasoning_effort=effort, max_retries=0)  # type: ignore[arg-type]


def one_system_message(chat_ctx: llm.ChatContext) -> llm.ChatContext:
    """The same conversation with every system message joined into the first, in order."""
    system = [i for i in chat_ctx.items if isinstance(i, llm.ChatMessage) and i.role in ("system", "developer")]
    if len(system) < 2:
        return chat_ctx
    first = llm.ChatMessage(role="system", content=["\n\n".join(i.text_content or "" for i in system)])
    rest = {id(i) for i in system[1:]}
    return llm.ChatContext(items=[first if i is system[0] else i for i in chat_ctx.items if id(i) not in rest])


class GeminiLLM(openai.LLM):
    """Gemini's OpenAI endpoint keeps only the last system message. The knowledge note of a turn then replaced
    the whole prompt: no business rules, no persona, no way to take a message (seen 23 Dec)."""

    def chat(self, *, chat_ctx: llm.ChatContext, **kwargs):  # type: ignore[no-untyped-def, override]
        return super().chat(chat_ctx=one_system_message(chat_ctx), **kwargs)


def _llm_for(provider: str, model: str, temperature: float) -> llm.LLM:
    if provider == "groq":
        return _groq_llm(model, temperature)
    if provider == "openai":
        # Reads OPENAI_API_KEY. No retries: on an error the fallback moves to the next model at once.
        return openai.LLM(model=model, temperature=temperature, max_retries=0)  # type: ignore[call-arg]
    if provider == "gemini":
        return GeminiLLM(
            model=model,
            api_key=os.environ["GEMINI_API_KEY"],
            base_url=GEMINI_OPENAI_BASE_URL,
            temperature=temperature,
            max_retries=0,  # type: ignore[call-arg]
        )
    temp = temperature if accepts_temperature(model) else NOT_GIVEN
    if temp is NOT_GIVEN:
        logger.debug("model %s takes no temperature; ignoring configured %.2f", model, temperature)
    return anthropic.LLM(model=model, temperature=temp)


def build_llm(runtime: RuntimeConfig) -> llm.LLM:
    """The agent's model first, then every backup whose key is set, so a rate limit or an outage
    on one provider moves the reply to the next instead of leaving the visitor in silence."""
    cfg = runtime.agent.llm
    model = cfg.model or DEFAULT_LLM_MODELS[cfg.provider]
    chain = [(cfg.provider, model)] + [
        (p, m) for p, m in FALLBACK_MODELS if m != model and os.environ.get(_PROVIDER_KEYS[p])
    ]
    llms = [_llm_for(p, m, cfg.temperature) for p, m in chain]
    if len(llms) == 1:
        return llms[0]
    return llm.FallbackAdapter(llms, attempt_timeout=10.0, max_retry_per_llm=0, retry_interval=0.3)


# Realtime connects even when the OpenAI account can't serve (no credit, bad key, outage) and then
# stays silent. So each worker process checks OpenAI with a tiny request at start and every few
# minutes, and voice calls use the classic engine while it fails.
REALTIME_PROBE_EVERY_S = 300.0
_openai_health = {"ok": True, "checked_at": 0.0, "running": False}


def _probe_openai() -> bool:
    import json
    import urllib.error
    import urllib.request

    body = json.dumps(
        {"model": "gpt-4o-mini", "max_completion_tokens": 1, "messages": [{"role": "user", "content": "ok"}]}
    ).encode()
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {os.environ.get('OPENAI_API_KEY', '')}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        logger.warning("OpenAI check failed with HTTP %s; voice uses the classic engine", e.code)
        return False
    except Exception as e:  # network trouble: try again next time
        logger.warning("OpenAI check failed (%s); voice uses the classic engine", type(e).__name__)
        return False


def refresh_openai_health(block: bool = False) -> None:
    if not os.environ.get("OPENAI_API_KEY") or _openai_health["running"]:
        return

    def run() -> None:
        _openai_health["running"] = True
        try:
            _openai_health["ok"] = _probe_openai()
            _openai_health["checked_at"] = time.monotonic()
        finally:
            _openai_health["running"] = False

    if block:
        run()
    else:
        import threading

        threading.Thread(target=run, name="talkfront-openai-check", daemon=True).start()


# ElevenLabs and Cartesia voices (curated, or a business's cloned voice). Platform keys on this server;
# without the key, or for a provider or voice id we don't know, the agent speaks with its default voice.
PROVIDER_VOICE_KEYS = {"elevenlabs": "ELEVENLABS_API_KEY", "cartesia": "CARTESIA_API_KEY"}
DEFAULT_PROVIDER_MODELS = {"elevenlabs": "eleven_flash_v2_5", "cartesia": "sonic-3.6"}
# ElevenLabs ids are 20 letters and digits, Cartesia ids are UUIDs.
_PROVIDER_VOICE_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
CARTESIA_WORD_TIMING_LANGUAGES = ("en", "de", "es", "fr")
_PROVIDER_MODEL = re.compile(r"^[a-z0-9._-]{1,64}$")


def provider_voice_for(runtime: RuntimeConfig, *, quiet: bool = False) -> ProviderVoice | None:
    """The ElevenLabs or Cartesia voice this voice call should use, or None for the default voice
    (`quiet`: don't log why again)."""
    warn = logger.debug if quiet else logger.warning
    chosen = runtime.agent.voice.provider_voice
    if runtime.mode != "voice" or chosen is None:
        return None
    key = PROVIDER_VOICE_KEYS.get(chosen.provider)
    if key is None:
        warn("unknown voice provider %r; using the default voice", chosen.provider[:40])
        return None
    if not _PROVIDER_VOICE_ID.match(chosen.voice_id):
        warn("%s voice id is not valid; using the default voice", chosen.provider)
        return None
    if not os.environ.get(key):
        warn("%s is not set; using the default voice instead of the %s voice", key, chosen.provider)
        return None
    if not _PROVIDER_MODEL.match(chosen.model):
        chosen = dataclasses.replace(chosen, model=DEFAULT_PROVIDER_MODELS[chosen.provider])
    return chosen


def build_tts(runtime: RuntimeConfig):  # type: ignore[no-untyped-def]
    """The classic pipeline's voice: the agent's ElevenLabs or Cartesia voice when it can be used (with
    the Deepgram voice behind it if that provider fails during the call), else the Deepgram voice."""
    fallback = deepgram.TTS(model=runtime.agent.tts.voice)
    chosen = provider_voice_for(runtime, quiet=True)
    if chosen is None:
        return fallback
    api_key = os.environ[PROVIDER_VOICE_KEYS[chosen.provider]]
    if chosen.provider == "elevenlabs":
        primary = elevenlabs.TTS(
            voice_id=chosen.voice_id,
            model=chosen.model,
            api_key=api_key,
            **({"language": chosen.language} if chosen.language else {}),
        )
    else:
        primary = cartesia.TTS(
            api_key=api_key,
            model=chosen.model,
            voice=chosen.voice_id,
            language=chosen.language,
            # Cartesia times each word only in these languages (others would log a warning per call).
            word_timestamps=chosen.language in (None, *CARTESIA_WORD_TIMING_LANGUAGES),
        )
    if not os.environ.get("DEEPGRAM_API_KEY"):
        return primary
    return tts_mod.FallbackAdapter([primary, fallback], max_retry_per_tts=1)


# Which realtime model takes a call, best first (REALTIME_ENGINES env). The first healthy one is used;
# with none, the call uses the classic pipeline (English voice only).
REALTIME_ENGINES_DEFAULT = "gemini,openai"


def realtime_engine(runtime: RuntimeConfig, organization_id: str = "") -> str | None:
    """"gemini", "openai", or None for the classic pipeline."""
    if provider_voice_for(runtime) is not None:
        return None  # an ElevenLabs or Cartesia voice speaks through the classic pipeline
    if runtime.mode != "voice" or runtime.agent.voice.engine != "realtime":
        return None
    for name in (os.environ.get("REALTIME_ENGINES") or REALTIME_ENGINES_DEFAULT).split(","):
        if name.strip() == "gemini" and gemini_live.allowed_for(organization_id) and gemini_live.healthy():
            return "gemini"
        if name.strip() == "openai" and use_realtime(runtime):
            return "openai"
    return None


def use_realtime(runtime: RuntimeConfig) -> bool:
    """Whether OpenAI's realtime model can take this call."""
    if provider_voice_for(runtime) is not None:
        return False  # an ElevenLabs or Cartesia voice speaks through the classic pipeline
    if runtime.mode != "voice" or runtime.agent.voice.engine != "realtime" or not os.environ.get("OPENAI_API_KEY"):
        return False
    if time.monotonic() - float(_openai_health["checked_at"]) > REALTIME_PROBE_EVERY_S:
        # A stale "ok" is not good enough (2 Dec: an idle process checked OpenAI hours before the call,
        # the credit ran out meanwhile, and the call went silent). Check now, before choosing the engine:
        # one tiny request, about 0.3 s. The idle watch below keeps this rare.
        refresh_openai_health(block=True)
    return bool(_openai_health["ok"])


def build_realtime_model(runtime: RuntimeConfig) -> llm.RealtimeModel:
    """One OpenAI model listens, thinks and speaks: no separate speech to text or voice, and it speaks
    the visitor's language. Captions come from its own transcription of the visitor."""
    from openai.types import realtime as rt  # the OpenAI SDK ships with the plugin

    voice = runtime.agent.voice
    return openai.realtime.RealtimeModel(
        model=voice.realtime_model,
        voice=voice.realtime_voice,
        # No transcription prompt: on silence the transcriber returned the prompt itself as the
        # visitor's words ("BudsBridge, Support agent"). Live captions get the names instead.
        input_audio_transcription=rt.AudioTranscription(model=REALTIME_TRANSCRIBE_MODEL),
        input_audio_noise_reduction="near_field",
        turn_detection=realtime_turn_detection(realtime_turn_spec()),
    )


def realtime_turn_spec() -> str:
    return os.environ.get("REALTIME_TURN") or REALTIME_TURN_DEFAULT


def realtime_turn_detection(spec: str):  # type: ignore[no-untyped-def]
    from openai.types import realtime as rt

    kind, _, value = spec.partition(":")
    if kind == "livekit":
        return None  # OpenAI's detector off: the session's own turn detection commits the audio
    if kind == "semantic":
        eagerness = value if value in ("low", "medium", "high", "auto") else "auto"
        return rt.realtime_audio_input_turn_detection.SemanticVad(
            type="semantic_vad", create_response=True, eagerness=eagerness, interrupt_response=True  # type: ignore[arg-type]
        )
    silence_ms = int(value) if value.isdigit() and 200 <= int(value) <= 2000 else 600
    return rt.realtime_audio_input_turn_detection.ServerVad(
        type="server_vad", create_response=True, interrupt_response=True,
        threshold=REALTIME_VAD_THRESHOLD, prefix_padding_ms=300, silence_duration_ms=silence_ms,
    )


# Knowledge is looked up for every visitor message before the model answers, so a factual answer
# takes one model call instead of two (search tool call, then the answer). It runs inside llm_node
# so preemptive generation still works: changing the chat context earlier would cancel it.
AUTO_SEARCH_TIMEOUT_S = 1.5
AUTO_SEARCH_MIN_CHARS = 6
AUTO_SEARCH_CACHE = 16
AUTO_KNOWLEDGE_NOTE = (
    "Knowledge base results for the visitor's next message. The search is already done: answer from "
    "these. Call search_knowledge only if they clearly don't cover the question, and then with "
    "different, more specific words. Never guess.\n\n"
)


# end_call: the visitor's words from the second speech to text (Deepgram) this recent count too.
HEARD_FOR_GOODBYE_S = 8.0
# Realtime: a sentence of the agent's own echo with no visitor words for this long means the
# microphone audio held for the model is only echo, and is dropped.
ECHO_CLEAR_AFTER_S = 2.0
# Searched once at the start of a call to warm up the knowledge search (its results are not used).
WARMUP_QUERY = "What can you help me with?"
# Long enough for the note's events to be queued on the connection, far shorter than OpenAI's reply.
NOTE_SEND_WAIT_S = 0.03


def _log_note_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("could not add the knowledge note: %s", type(task.exception()).__name__)


_TRANSCRIPT_EVENTS = (
    stt.SpeechEventType.INTERIM_TRANSCRIPT,
    stt.SpeechEventType.PREFLIGHT_TRANSCRIPT,
    stt.SpeechEventType.FINAL_TRANSCRIPT,
)


class TalkfrontAgent(Agent):
    def __init__(  # type: ignore[no-untyped-def]
        self,
        *,
        api: TalkfrontApi | None = None,
        conversation_id: str = "",
        realtime: bool = False,
        echo: EchoGuard | None = None,
        no_dashes: bool = False,
        no_hindi_script: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        # Captions never in Hindi script, which Urdu speakers can't read (roman.py).
        self._no_hindi_script = no_hindi_script
        # "No dashes in replies": the text the visitor sees (and the saved transcript) has none.
        self._no_dashes = no_dashes
        self._api = api
        self._conversation_id = conversation_id
        self._realtime = realtime
        self._echo = echo
        # Called when a whole sentence of the agent's own voice came back from the visitor's speakers.
        self.on_echo: Callable[[], None] | None = None
        # Visitor message -> results. Preemptive attempts and tool steps of one turn reuse the search.
        self._knowledge: dict[str, asyncio.Task[str | None]] = {}
        # The visitor's final words from speech to text (not echo), with when they came: (time, text).
        self._heard: collections.deque[tuple[float, str]] = collections.deque(maxlen=20)
        # Live inbox: True while a person from the team has the conversation (the AI then doesn't answer).
        self.taken_over: Callable[[], bool] | None = None
        # Classic voice: keeps a visitor turn the AI doesn't answer (LiveKit drops it on StopResponse).
        self.on_held_turn: Callable[[str], Awaitable[None]] | None = None

    def heard_recently(self, seconds: float) -> str:
        """The visitor's words from speech to text over the last `seconds` (a second opinion on the
        realtime model's transcript: 5 Nov, "bye" was transcribed "But" and the goodbye was refused)."""
        cutoff = time.time() - seconds
        return " ".join(text for at, text in self._heard if at >= cutoff)

    def _knowledge_for(self, text: str) -> asyncio.Task[str | None]:
        key = " ".join(text.lower().split())
        task = self._knowledge.get(key)
        if task is None:
            task = asyncio.ensure_future(self._search(text))
            self._knowledge[key] = task
            while len(self._knowledge) > AUTO_SEARCH_CACHE:
                self._knowledge.pop(next(iter(self._knowledge)))
        return task

    async def _search(self, text: str) -> str | None:
        assert self._api is not None
        started = time.perf_counter()
        try:
            found = await asyncio.wait_for(
                search_formatted(self._api, self._conversation_id, text), AUTO_SEARCH_TIMEOUT_S
            )
        except (ContractError, InternalApiError, asyncio.TimeoutError) as e:
            logger.warning("automatic knowledge search skipped: %s", type(e).__name__)
            return None
        logger.info("automatic knowledge search took %.0f ms", (time.perf_counter() - started) * 1000)
        return found

    async def on_user_turn_completed(self, turn_ctx, new_message) -> None:  # type: ignore[no-untyped-def]
        """Realtime voices have no llm_node: put the knowledge for this turn into the model's context
        before it answers, so a factual answer needs no search tool round trip (about 2 s).
        While a person from the team has the conversation, the AI does not answer at all."""
        if self.taken_over is not None and self.taken_over():
            with contextlib.suppress(Exception):
                self._get_activity_or_raise()._cancel_preemptive_generation()
            if not self._realtime and self.on_held_turn is not None:
                # Realtime: the model's own transcript of these words is saved as usual (it has the audio).
                await self.on_held_turn(new_message.text_content or "")
            raise llm.StopResponse()
        if not self._realtime or self._api is None:
            return
        metrics = new_message.metrics or {}
        self.turn_done_at = time.monotonic()
        logger.info(
            "realtime turn ended: end_of_turn_delay=%s transcription_delay=%s",
            round(metrics.get("end_of_turn_delay") or -1, 3),
            round(metrics.get("transcription_delay") or -1, 3),
        )
        text = (new_message.text_content or "").strip()
        if len(text) < AUTO_SEARCH_MIN_CHARS:
            return
        found = await asyncio.shield(self._knowledge_for(text))
        ctx = self.chat_ctx.copy()
        # Only the latest note stays: older ones answered older questions and only cost tokens.
        ctx.items[:] = [
            i for i in ctx.items
            if not (isinstance(i, llm.ChatMessage) and i.role == "system" and (i.text_content or "").startswith(AUTO_KNOWLEDGE_NOTE[:40]))
        ]
        if found:
            ctx.add_message(role="system", content=AUTO_KNOWLEDGE_NOTE + found)
        # Don't wait for OpenAI to confirm the note (~270 ms): the note's events go out on the same
        # connection before the reply request, so the model has it when it starts answering.
        task = asyncio.ensure_future(self.update_chat_ctx(ctx))
        task.add_done_callback(_log_note_failure)
        await asyncio.wait({task}, timeout=NOTE_SEND_WAIT_S)

    def prefetch_knowledge(self, text: str) -> None:
        """Start the search as soon as the visitor's words are final, before the turn is decided."""
        if self._realtime and self._api is not None and len(text.strip()) >= AUTO_SEARCH_MIN_CHARS:
            self._knowledge_for(text)

    async def stt_node(self, audio, model_settings):  # type: ignore[no-untyped-def]
        """Speech to text without the agent's own voice. Echo words would cut the agent off and become
        visitor turns it answers; without words LiveKit neither interrupts nor ends a turn."""
        interim_passed = False
        audio_started_at = self._audio_started_at()
        async for ev in Agent.default.stt_node(self, self._hear_levels(audio), model_settings):
            if (
                self._echo is not None
                and isinstance(ev, stt.SpeechEvent)
                and ev.type in _TRANSCRIPT_EVENTS
                and ev.alternatives
            ):
                alt = ev.alternatives[0]
                timing = {"started_at": began_at(alt, audio_started_at), "duration": spoken_duration(alt)}
                final = ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT
                if not self._echo.heard(alt.text, final=final, **timing):
                    if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                        logger.info("ignored the agent's own voice from the visitor's microphone")
                        if self.on_echo is not None:
                            self.on_echo()
                    if interim_passed:
                        # Take back interim words already passed on for this sentence.
                        interim_passed = False
                        yield dataclasses.replace(
                            ev,
                            type=stt.SpeechEventType.INTERIM_TRANSCRIPT,
                            alternatives=[dataclasses.replace(ev.alternatives[0], text="")],
                        )
                    continue
                interim_passed = ev.type != stt.SpeechEventType.FINAL_TRANSCRIPT
                if final and alt.text.strip():
                    self._heard.append((time.time(), alt.text.strip()))
                why = self._echo.explain(alt.text, **timing)
                if why is not None:
                    logger.info("visitor words near the agent's speech (%s): %s", ev.type.value, why)
            yield ev

    async def _hear_levels(self, audio):  # type: ignore[no-untyped-def]
        """Passes the visitor's audio on to speech to text, measuring how loud it is on the way."""
        # Speech to text timestamps count audio from when its stream opens, which is now.
        opened = time.time()
        position = 0.0
        cleared_at = 0.0
        async for frame in audio:
            position += frame.samples_per_channel / frame.sample_rate
            if self._echo is not None:
                with contextlib.suppress(Exception):
                    pcm = np.frombuffer(frame.data, dtype=np.int16)
                    if frame.num_channels > 1:
                        pcm = pcm[:: frame.num_channels]
                    self._echo.hear_audio(pcm, frame.sample_rate, opened + position)
                    if self._realtime and position - cleared_at >= 1.0 and self._echo.held_audio_is_echo():
                        cleared_at = position
                        self.realtime_llm_session.clear_audio()
            yield frame

    def _audio_started_at(self) -> float | None:
        """The time speech to text timestamps count from, worked out as LiveKit's own stt node does
        when it opens the stream."""
        try:
            activity = self._get_activity_or_raise()
            recognition = activity._audio_recognition
            if recognition is not None and recognition._input_started_at is not None:
                return float(recognition._input_started_at)
            recorder = activity.session._recorder_io
            if recorder and recorder.recording_started_at:
                return float(recorder.recording_started_at)
            return float(activity.session._started_at) if activity.session._started_at else time.time()
        except Exception:
            return None

    async def transcription_node(self, text, model_settings):  # type: ignore[no-untyped-def]
        stream = Agent.default.transcription_node(self, text, model_settings)
        if self._no_hindi_script:
            stream = romanize_stream(str(d) async for d in stream)
        if self._no_dashes:
            stream = clean_dash_stream(str(d) async for d in stream)
        async for delta in stream:
            if self._echo is not None:
                self._echo.agent_said(str(delta))
            yield delta

    async def llm_node(self, chat_ctx, tools, model_settings):  # type: ignore[no-untyped-def]
        # Send only the instructions and the recent turns; the full history stays in the session.
        trimmed = chat_ctx.copy().truncate(max_items=MAX_CONTEXT_ITEMS)
        if self._api is not None:
            last_user = next(
                (
                    i
                    for i in range(len(trimmed.items) - 1, -1, -1)
                    if isinstance(trimmed.items[i], llm.ChatMessage) and trimmed.items[i].role == "user"
                ),
                None,
            )
            if last_user is not None:
                text = (trimmed.items[last_user].text_content or "").strip()
                if len(text) >= AUTO_SEARCH_MIN_CHARS:
                    # shield: a cancelled preemptive attempt must not cancel the shared search.
                    found = await asyncio.shield(self._knowledge_for(text))
                    if found:
                        note = llm.ChatMessage(role="system", content=[AUTO_KNOWLEDGE_NOTE + found])
                        trimmed.items.insert(last_user, note)
        async for chunk in Agent.default.llm_node(self, trimmed, tools, model_settings):
            yield chunk


_LATENCY_KEYS = ("end_of_turn_delay", "llm_node_ttft", "tts_node_ttfb", "e2e_latency")
# On the visitor's message: how long after they stopped talking we decided the turn was over.
_VISITOR_TURN_KEYS = ("end_of_turn_delay", "transcription_delay", "on_user_turn_completed_delay")


def _log_turn_latency(report: llm.chat_context.MetricsReport, keys: tuple[str, ...] = _LATENCY_KEYS) -> None:
    """One line per turn: how long the visitor waited and where the time went (seconds)."""
    values = {k: round(v, 3) for k in keys if isinstance(v := report.get(k), (int, float))}
    if values:
        logger.info("%s latency %s", "turn" if keys is _LATENCY_KEYS else "visitor turn", values)


def gate_interruptions(session: AgentSession, echo: EchoGuard) -> bool:
    """LiveKit stops (pauses) the agent on voice activity; with min_words 0 it would stop for the
    agent's own echo too. Let it stop only for the visitor: words that passed the echo filter, or
    speech clearly louder than the echo. Returns False when LiveKit's internals are not as expected
    (then interruptions work as LiveKit's own, without the gate)."""
    activity = getattr(session, "_activity", None)
    original = getattr(activity, "_interrupt_by_audio_activity", None)
    if activity is None or original is None:
        return False

    last = {"reason": ""}
    stopped_for_loudness = {"at": 0.0}

    @session.on("agent_false_interruption")
    def _on_false_interruption(ev) -> None:  # type: ignore[no-untyped-def]
        # Stopped for loudness, but no words came: that loudness was not the visitor.
        if time.time() - stopped_for_loudness["at"] < 5.0:
            echo.loud_was_false()
            logger.info("agent resumed: the loud sound was not the visitor; echo bar raised")

    def gated() -> None:
        recognition = activity._audio_recognition
        has_words = bool(recognition is not None and recognition._current_transcript.strip())
        speaking = activity.current_speech is not None
        loud = echo.visitor_loud_now()
        reason = "words" if has_words else "loud" if loud else ""
        report = speaking and reason != last["reason"] and bool(reason)
        if speaking and reason != last["reason"]:
            last["reason"] = reason
        if speaking and reason == "loud":
            stopped_for_loudness["at"] = time.time()
        if speaking and reason:
            echo.talked_over()
        if not speaking or has_words or loud:
            original()
        if report:
            speech = activity.current_speech
            logger.info(
                "visitor talking over the agent (%s): stop asked; state=%s paused=%s interrupted=%s "
                "audio_interruption=%s allow=%s",
                reason,
                session.agent_state,
                activity._paused_speech is not None,
                getattr(speech, "interrupted", None),
                activity._interruption_by_audio_activity_enabled,
                getattr(speech, "allow_interruptions", None),
            )

    activity._interrupt_by_audio_activity = gated
    return True


def on_audio_commit(
    rt_session: llm.RealtimeSession,
    callback: Callable[[], None],
    *,
    server_turns: bool,
    before: Callable[[], None] | None = None,
) -> None:
    """Calls `callback` each time the visitor's held audio goes to the realtime model as one message
    (the model transcribes each one), and `before` just before it goes. LiveKit's turn detection sends it
    with commit_audio; with OpenAI's own turn detection the server commits when it hears the visitor stop
    (then `before` is never called)."""
    if server_turns:
        rt_session.on("input_speech_stopped", lambda _ev: callback())
        return
    original = rt_session.commit_audio

    def commit_audio() -> None:
        if before is not None:
            with contextlib.suppress(Exception):  # never break the turn over the transcript's language
                before()
        held = getattr(rt_session, "_pushed_duration_s", None)
        original()
        # The plugin sends nothing while under 100 ms of audio is held: then no message is made.
        if held is None or getattr(rt_session, "_pushed_duration_s", None) != held:
            with contextlib.suppress(Exception):  # never break the turn over a display nicety
                callback()

    rt_session.commit_audio = commit_audio  # type: ignore[method-assign]


def reply_played_s(metrics: llm.chat_context.MetricsReport | None) -> float | None:
    """Seconds of a reply's voice the visitor heard, when LiveKit measured it."""
    started = (metrics or {}).get("started_speaking_at")
    stopped = (metrics or {}).get("stopped_speaking_at")
    if isinstance(started, (int, float)) and isinstance(stopped, (int, float)) and stopped >= started:
        return round(stopped - started, 2)
    return None


def build_session(
    runtime: RuntimeConfig, proc: JobProcess, *, realtime: bool = False, gemini: bool = False
) -> AgentSession:
    agent_cfg = runtime.agent
    if gemini:
        # Gemini hears the visitor itself and decides when they have finished or talk over the agent.
        return AgentSession(llm=gemini_live.build_model(agent_cfg.voice.realtime_voice, agent_cfg.voice.vocabulary))
    if realtime:
        if realtime_turn_spec() != "livekit":
            return AgentSession(llm=build_realtime_model(runtime))
        # Turns come from our side: Silero hears speech, Deepgram turns it into words, the turn
        # detector decides the visitor is done, then the audio goes to the model. No words, no turn.
        stt_cfg = agent_cfg.stt
        english = stt_cfg.language.startswith("en")
        return AgentSession(
            llm=build_realtime_model(runtime),
            stt=deepgram.STT(
                model=stt_cfg.model,
                language=stt_cfg.language,
                keyterm=[*CONTACT_KEYTERMS, *agent_cfg.voice.vocabulary] if english else NOT_GIVEN,
            ),
            vad=proc.userdata.get("vad") or silero.VAD.load(min_silence_duration=VAD_MIN_SILENCE_S),
            turn_handling={
                "turn_detection": MultilingualModel(),
                # At least 0.6 s of quiet before a turn ends: at 0.3 s a natural pause split "How fast do
                # you reply | after I tap the talk button?" into two turns (4 Nov), the first reply was
                # thrown away and the model answered the meaningless tail.
                "endpointing": {"mode": "dynamic", "min_delay": 0.6, "max_delay": 1.3},
                # The visitor's voice stops the agent: real words, or speech clearly louder than the
                # agent's own echo (decided in gate_interruptions; words come a second or two late).
                # Noise and the echo don't, and a stop without words resumes the reply.
                "interruption": {
                    "enabled": True,
                    "min_duration": 0.3,
                    "min_words": 0,
                    "resume_false_interruption": True,
                    "false_interruption_timeout": 1.5,
                },
            },
        )
    if runtime.mode == "text":
        # No STT/TTS/VAD: text arrives on lk.chat, replies go out on lk.transcription.
        return AgentSession(llm=build_llm(runtime), vad=None)

    vad = proc.userdata.get("vad") or silero.VAD.load(min_silence_duration=VAD_MIN_SILENCE_S)
    # Deepgram reads DEEPGRAM_API_KEY; the LLM plugin reads ANTHROPIC_API_KEY or GROQ_API_KEY.
    stt_cfg = agent_cfg.stt
    # Keyterm prompting is a nova-3 feature; only send it for English to avoid rejected requests.
    keyterm = CONTACT_KEYTERMS if stt_cfg.model.startswith("nova-3") and stt_cfg.language.startswith("en") else NOT_GIVEN
    return AgentSession(
        stt=deepgram.STT(model=stt_cfg.model, language=stt_cfg.language, keyterm=keyterm),
        llm=build_llm(runtime),
        tts=build_tts(runtime),
        vad=vad,
        turn_handling={
            "turn_detection": MultilingualModel(),
            "interruption": {"enabled": True},
            # Decide quickly that the visitor has finished: at most 1 s of waiting when the turn
            # detector is unsure (the default 3 s felt like the agent was stuck; calls showed it is
            # unsure on most turns). "dynamic" learns each visitor's pauses during the call.
            "endpointing": {"mode": "dynamic", "min_delay": 0.3, "max_delay": 1.0},
            # Start the likely reply (text and voice) while the end of the turn is still being
            # confirmed. One attempt per turn: every attempt is an LLM request, and rate limits are tight.
            "preemptive_generation": {"enabled": True, "preemptive_tts": True, "max_retries": 1},
        },
    )


def room_options_for(mode: str, text_input_cb: Callable[..., Awaitable[None]] | None = None) -> room_io.RoomOptions:
    common = {
        # lk.chat; the callback, when given, decides what happens with a typed message (live inbox).
        "text_input": room_io.TextInputOptions(text_input_cb=text_input_cb) if text_input_cb else True,  # type: ignore[arg-type]
        "text_output": True,  # lk.transcription
        "close_on_disconnect": True,  # visitor leaving closes the session
        "delete_room_on_close": True,  # rooms are single-use (tf-<conversationId>)
    }
    if mode == "text":
        return room_io.RoomOptions(audio_input=False, audio_output=False, **common)
    return room_io.RoomOptions(audio_input=True, audio_output=True, **common)


def staff_aware_text_input(
    taken_over: Callable[[], bool],
    keep: Callable[[str], Awaitable[None]],
    default: Callable[..., object] | None = None,
) -> Callable[[AgentSession, room_io.TextInputEvent], Awaitable[None]]:
    """The callback for typed visitor messages: LiveKit's own (the AI answers) normally; while a person
    from the team has the conversation, `keep` saves the message and nothing answers it."""
    answer = default or room_io.TextInputOptions().text_input_cb

    async def on_text(sess: AgentSession, ev: room_io.TextInputEvent) -> None:
        if taken_over():
            await keep(ev.text)
            return
        result = answer(sess, ev)
        if asyncio.iscoroutine(result):
            await result

    return on_text


def _reason_from_close(reason: CloseReason) -> EndedReason | None:
    if reason == CloseReason.PARTICIPANT_DISCONNECTED:
        return "visitor_left"
    if reason == CloseReason.ERROR:
        return "error"
    if reason in (CloseReason.USER_INITIATED, CloseReason.TASK_COMPLETED):
        return "agent_ended"
    return None  # JOB_SHUTDOWN: decided when finalizing


def _raw_metadata(ctx: JobContext) -> str:
    raw = ctx.job.metadata
    if not raw:
        # Local testing (console / connect) has no dispatch metadata.
        raw = os.environ.get("TALKFRONT_DISPATCH_METADATA", "")
    return raw


async def _open_phone_call(
    ctx: JobContext, api: TalkfrontApi, dispatch: phone.PhoneDispatch
) -> tuple[DispatchMetadata, phone.PhoneCall] | None:
    """A call from a phone line: there is no conversation yet (the widget makes one before dispatch).
    Find the caller, ask the web app to open the conversation, and tell the caller and hang up if it
    says no. Returns the metadata the normal voice flow runs with, or None when the job is over."""
    await ctx.connect()
    participant = await phone.wait_for_caller(ctx)
    call = phone.phone_call_info(participant) if participant is not None else None
    if call is None:
        logger.warning("phone dispatch without a caller on the line; leaving")
        await api.aclose()
        ctx.shutdown(reason="no caller")
        return None
    try:
        conversation_id = await api.open_phone_call(phone.build_open_call_request(dispatch, ctx.room.name, call))
    except InternalApiError as e:
        # The caller's number is never logged.
        logger.info("phone call not taken: %s %s", e.status, e.code or "")
        await api.aclose()
        await phone.say_and_hang_up(ctx, phone.refusal_text(e.code))
        return None
    meta = DispatchMetadata(
        conversation_id=conversation_id,
        agent_id=dispatch.agent_id,
        organization_id=dispatch.organization_id,
        mode="voice",
    )
    return meta, call


_GOODBYE_WORDS = re.compile(
    r"\b(bye|goodbye|good bye|see you|see ya|that'?s all|that is all|that'?ll be all|nothing else|no more|i'?m done|i am done|hang ?up|disconnect|(end|ends|ended|close|cut|stop|finish)( the| this)? (call|chat|conversation)|(call|chat|conversation) (never |doesn'?t |does not |didn'?t )?(end|ends|ended|stop|stops)|"
    r"thanks?|thank you|cheers|khuda ?hafiz|allah ?hafiz|alvida|shukriya|shukria|bas)\b"
    r"|خدا حافظ|اللہ حافظ|شکریہ|الوداع|बाय|धन्यवाद|अलविदा|शुक्रिया|مع السلامة|شكرا|وداعا",
    re.IGNORECASE,
)


def sounds_like_goodbye(*texts: str) -> bool:
    """The visitor's latest words include a goodbye, thanks or a request to end (English, Urdu, Hindi, Arabic)."""
    return any(_GOODBYE_WORDS.search(t or "") for t in texts)


# A message longer than this that ends in a lone "bye" is not clearly a goodbye.
DOUBTFUL_BYE_MIN_WORDS = 9


def goodbye_is_doubtful(text: str) -> bool:
    """A long message whose only goodbye word is "bye": speech to text often hears "why" as "bye"
    (5 Nov: a visitor explaining a problem ended "...so, why?", heard as "So, bye.", and the call ended)."""
    cues = [m.group(0).lower() for m in _GOODBYE_WORDS.finditer(text or "")]
    return bool(cues) and all(c == "bye" for c in cues) and len(re.findall(r"[\w']+", text)) >= DOUBTFUL_BYE_MIN_WORDS


# How long the visitor must be silent before speech counts as paused (silero default 0.55 s).
# The turn detector then decides whether they are done, so this can be short.
VAD_MIN_SILENCE_S = 0.3


def _watch_voices_while_idle() -> None:
    """Keeps the realtime voices' checks fresh in a waiting process, so a call rarely waits for one."""
    while True:
        time.sleep(REALTIME_PROBE_EVERY_S * 0.9)
        gemini_live.refresh_health()
        refresh_openai_health(block=True)


def prewarm(proc: JobProcess) -> None:
    proc.userdata["vad"] = silero.VAD.load(min_silence_duration=VAD_MIN_SILENCE_S)
    import threading

    if os.environ.get("GEMINI_API_KEY"):
        gemini_live.preload()

    checks = [
        threading.Thread(target=check, daemon=True)
        for check in (gemini_live.refresh_health, lambda: refresh_openai_health(block=True))
    ]
    for check in checks:
        check.start()
    for check in checks:
        check.join()
    threading.Thread(target=_watch_voices_while_idle, name="talkfront-voice-watch", daemon=True).start()


# shutdown_process_timeout: the final flush + /end need a few seconds after the room closes.
# Starting a job process (plugins, onnxruntime, Silero) can take over 10 s on Windows; the default
# 10 s initialize timeout made the first spawn fail and retry.
# How many conversations this worker takes at once (MAX_CONVERSATIONS env). LiveKit's own measure is the
# CPU, and one call starting on this small server spiked it over the limit: the only worker was then
# marked full, and the next visitor waited for an agent (5 Nov, 12 Dec). Counting calls is steady.
MAX_CONVERSATIONS_DEFAULT = 12


def _load(worker: AgentServer) -> float:
    limit = os.environ.get("MAX_CONVERSATIONS", "")
    return len(worker.active_jobs) / (int(limit) if limit.isdigit() and int(limit) > 0 else MAX_CONVERSATIONS_DEFAULT)


server = AgentServer(
    setup_fnc=prewarm, shutdown_process_timeout=25.0, initialize_process_timeout=30.0,
    # Calls that start together each find a ready process, instead of one waiting seconds for a new one.
    num_idle_processes=3, load_fnc=_load, load_threshold=0.99,
)


# LIVEKIT_AGENT_NAME lets a dev worker share a LiveKit project with production without taking its calls.
@server.rtc_session(agent_name=os.environ.get("LIVEKIT_AGENT_NAME") or AGENT_NAME)
async def entrypoint(ctx: JobContext) -> None:
    raw_metadata = _raw_metadata(ctx)
    phone_dispatch: phone.PhoneDispatch | None = None
    meta: DispatchMetadata | None = None
    try:
        if phone.is_phone_dispatch(raw_metadata):
            phone_dispatch = phone.parse_phone_dispatch(raw_metadata)
        else:
            meta = parse_dispatch_metadata(raw_metadata)
    except ContractError as e:
        logger.error("cannot start: %s", e)
        ctx.shutdown(reason="invalid dispatch metadata")
        return

    try:
        api = TalkfrontApi(ApiSettings.from_env())
    except InternalApiError as e:
        logger.error("cannot start: %s", e)
        ctx.shutdown(reason="internal api not configured")
        return

    # A phone call (LiveKit SIP) opens its conversation here; a widget session already has one.
    phone_call: phone.PhoneCall | None = None
    if phone_dispatch is not None:
        opened = await _open_phone_call(ctx, api, phone_dispatch)
        if opened is None:
            return
        meta, phone_call = opened
    assert meta is not None

    ctx.log_context_fields = {
        "conversation_id": meta.conversation_id,
        "mode": meta.mode,
        **({"channel": "phone"} if phone_call is not None else {}),
    }
    # Widget-only features (captions, greeting audio file, reply cut notices) are off for a phone caller.
    features = phone.widget_features(sip=phone_call is not None)

    end_reason = EndReason()
    end_once = OnceGuard()
    started_at: float | None = None
    session: AgentSession | None = None
    session_closed = asyncio.Event()
    transcript = TranscriptBuffer(lambda rows: api.append_messages(meta.conversation_id, rows))
    background: list[asyncio.Task[None]] = []

    async def _finalize() -> None:
        for task in background:
            task.cancel()
        if session is not None and not session_closed.is_set():
            # The framework closes the session in its own shutdown callback; give it a moment so
            # the last turns land in the transcript.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(session_closed.wait(), SESSION_CLOSE_WAIT_S)
        await transcript.aclose()

        # No recorded reason means the job itself shut down (room closed/emptied), which in
        # practice is the visitor going away.
        reason = end_reason.resolve("visitor_left")
        duration = time.monotonic() - started_at if started_at is not None else 0.0
        try:
            await api.end_conversation(meta.conversation_id, build_end_request(reason, duration))
            logger.info("conversation ended: %s after %ds", reason, round(duration))
        except InternalApiError as e:
            logger.error("could not report conversation end (%s): %s", reason, e)
        finally:
            await api.aclose()

    async def finalize(_shutdown_reason: str = "") -> None:
        await end_once.run(_finalize)

    ctx.add_shutdown_callback(finalize)

    # Which live voice has room right now is checked while the call's settings are fetched, so it costs no time.
    voice_check = asyncio.ensure_future(asyncio.to_thread(gemini_live.healthy)) if meta.mode == "voice" else None
    try:
        runtime = await api.get_runtime(meta.conversation_id)
    except InternalApiError as e:
        logger.error("runtime config fetch failed, leaving the room: %s", e)
        end_reason.set("error")
        ctx.shutdown(reason="runtime config unavailable")
        return

    if runtime.mode != meta.mode:
        logger.warning("dispatch mode %s differs from runtime mode %s; using runtime", meta.mode, runtime.mode)

    last_visitor_text = {"text": "", "previous": ""}
    agent_spoke_at = {"t": 0.0}
    heard_now = {"text": ""}  # Gemini: the visitor's words so far in the current turn
    if voice_check is not None:
        await voice_check
    engine = realtime_engine(runtime, meta.organization_id)
    realtime = engine is not None
    gemini = engine == "gemini"
    session = build_session(runtime, ctx.proc, realtime=realtime, gemini=gemini)
    # Realtime voices get their own, shorter prompt with the whole knowledge base in it (when it fits):
    # they answer at once instead of searching, and talk like a person instead of reading results.
    live = runtime.agent.live if realtime else None
    prompt = live.prompt if live is not None else runtime.agent.system_prompt
    knows_everything = live is not None and live.knowledge_complete
    no_hindi_script = gemini and not gemini_live.writes_hindi(runtime.agent.stt.language)
    chosen_voice = None if realtime else provider_voice_for(runtime, quiet=True)
    logger.info(
        "voice engine: %s",
        f"realtime ({engine})" if realtime
        else f"classic ({chosen_voice.provider} voice)" if chosen_voice is not None
        else "classic" if runtime.mode == "voice" else "text",
    )

    def speak(text: str, *, allow_interruptions: bool = True):  # type: ignore[no-untyped-def]
        """Say a fixed sentence. A realtime model has no separate voice, so it is asked to say it.
        With server-side turn detection every reply must stay interruptible."""
        if realtime:
            return session.generate_reply(instructions=f'Say exactly this, word for word, and nothing else: "{text}"')
        return session.say(text, allow_interruptions=allow_interruptions)

    def speak_naturally(what: str, fixed: str, *, allow_interruptions: bool = True):  # type: ignore[no-untyped-def]
        """A line the agent says on its own (a check-in, a goodbye). Realtime voices put it in their own
        words, in the language of the call; the other voices say the fixed English sentence."""
        if live is None:
            return speak(fixed, allow_interruptions=allow_interruptions)
        return session.generate_reply(
            instructions=f"{what} Speak the language of this call. Say just that one line."
        )

    turns = TurnCounter()
    activity = {"any": time.monotonic(), "user": time.monotonic()}

    def _touch(by_user: bool) -> None:
        now = time.monotonic()
        activity["any"] = now
        if by_user:
            activity["user"] = now

    # Realtime transcripts arrive after the model has already started answering, so tools that need
    # "the visitor replied" (confirm_message, end_call) would lag a turn. Count the turn when they speak.
    speech_turns = {"started": 0, "transcribed": 0}
    transcript_arrived = asyncio.Event()
    # Realtime: the visitor's transcript can arrive after the agent has started answering. Save it at
    # the moment they stopped talking, so the saved conversation reads in the order it was spoken.
    last_speech_end = {"t": 0.0, "used": 0.0}
    # Voice activity alone is not the visitor speaking: the agent's own voice from their speakers
    # sets it off too. Their speech counts once speech to text hears their words (not echo).
    echo = EchoGuard()
    visitor_speech = {"speaking": False, "words": False, "ended_at": 0.0}

    @session.on("user_state_changed")
    def _on_user_state(ev: UserStateChangedEvent) -> None:
        if ev.new_state == "speaking":
            visitor_speech.update(speaking=True, words=False)
        elif ev.old_state == "speaking":
            visitor_speech.update(speaking=False, ended_at=time.time())
            if visitor_speech["words"]:
                last_speech_end["t"] = visitor_speech["ended_at"]

    def _on_visitor_words() -> None:
        if visitor_speech["words"]:
            return
        visitor_speech["words"] = True
        if not visitor_speech["speaking"]:
            # The words came in after the voice activity ended.
            last_speech_end["t"] = visitor_speech["ended_at"]
        _touch(by_user=True)
        if realtime:
            turns.user_turn()
            speech_turns["started"] += 1
            transcript_arrived.clear()

    echo.on_visitor_words = _on_visitor_words

    def _clear_echo_audio() -> None:
        """Realtime: drop the agent's own voice the microphone picked up, so the model doesn't hear
        it again in front of the visitor's next words."""
        with contextlib.suppress(Exception):
            agent.realtime_llm_session.clear_audio()

    @session.on("agent_state_changed")
    def _on_agent_state_for_echo(ev) -> None:  # type: ignore[no-untyped-def]
        echo.set_agent_speaking(ev.new_state == "speaking")
        if ev.old_state == "speaking":
            agent_spoke_at["t"] = time.monotonic()
        if realtime and not gemini and ev.old_state == "speaking" and echo.visitor_silent_while_agent_spoke():
            _clear_echo_audio()

    def _on_echo() -> None:
        # A sentence of echo, and the visitor said nothing lately: the held audio is only echo.
        if (
            realtime
            and not gemini
            and time.time() - echo.last_visitor_words_at > ECHO_CLEAR_AFTER_S
            and not echo.visitor_loud_now()
        ):
            _clear_echo_audio()

    @session.on("agent_state_changed")
    def _on_agent_speaking(ev) -> None:  # type: ignore[no-untyped-def]
        done = getattr(agent, "turn_done_at", None)
        if realtime and ev.new_state == "speaking" and done:
            logger.info("realtime reply started %.0f ms after the turn ended", (time.monotonic() - done) * 1000)
            agent.turn_done_at = None

    # Realtime: the visitor's messages so far (the n-th is live caption turn n), and the live captions.
    user_items = {"n": 0}
    captions_ref: dict[str, LiveCaptions | None] = {"c": None}

    # The language the realtime model's transcriber is told to write the visitor's words in. It guesses
    # from the sound otherwise, and an accent or a short phrase sends it astray (6 Nov: accented English
    # written in Urdu script, an Urdu goodbye written as Ukrainian). Set from what the live captions surely
    # heard for each message just before it goes, and kept when they are unsure.
    transcription_language = {"current": ""}

    def _pin_transcription_language() -> None:
        captions = captions_ref["c"]
        if captions is None:
            return
        language = captions.language_of(captions.next_message_turn)
        if not language or language == transcription_language["current"]:
            return
        from openai.types import realtime as rt

        transcription_language["current"] = language
        agent.realtime_llm_session.update_options(
            input_audio_transcription=rt.AudioTranscription(model=REALTIME_TRANSCRIBE_MODEL, language=language)
        )
        logger.info("the visitor's words are now transcribed as %s", language)

    def _as_heard(text: str, index: int) -> str:
        """The visitor's words to keep: an accented English speaker's transcript can come out in Urdu
        script ("Okay, goodbye" as "اوکے، گڈ بائے"); when the live captions surely heard English for
        that message, their words are kept instead."""
        captions = captions_ref["c"]
        if captions is None or not text or script_of(text) in (None, "LATIN"):
            return text
        english = captions.english_text(index)
        if english is None or not 0.4 <= len(english.split()) / max(len(text.split()), 1) <= 2.5:
            return text
        logger.info("visitor spoke English but the transcript came in another script: keeping the English words")
        return english

    # Notices to the widget still being sent (kept so they are not garbage collected half way).
    notices: set[asyncio.Task[None]] = set()

    def _visitor_identity() -> str | None:
        try:
            visitor = session.room_io.linked_participant
        except Exception:
            return None
        return visitor.identity if visitor is not None else None

    def _keep_task(task: asyncio.Future[None], what: str) -> None:
        notices.add(task)  # type: ignore[arg-type]

        def done(t: asyncio.Future[None]) -> None:
            notices.discard(t)  # type: ignore[arg-type]
            if not t.cancelled() and t.exception() is not None:
                logger.warning("%s failed: %s", what, type(t.exception()).__name__)

        task.add_done_callback(done)

    def _tell_widget(topic: str, payload: dict[str, object]) -> None:
        _keep_task(asyncio.ensure_future(send_json(ctx.room, _visitor_identity(), topic, payload)), "widget notice")

    # ------------------------------------------------------------------ live inbox (takeover by the team)
    # One change at a time, so each starts from the one before it.
    history_lock = asyncio.Lock()

    async def _remember(role: str, text: str, *, answer_after: bool = False) -> None:
        """Adds a line to the model's chat history (it reads it once the AI answers again)."""
        if gemini and role == "system":
            # Gemini Live takes no system lines in the history.
            role, text = "user", gemini_live.note(text)
        async with history_lock:
            updated = agent.chat_ctx.copy()
            updated.add_message(role=role, content=text)  # type: ignore[arg-type]
            await agent.update_chat_ctx(updated)
            if answer_after and not desk.active and end_reason.value is None:
                session.generate_reply()

    def _remember_soon(role: str, text: str, *, answer_after: bool = False) -> None:
        _keep_task(asyncio.ensure_future(_remember(role, text, answer_after=answer_after)), "chat history update")

    # The visitor wrote or said something since the team member's last message (answered after hand back).
    unanswered = {"visitor": False}
    left_open = {"text": ""}  # Gemini: what they said

    async def _keep_visitor_line(text: str) -> None:
        """A visitor message the AI does not answer because a team member has the conversation: saved,
        and kept in the model's history. (Realtime voice saves its own transcript through the session.)"""
        text = text.strip()
        if not text:
            return
        _touch(by_user=True)
        turns.user_turn()
        last_visitor_text["previous"] = last_visitor_text["text"]
        last_visitor_text["text"] = text
        unanswered["visitor"] = True
        transcript.add("user", text, time.time())
        await _remember("user", text)

    def _staff_joined(name: str) -> None:
        logger.info("a team member took the conversation over")
        text = joined_text()
        if desk.spoken_pending == 0:
            with contextlib.suppress(Exception):
                stopping = session.interrupt()  # the AI stops mid-reply
                stopping.add_done_callback(lambda f: f.cancelled() or f.exception())
        _touch(by_user=False)
        # The business's own record keeps who it was; the visitor only ever sees "the team".
        transcript.add("system", joined_line_for_team(name), time.time())
        _tell_widget(TOPIC_NOTICE, {"type": "joined", "text": text})
        _remember_soon("system", joined_note_for_model())

    def _staff_said(text: str, name: str, message_id: str) -> None:
        _touch(by_user=False)
        unanswered["visitor"] = False
        transcript.add("staff", text, time.time())
        if runtime.mode == "text":
            _tell_widget(TOPIC_STAFF_REPLY, {"id": message_id, "text": text})
            _remember_soon("assistant", text)
            return
        # Voice: the agent's voice says it word for word. The session adds it to the chat history as an
        # agent reply; that reply is saved above as "staff" already (see StaffDesk.claim_spoken).
        try:
            handle = speak(text)
        except Exception as e:
            logger.warning("team member's words were not spoken: %s", type(e).__name__)
            return
        desk.expect_spoken(handle)
        loop = asyncio.get_running_loop()
        handle.add_done_callback(lambda h: loop.call_soon(desk.forget_spoken, h))

    def _staff_left(name: str, auto: bool) -> None:
        logger.info("conversation handed back to the AI%s", " (no word from the team)" if auto else "")
        text = back_text(runtime.agent.name)
        _touch(by_user=False)
        transcript.add("system", text, time.time())
        _tell_widget(TOPIC_NOTICE, {"type": "left", "text": text})
        # A visitor message the team member left unanswered gets the AI's answer now.
        if gemini and unanswered["visitor"] and end_reason.value is None:
            # Gemini has already written an answer that nobody heard, and would carry on in the middle of it.
            session.generate_reply(instructions=released_note_for_model(unheard=left_open["text"]))
        else:
            _remember_soon("system", released_note_for_model(), answer_after=unanswered["visitor"])
        unanswered["visitor"] = False
        if auto:
            _keep_task(asyncio.ensure_future(api.release_takeover(meta.conversation_id)), "takeover release report")

    desk = StaffDesk(on_join=_staff_joined, on_say=_staff_said, on_release=_staff_left)

    def _on_staff_data(packet: rtc.DataPacket) -> None:
        if packet.topic != TOPIC_STAFF:
            return
        # Only the web app's server sends these (a server SDK sends without a participant). The visitor's
        # browser can publish data too, and must never be able to silence the AI or speak as the team.
        if packet.participant is not None:
            logger.warning("ignored a team command sent by a participant")
            return
        cmd = parse_staff_command(packet.data)
        if cmd is None:
            logger.warning("ignored an unreadable team command")
            return
        if end_reason.value is not None:
            return  # the conversation is ending
        desk.handle(cmd)

    _text_input = staff_aware_text_input(lambda: desk.active, _keep_visitor_line)

    def _show_reply_cut(item: llm.ChatMessage) -> None:
        """The visitor talked over this reply and it stopped part way. Its bubble looked like any
        finished reply, so the next one read as the agent changing its mind mid-sentence: tell the
        widget, which marks it as cut or takes it away when it was barely heard."""
        text = (item.text_content or "").strip()
        try:
            visitor = session.room_io.linked_participant
        except Exception:
            visitor = None
        if not text or visitor is None:
            return
        payload: dict[str, object] = {"text": text}
        played = reply_played_s(item.metrics)
        if played is not None:
            payload["played_s"] = played
        task = asyncio.ensure_future(send_json(ctx.room, visitor.identity, TOPIC_REPLY_CUT, payload))
        notices.add(task)
        task.add_done_callback(notices.discard)

    @session.on("conversation_item_added")
    def _on_item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        if isinstance(item, llm.ChatMessage) and item.role in ("user", "assistant"):
            _touch(by_user=item.role == "user")
            # Voice only: replies are shown as they are spoken, so a cut one stops on screen too.
            if item.role == "assistant" and item.interrupted and runtime.mode == "voice" and features.reply_cut:
                _show_reply_cut(item)
            text = item.text_content
            if item.role == "user":
                if realtime and runtime.mode == "voice":
                    text = _as_heard(text or "", user_items["n"])
                user_items["n"] += 1
                turns.user_turn()
                last_visitor_text["previous"] = last_visitor_text["text"]
                last_visitor_text["text"] = text or ""
                speech_turns["transcribed"] = speech_turns["started"]
                transcript_arrived.set()
            created_at = item.created_at
            ended = last_speech_end["t"]
            if item.role == "user" and realtime and ended > last_speech_end["used"]:
                created_at = min(created_at, ended)
                last_speech_end["used"] = ended
            if item.role == "user" and desk.active and not gemini:  # Gemini: see _on_heard, this comes late
                unanswered["visitor"] = True
            # A team member's words spoken by the agent's voice were saved as "staff" already.
            staff_words = item.role == "assistant" and desk.claim_spoken()
            if text and no_hindi_script:
                text = romanize(text)
            if text and item.role == "assistant" and not staff_words and runtime.agent.no_dashes:
                text = clean_dashes(text)  # usually already clean (transcription_node); this makes sure
            if text and not staff_words:
                transcript.add(item.role, text, created_at)
            if item.metrics:
                _log_turn_latency(item.metrics, _LATENCY_KEYS if item.role == "assistant" else _VISITOR_TURN_KEYS)

    if gemini:
        @session.on("user_input_transcribed")
        def _on_heard(ev) -> None:  # type: ignore[no-untyped-def]
            # Gemini finishes the visitor's transcript only after its own reply. A tool call in between
            # (end_call on "bye") must already know what they said.
            if (ev.transcript or "").strip():
                _touch(by_user=True)
                heard_now["text"] = ev.transcript.strip()
                if desk.active and not ev.is_final:
                    unanswered["visitor"] = True
                    left_open["text"] = heard_now["text"]

        @session.on("error")
        def _on_voice_error(ev) -> None:  # type: ignore[no-untyped-def]
            if not getattr(getattr(ev, "error", None), "recoverable", True):
                gemini_live.mark_failed()

    @session.on("function_tools_executed")
    def _on_tools(ev: FunctionToolsExecutedEvent) -> None:
        for call, output in ev.zipped():
            transcript.add(
                "tool",
                describe_tool_call(
                    call.name,
                    call.arguments,
                    output.output if output is not None else None,
                    output.is_error if output is not None else False,
                ),
                call.created_at,
            )

    @session.on("close")
    def _on_close(ev: CloseEvent) -> None:
        session_closed.set()
        mapped = _reason_from_close(ev.reason)
        if mapped is not None:
            end_reason.set(mapped)
        if ev.error is not None:
            logger.error("session closed with error: %s", ev.error)
        ctx.shutdown(reason=f"session closed: {ev.reason.value}")

    draft = HandoffDraft(turns)
    end_call_blocked_at_turn = -1
    end_call_doubted_at_turn = -1

    async def _close_after_goodbye() -> None:
        """Waits for the goodbye to start and to finish playing, then closes the call."""

        async def until(speaking: bool, limit: float) -> None:
            end = time.monotonic() + limit
            while (session.agent_state == "speaking") is not speaking and time.monotonic() < end:
                await asyncio.sleep(0.05)

        await until(False, GOODBYE_PLAYOUT_TIMEOUT_S)  # words said together with the tool call
        await until(True, GOODBYE_START_TIMEOUT_S)
        await until(False, GOODBYE_PLAYOUT_TIMEOUT_S)
        await asyncio.sleep(GOODBYE_GRACE_S)
        session.shutdown()

    async def _end_call(ctx: RunContext) -> str:
        nonlocal end_call_blocked_at_turn, end_call_doubted_at_turn
        if desk.active:
            logger.info("end_call refused: a team member has the conversation")
            return "Not ended: a person from the team is talking with the visitor now. Say nothing."
        if end_reason.value in ("visitor_left", "max_duration"):
            # Asked for the last words of a call that is closing, Gemini sometimes calls this first.
            return "The call is closing by itself now. Say the one short goodbye you were asked for, and use no tool."
        # A message the visitor wanted to leave must not be lost: refuse once per visitor turn while
        # it is prepared but unsent. If they say they don't want it, the next call ends the conversation.
        # Realtime: the words that prompted this may not be transcribed yet; give them a moment.
        if realtime and speech_turns["transcribed"] < speech_turns["started"]:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(transcript_arrived.wait(), END_CALL_TRANSCRIPT_WAIT_S)
        # Models sometimes end a call on "Hi, can you hear me?": only end after the visitor's own goodbye.
        # The goodbye may be one turn back ("thank you so much" ... "so the call never ends?"), or only in
        # the other speech to text's words (the model's transcript said "But" for "bye").
        if not sounds_like_goodbye(
            last_visitor_text["text"],
            last_visitor_text["previous"],
            agent.heard_recently(HEARD_FOR_GOODBYE_S),
            heard_now["text"],
        ):
            logger.info("end_call refused: the visitor did not say goodbye")
            if gemini and (session.agent_state == "speaking" or time.monotonic() - agent_spoke_at["t"] < 3):
                raise llm.StopResponse()  # it already said something with the call; now it waits for them
            return "Not ended: the visitor has not said goodbye. Don't end the conversation; answer what they said."
        if goodbye_is_doubtful(last_visitor_text["text"]) and end_call_doubted_at_turn != turns.user_turns:
            end_call_doubted_at_turn = turns.user_turns
            logger.info("end_call refused: a lone 'bye' after a long message may be 'why'")
            return (
                "Not ended: their message ended in a lone \"bye\", which is often a misheard \"why\". Don't say "
                "goodbye. Answer what they said (if they were asking why, explain), then ask if there's anything "
                "else. If they then say goodbye, end the call."
            )
        if draft.pending and end_call_blocked_at_turn != turns.user_turns:
            end_call_blocked_at_turn = turns.user_turns
            logger.info("end_call refused: a prepared message is not sent yet")
            return (
                "Not ended yet: the message for the team is prepared but not sent. In one short, friendly "
                "sentence, ask whether you should send it before they go (don't say you can't send it or can't "
                "end the call). If they say yes, call confirm_message and then end_call; if no, call end_call again."
            )
        end_reason.set("agent_ended")
        logger.info("agent is ending the conversation")
        # The goodbye is spoken on this same speech handle; close once it has played. The room is
        # deleted on close, so the widget shows the conversation as ended.
        if gemini:
            # Gemini speaks after a tool in a new reply, not on this speech handle.
            _keep_task(asyncio.ensure_future(_close_after_goodbye()), "closing after the goodbye")
        else:
            ctx.speech_handle.add_done_callback(
                lambda _: asyncio.get_running_loop().call_later(GOODBYE_GRACE_S, session.shutdown)
            )
        return (
            "Say a short, warm goodbye in one sentence, the way a person would (for example: \"Thanks for "
            "calling, have a great day!\"). Don't talk about ending, closing or sending off the call."
        )

    end_call = function_tool(
        _end_call,
        name="end_call",
        description=(
            "End the conversation. Use it when the visitor says goodbye, thanks you and has nothing else, or "
            "asks you to hang up or end the chat. After calling it, say one short goodbye; nothing else."
        ),
    )

    # Page guide (off unless the business turned it on): the widget describes the visitor's page on
    # tf.page, the agent can point at an element of it with point_to (tf.point).
    page: PageContext | None = PageContext() if runtime.page_guide else None

    async def _send_point(payload: dict[str, object]) -> bool:
        try:
            visitor = session.room_io.linked_participant
        except Exception:
            visitor = None
        if visitor is None:
            return False
        await send_json(ctx.room, visitor.identity, TOPIC_POINT, payload)
        return True

    agent = TalkfrontAgent(
        instructions=prompt,
        tools=[
            t
            for t in (
                *build_tools(api, runtime, turns, draft, (page, _send_point) if page else None, live=live is not None),
                end_call,
            )
            if not (knows_everything and t.info.name == "search_knowledge")
        ],
        api=None if knows_everything else api,
        conversation_id=runtime.conversation_id,
        realtime=realtime,
        echo=echo if runtime.mode == "voice" else None,
        no_dashes=runtime.agent.no_dashes,
        no_hindi_script=no_hindi_script,
    )
    agent.on_echo = _on_echo
    agent.taken_over = lambda: desk.active
    if realtime:
        keep_ai_silent(session, lambda: desk.active)
    agent.on_held_turn = _keep_visitor_line

    if page is not None:
        page_lock = asyncio.Lock()

        async def _read_page(reader: rtc.TextStreamReader) -> None:
            raw = await read_capped(reader)
            if raw is None:
                logger.warning("page description ignored: too long")
                return
            async with page_lock:  # in order: a slow update must not overwrite a newer page
                if not page.update(raw):
                    return
                try:
                    if gemini:  # the prompt can't change during a call, so the page comes as a note
                        await _remember("system", page_section(page))
                    else:
                        await agent.update_instructions(instructions_with_page(prompt, page))
                    logger.info("page updated: %d elements", len(page.elements))
                except Exception as e:
                    logger.warning("could not update the page in the instructions: %s", type(e).__name__)

        def _on_page(reader: rtc.TextStreamReader, _identity: str) -> None:
            task = asyncio.ensure_future(_read_page(reader))
            notices.add(task)
            task.add_done_callback(notices.discard)

        ctx.room.register_text_stream_handler(TOPIC_PAGE, _on_page)
    # The first knowledge search of a call is slow (about 650 ms against 60 to 100 ms later: cold
    # connections and a cold serverless function). Do one now, while the visitor is still joining.
    agent.prefetch_knowledge(WARMUP_QUERY)

    joined_at = time.time()
    try:
        # record=False: LiveKit Cloud keeps no audio, transcripts or traces of calls, whatever the project
        # setting says (the Privacy Policy promises we don't record call audio).
        await session.start(agent=agent, room=ctx.room, room_options=room_options_for(runtime.mode, _text_input), record=False)
    except Exception:
        logger.exception("session failed to start")
        end_reason.set("error")
        ctx.shutdown(reason="session start failed")
        return

    transcript.start()
    if gemini:
        gemini_live.send_notes_as_system(agent.realtime_llm_session)
    if no_hindi_script:
        gemini_live.romanize_transcripts(agent.realtime_llm_session)
    # Voice: take the agent's own voice out of the visitor's microphone (aec.py) before voice detection,
    # speech to text, the realtime model and live captions hear it.
    echo_free: aec.EchoCancelledInput | None = None
    if runtime.mode == "voice" and aec.enabled() and session.input.audio is not None and session.output.audio is not None:
        try:
            canceller = aec.EchoCanceller()
            session.output.audio = aec.EchoReferenceOutput(session.output.audio, canceller)
            echo_free = aec.EchoCancelledInput(session.input.audio, canceller)
            session.input.audio = echo_free
        except Exception as e:
            logger.warning("echo cancellation not started: %s", e)
    if gemini and echo_free is not None:
        meter = gemini_live.SpeechMeter()

        def _hear_visitor(frame: rtc.AudioFrame) -> None:
            if meter.hear(frame):
                _touch(by_user=True)

        echo_free.listeners.append(_hear_visitor)
        gate = gemini_live.EchoGate()
        session.on("agent_state_changed", lambda ev: gate.set_speaking(ev.new_state == "speaking", time.monotonic()))
        session.input.audio = gemini_live.gated_input(echo_free, gate, lambda: canceller.engaged)
    if realtime and not gemini and realtime_turn_spec() == "livekit" and not gate_interruptions(session, echo):
        logger.warning("interruption gate not installed: the agent's echo may cut its replies")

    # Replies go to the visitor RoomIO is linked to, so wait for that link before greeting. If the
    # visitor never arrives (closed the page while we joined), leave without billing anything.
    def _visitor_linked() -> bool:
        try:
            return session.room_io.linked_participant is not None
        except Exception:
            return True  # can't tell; don't end the call over it

    deadline = time.monotonic() + VISITOR_LINK_TIMEOUT_S
    while not _visitor_linked() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    if not _visitor_linked():
        logger.info("visitor never joined within %ds; leaving", VISITOR_LINK_TIMEOUT_S)
        end_reason.set("visitor_left")
        ctx.shutdown(reason="visitor never joined")
        return

    # Live inbox: commands from the web app when a team member takes the conversation over.
    ctx.room.on("data_received", _on_staff_data)

    if realtime and not gemini and features.live_captions:  # Gemini writes the visitor's words down itself
        stt_language = runtime.agent.stt.language
        caption_frames: asyncio.Queue[rtc.AudioFrame] | None = None
        if echo_free is not None:
            caption_frames = asyncio.Queue()
            echo_free.listeners.append(caption_frames.put_nowait)
        captions = captions_ref["c"] = LiveCaptions(
            ctx.room,
            language=stt_language,
            keyterms=list(runtime.agent.voice.vocabulary) if stt_language.startswith("en") else [],
            on_final=agent.prefetch_knowledge,
            is_echo=echo.is_echo,
            frames=caption_frames,
        )
        try:
            captions.start(session.room_io.linked_participant)  # type: ignore[arg-type]
            background.extend(t for t in (captions._task, captions._sender) if t is not None)
            # Words heard while the agent speaks wait until the visitor talks over it (else they were its echo).
            session.on("agent_state_changed", lambda ev: captions.agent_speaking(ev.new_state == "speaking"))
            echo.on_talked_over = captions.talked_over
            # A caption turn ends exactly when the model gets that audio as a message, so caption turn n
            # and the model's transcript n are the same words (one visitor bubble, parts in order).
            on_audio_commit(
                agent.realtime_llm_session,
                captions.committed,
                server_turns=realtime_turn_spec() != "livekit",
                before=_pin_transcription_language,
            )
        except Exception as e:
            logger.warning("live captions not started: %s", type(e).__name__)

    started_at = time.monotonic()
    greeting = runtime.agent.greeting.strip()
    offer = runtime.help_offer
    continuation = runtime.continuation
    if offer is not None and runtime.mode == "voice" and not meta.greeting_played:
        # Opened from the help bubble: one opener that greets and offers help with what it was about
        # (the widget does not play its ready-made greeting for these calls).
        session.generate_reply(instructions=offer.opener)
    elif continuation is not None and runtime.mode == "voice" and not meta.greeting_played:
        # The visitor tapped the microphone in a chat that already has messages: pick up where it left
        # off instead of saying hello again (the widget skips its ready-made greeting for these too).
        session.generate_reply(instructions=continuation.opener)
    elif continuation is not None and runtime.mode == "text":
        # A continued text chat: the greeting was said at the start of the chat, not again here.
        pass
    elif greeting and runtime.mode == "text":
        # A text chat starts with the visitor's first message, and the widget already shows the
        # greeting above it. Saying it now would land after their question, so only record it.
        transcript.add("assistant", greeting, joined_at)
    elif greeting and meta.greeting_played:
        # The widget played this greeting from its own copy the moment the visitor tapped Talk (the call
        # takes 2 to 5 s to connect). Don't say it again: record it and tell the model it was said.
        transcript.add("assistant", greeting, joined_at)
        said = agent.chat_ctx.copy()
        said.add_message(role="assistant", content=greeting)
        told = asyncio.ensure_future(agent.update_chat_ctx(said))
        told.add_done_callback(
            lambda t: t.cancelled()
            or t.exception() is None
            or logger.warning("model not told about the widget's greeting: %s", type(t.exception()).__name__)
        )
    elif greeting:
        voice = runtime.agent.voice.realtime_voice
        if gemini:
            voice = f"{greeting_cache.GEMINI}{gemini_live.voice_for(voice)}"
        audio = greeting_cache.cached(voice, greeting) if realtime and features.greeting_audio else None
        if audio is not None:
            # Ready-made audio: the visitor hears the greeting at once instead of after the model
            # has been asked to say it (about 2 s).
            handle = session.say(greeting, audio=greeting_cache.frames(audio))

            def _greeting_said(_handle) -> None:  # type: ignore[no-untyped-def]
                # The model did not say it itself; tell it, so its first answer doesn't greet again.
                task = asyncio.ensure_future(agent.update_chat_ctx(agent.chat_ctx))
                task.add_done_callback(
                    lambda t: t.cancelled()
                    or t.exception() is None
                    or logger.warning("model not told about the greeting: %s", type(t.exception()).__name__)
                )

            handle.add_done_callback(_greeting_said)
        else:
            speak(greeting)
            if realtime and features.greeting_audio:
                greeting_cache.make_in_background(voice, greeting)

    async def _max_duration_watch(limit: int) -> None:
        await asyncio.sleep(limit)
        if not end_reason.set("max_duration"):
            return
        logger.info("max duration of %ds reached, saying goodbye", limit)
        try:
            handle = speak_naturally(
                "The time limit of this call is reached. Say so kindly in one short sentence and say goodbye. "
                "The call then closes by itself, so use no tool.",
                GOODBYE_TEXT,
                allow_interruptions=False,
            )
            if gemini:
                return await _close_after_goodbye()
            await asyncio.wait_for(handle.wait_for_playout(), GOODBYE_PLAYOUT_TIMEOUT_S)
        except Exception as e:  # the session may already be closing
            logger.warning("goodbye was not delivered: %s", e)
        session.shutdown(drain=True)

    background.append(
        asyncio.create_task(_max_duration_watch(runtime.agent.max_duration_sec), name="talkfront_max_duration")
    )

    async def _idle_watch(check_in_after: float, end_after: float) -> None:
        checked_in_at: float | None = None
        while True:
            await asyncio.sleep(2)
            if end_reason.value is not None:
                return  # ending already (goodbye, time limit): no more check-ins
            # Back to the AI when the team member has gone quiet; no check-ins while they have it.
            desk.check_idle()
            if desk.active:
                _touch(by_user=False)
                continue
            if getattr(session, "agent_state", None) in ("speaking", "thinking"):
                _touch(by_user=False)  # a long answer is not the visitor being idle
                continue
            now = time.monotonic()
            if checked_in_at is not None and activity["user"] > checked_in_at:
                checked_in_at = None  # the visitor came back
            idle = now - activity["any"]
            if checked_in_at is None and idle >= check_in_after:
                checked_in_at = now
                speak_naturally(
                    "The visitor has been quiet for a while. Check in casually, in a few words, like a person "
                    'on the phone would ("hey, you still there?").',
                    STILL_THERE_TEXT,
                )
            elif checked_in_at is not None and min(idle, now - checked_in_at) >= end_after:
                if not end_reason.set("visitor_left"):
                    return
                logger.info("visitor idle; ending the conversation")
                try:
                    handle = speak_naturally(
                        "They still haven't said anything. Say in one short, kind sentence that you'll let them go "
                        "and that they can come back any time. The call then closes by itself, so use no tool.",
                        IDLE_GOODBYE_TEXT,
                        allow_interruptions=False,
                    )
                    if gemini:
                        return await _close_after_goodbye()
                    await asyncio.wait_for(handle.wait_for_playout(), GOODBYE_PLAYOUT_TIMEOUT_S)
                except Exception as e:  # the session may already be closing
                    logger.warning("idle goodbye was not delivered: %s", e)
                session.shutdown(drain=True)
                return

    background.append(asyncio.create_task(_idle_watch(*IDLE_LIMITS_S[runtime.mode]), name="talkfront_idle"))
