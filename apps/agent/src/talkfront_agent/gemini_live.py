"""Gemini Live as a realtime voice: one model listens, thinks and speaks, in the visitor's language.

It sits next to OpenAI's realtime model (agent.py picks one per call, see `realtime_engine`). Gemini
hears the visitor directly and decides itself when they have finished, so there is no separate speech
to text, turn detector or voice in the way: replies start in about a second, it speaks Urdu, Hindi or
Arabic as well as English, and it leaves background noise alone.

The health check opens a Live session and closes it again. A key that works for text can still be out
of Live quota, and then a call would connect and stay silent; the check finds that before a call does.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

import numpy as np

from .roman import romanize

logger = logging.getLogger("talkfront.gemini")

# Best first. Each model has its own quota (65,000 tokens a minute on Google's free tier, about two busy
# calls), so when one is full the next one takes the call.
MODELS = ("gemini-3.8-live", "gemini-4-live")
# The dashboard's realtime voices, by the closest Gemini voice (same gender, similar character).
VOICES = {
    "marin": "Sulafat",
    "coral": "Aoede",
    "sage": "Vindemiatrix",
    "cedar": "Achird",
    "ash": "Algieba",
    "verse": "Puck",
}
DEFAULT_VOICE = "Sulafat"
# Quota comes and goes within a minute, so a call never relies on an old answer.
CHECK_EVERY_S = 45.0
CHECK_TIMEOUT_S = 6.0
# Quiet after the visitor's words before their turn ends. Shorter cuts people off when they pause to
# think or say a number in groups; longer feels slow.
SILENCE_MS = 650
LIVE_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

# "model": the first one that answered the last check, None when none did.
_health: dict[str, Any] = {"model": None, "checked_at": -1e9, "running": False}


def allowed_for(organization_id: str) -> bool:
    """GEMINI_LIVE_WORKSPACES limits Gemini Live to some workspaces (ids, comma separated; unset = all).
    On Google's free tier it may use what is said to improve its products, which is fine for our own demo
    but not for customers' visitors."""
    chosen = [w.strip() for w in os.environ.get("GEMINI_LIVE_WORKSPACES", "").split(",") if w.strip()]
    return not chosen or organization_id in chosen


def models() -> tuple[str, ...]:
    chosen = tuple(m.strip() for m in os.environ.get("GEMINI_LIVE_MODELS", "").split(",") if m.strip())
    return chosen or MODELS


def voice_for(realtime_voice: str) -> str:
    return VOICES.get(realtime_voice, DEFAULT_VOICE)


class SpeechMeter:
    """Tells from loudness alone whether the visitor is making themselves heard right now. Gemini keeps
    what it hears to itself until it answers, and someone in the middle of a long story must not be asked
    "are you still there?"."""

    MIN_RMS = 350.0
    OVER_FLOOR = 4.0
    HOLD_S = 0.3

    def __init__(self) -> None:
        self._floor = 100.0
        self._loud_s = 0.0

    def hear(self, frame: Any) -> bool:
        """One frame of the visitor's audio. True once they have been loud for HOLD_S."""
        pcm = np.frombuffer(frame.data, dtype=np.int16).astype(np.float32)
        if not len(pcm):
            return False
        rms = float(np.sqrt(np.mean(pcm * pcm)))
        # The room's own noise: falls quickly to a quieter level, rises slowly (speech must not count as noise).
        self._floor += (rms - self._floor) * (0.3 if rms < self._floor else 0.002)
        seconds = frame.samples_per_channel / frame.sample_rate
        if rms > max(self.MIN_RMS, self._floor * self.OVER_FLOOR):
            self._loud_s = min(self._loud_s + seconds, 1.0)
        else:
            self._loud_s = max(self._loud_s - seconds * 0.5, 0.0)
        return self._loud_s >= self.HOLD_S


class EchoGate:
    """Keeps the agent from hearing itself. Gemini stops talking when it hears speech, and on a phone or
    laptop speaker that is often its own voice coming back. While the agent talks, and a moment after,
    the microphone is passed on as silence until something is clearly louder than that echo: a person
    talking over it. Their first words are kept and passed on with the rest."""

    # Echo keeps arriving this long after the agent has finished (network and playback buffers).
    TAIL_S = 0.8
    WINDOW_S = 0.1
    # How far over the echo's usual level a voice must be, and for how long. The echo's own loudest
    # syllables reach about four times that level, but only for a moment.
    OVER_ECHO = 4.5
    SUSTAIN_S = 0.2
    # Never quieter than this (0 to 1 scale). Until the echo's level is known (a second and a half into
    # the greeting), only a voice close to the microphone.
    MIN_RMS = 0.03
    MIN_RMS_UNKNOWN = 0.055
    LEARN_WINDOWS = 15
    # The level follows the last six seconds of the agent's speech: someone may take their headphones off.
    LEARN_FROM = 60
    # Kept from before the voice was recognised, so its first word isn't lost.
    PREROLL_S = 0.5
    # A pause this long closes the gate again.
    HOLD_S = 0.7

    def __init__(self) -> None:
        self._speaking = False
        self._stopped_at = -1e9
        self._levels: collections.deque[float] = collections.deque(maxlen=self.LEARN_FROM)
        self._window: list[np.ndarray] = []
        self._window_s = 0.0
        self._loud_s = 0.0
        self._quiet_s = 0.0
        self._kept: collections.deque[tuple[np.ndarray, float]] = collections.deque()
        self._kept_s = 0.0
        self.open = False

    def set_speaking(self, speaking: bool, now: float) -> None:
        if self._speaking and not speaking:
            self._stopped_at = now
        self._speaking = speaking

    def echo_removed(self) -> None:
        """The echo canceller has found the echo and takes it out from now on: what was learned about
        its level no longer holds, and a normal voice is enough to be heard over the agent."""
        self._levels.clear()
        self._levels.extend([0.0] * self.LEARN_WINDOWS)

    def threshold(self) -> float:
        if len(self._levels) < self.LEARN_WINDOWS:
            return self.MIN_RMS_UNKNOWN
        return max(self.MIN_RMS, float(np.percentile(np.fromiter(self._levels, float), 75)) * self.OVER_ECHO)

    def process(self, pcm: np.ndarray, rate: int, now: float) -> list[np.ndarray]:
        """One frame of the microphone (int16). Returns the frames to pass on in its place."""
        guarded = self._speaking or now - self._stopped_at < self.TAIL_S
        if not guarded:
            # Someone who began while the agent was finishing keeps their first words.
            passed = [p for p, _ in self._kept] if self._loud_s > 0 else []
            self._reset()
            return [*passed, pcm]
        seconds = len(pcm) / rate
        self._window.append(pcm)
        self._window_s += seconds
        if self._window_s >= self.WINDOW_S:
            self._measure()
        if self.open:
            if not self._kept:
                return [pcm]
            passed = [p for p, _ in self._kept] + [pcm]
            self._kept.clear()
            self._kept_s = 0.0
            return passed
        self._kept.append((pcm, seconds))
        self._kept_s += seconds
        while self._kept_s > self.PREROLL_S:
            self._kept_s -= self._kept.popleft()[1]
        return [np.zeros_like(pcm)]

    def _measure(self) -> None:
        samples = np.concatenate(self._window).astype(np.float64) / 32768.0
        rms = float(np.sqrt(np.mean(samples * samples)))
        seconds, self._window, self._window_s = self._window_s, [], 0.0
        loud = rms > self.threshold()
        if self._speaking:
            # Every window counts, loud ones too: a level learned from the gaps between words would call
            # all of the echo loud. Someone talking over the agent fills too few windows to move it.
            self._levels.append(rms)
        if loud:
            self._loud_s += seconds
            self._quiet_s = 0.0
        else:
            self._quiet_s += seconds
            if self._quiet_s > 0.15:
                self._loud_s = 0.0
        if self._loud_s >= self.SUSTAIN_S - 1e-6:
            self.open = True
        elif self.open and self._quiet_s >= self.HOLD_S:
            self.open = False

    def _reset(self) -> None:
        self._window, self._window_s, self._loud_s, self._quiet_s = [], 0.0, 0.0, 0.0
        self._kept.clear()
        self._kept_s = 0.0
        self.open = False


def gated_input(source: Any, gate: EchoGate, echo_is_removed: Callable[[], bool]) -> Any:
    """The visitor's microphone with an EchoGate in it, as a LiveKit audio input."""
    from livekit import rtc
    from livekit.agents.voice import io

    class GatedInput(io.AudioInput):
        def __init__(self) -> None:
            super().__init__(label="EchoGate", source=source)
            self._ready: collections.deque[rtc.AudioFrame] = collections.deque()
            self._removed = False

        async def __anext__(self) -> rtc.AudioFrame:
            if not self._ready:
                frame = await super().__anext__()
                removed = echo_is_removed()
                if removed and not self._removed:
                    gate.echo_removed()
                self._removed = removed
                pcm = np.frombuffer(frame.data, dtype=np.int16)
                if frame.num_channels > 1:
                    pcm = pcm[:: frame.num_channels]
                for p in gate.process(pcm, frame.sample_rate, time.monotonic()):
                    self._ready.append(rtc.AudioFrame(p.tobytes(), frame.sample_rate, 1, len(p)))
            return self._ready.popleft()

    return GatedInput()


def preload() -> None:
    """Loads Google's libraries while the process waits: they take over a second, which a call would feel."""
    from google.genai import types  # noqa: F401
    from livekit.plugins import google  # noqa: F401


def writes_hindi(language: str) -> bool:
    """Whether captions may be in Hindi script: only for agents set to speak Hindi."""
    return language.split("-")[0].lower() == "hi"


def romanize_transcripts(session: Any) -> None:
    """The visitor's words, as the model wrote them down, without Hindi script (see roman.py): on their
    screen, in the saved conversation and in the model's own history."""
    emit = session.emit

    def without_hindi(event: str, *args: Any) -> None:
        if event == "input_audio_transcription_completed" and args and getattr(args[0], "transcript", None):
            args[0].transcript = romanize(args[0].transcript)
        emit(event, *args)

    session.emit = without_hindi


def note(text: str) -> str:
    """A line for the model that the visitor did not say, in the form it follows instead of reading out."""
    return f"[System message, not the visitor speaking] {text}"


def send_notes_as_system(session: Any) -> None:
    """The plugin sends the instructions of a reply as words the model itself has just said. Gemini then
    carries on from them: asked to check in on a quiet visitor, it read parts of the note out loud in most
    tries. Sent as a marked message from the visitor's side, it says the line and nothing else."""
    generate_reply, send = session.generate_reply, session._send_client_event
    asking = False

    def send_event(event: Any) -> None:
        if asking:
            for turn in getattr(event, "turns", None) or ():
                if turn.role == "model":
                    turn.role = "user"
                    turn.parts[0].text = note(turn.parts[0].text)
        send(event)

    def ask(**kwargs: Any) -> Any:
        nonlocal asking
        asking = True  # generate_reply sends before it returns, so nothing else can be sent in between
        try:
            return generate_reply(**kwargs)
        finally:
            asking = False

    session._send_client_event = send_event
    session.generate_reply = ask


def build_model(voice: str, vocabulary: Sequence[str] = ()):  # type: ignore[no-untyped-def]
    from google.genai import types
    from livekit.plugins import google
    from livekit.plugins.google.realtime import realtime_api

    # The plugin adds a "." from the visitor to ask for a reply, except for models it knows to answer
    # without one. Gemini 4 does too, and would answer the dot.
    if "4-live" not in realtime_api.MODELS_WITHOUT_REPLY_PLACEHOLDER:
        realtime_api.MODELS_WITHOUT_REPLY_PLACEHOLDER += ("4-live",)
        realtime_api.MODELS_DEFAULT_NON_BLOCKING += ("4-live",)
    return google.realtime.RealtimeModel(
        model=_health["model"] or models()[0],
        api_key=os.environ["GEMINI_API_KEY"],
        voice=voice_for(voice),
        api_version="v1beta",
        # The business's own names ("Halochime" was written down as "Hello China").
        input_audio_transcription=types.AudioTranscriptionConfig(custom_vocabulary=list(vocabulary) or None),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                # Low start sensitivity: a cough, a keyboard or a TV in the room is not the visitor
                # talking, and must not cut the agent off.
                start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
                end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                prefix_padding_ms=200,
                silence_duration_ms=int(os.environ.get("GEMINI_SILENCE_MS") or SILENCE_MS),
            ),
        ),
    )


def _probe(model: str) -> bool:
    from websockets.sync.client import connect

    try:
        with connect(
            LIVE_URL,
            additional_headers={"x-goog-api-key": os.environ.get("GEMINI_API_KEY", "")},
            open_timeout=CHECK_TIMEOUT_S,
            close_timeout=1,
        ) as ws:
            setup = {"model": f"models/{model}", "generationConfig": {"responseModalities": ["AUDIO"]}}
            ws.send(json.dumps({"setup": setup}))
            return "setupComplete" in json.loads(ws.recv(timeout=CHECK_TIMEOUT_S))
    except Exception as e:  # refused (quota, key) or network trouble: try again next time
        logger.warning("%s check failed (%s): %s", model, type(e).__name__, str(e)[:120])
        return False


def refresh_health() -> None:
    """Checks now (about a second). Safe to call from any thread."""
    if not os.environ.get("GEMINI_API_KEY") or _health["running"]:
        return
    _health["running"] = True
    try:
        _health["model"] = next((m for m in models() if _probe(m)), None)
        _health["checked_at"] = time.monotonic()
    finally:
        _health["running"] = False


def healthy() -> bool:
    """Whether a call can use Gemini Live now. A stale answer is checked again first."""
    if not os.environ.get("GEMINI_API_KEY"):
        return False
    if time.monotonic() - float(_health["checked_at"]) > CHECK_EVERY_S:
        refresh_health()
    return _health["model"] is not None


def mark_failed() -> None:
    """A call just failed on Gemini Live: check again before the next one."""
    _health.update(model=None, checked_at=-1e9)
