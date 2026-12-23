import "server-only";
import { createHash } from "node:crypto";
import { appUrl } from "@/lib/env";

// The greeting as audio, so the widget can play it the moment the visitor taps Talk instead of after
// the call has connected (2 to 5 s of silence). Same model, voice and instructions as the agent's own
// greeting audio (apps/agent/src/talkfront_agent/greeting_cache.py), so it sounds like the rest of the call.
export const GREETING_TTS_MODEL = "gpt-4o-mini-tts";
export const GREETING_TTS_INSTRUCTIONS = "Warm, friendly and natural, like a helpful person answering a call.";

// Voice calls run on Gemini Live when its key is set (the agent's first choice), so the greeting is then
// spoken by the same Gemini voice. Same names and style as apps/agent gemini_live.py and greeting_cache.py.
const GEMINI_TTS_MODEL = "gemini-3.8-flash-tts";
const GEMINI_STYLE = "[warm, relaxed, smiling, like a real person picking up the phone]";
const GEMINI_VOICES: Record<string, string> = {
  marin: "Sulafat",
  coral: "Aoede",
  sage: "Vindemiatrix",
  cedar: "Achird",
  ash: "Algieba",
  verse: "Puck",
};

/** The same rule as the agent's (gemini_live.py): GEMINI_LIVE_WORKSPACES limits it to some workspaces. */
function usesGemini(organizationId: string): boolean {
  if (!process.env.GEMINI_API_KEY) return false;
  const chosen = (process.env.GEMINI_LIVE_WORKSPACES ?? "").split(",").map((w) => w.trim()).filter(Boolean);
  return chosen.length === 0 || chosen.includes(organizationId);
}
const geminiVoice = (voice: string) => GEMINI_VOICES[voice] ?? "Sulafat";

/** "openai:marin" -> "marin". Only realtime voices get a widget greeting. */
export function realtimeVoiceName(ttsVoice: string): string | null {
  return ttsVoice.startsWith("openai:") && ttsVoice.length > 7 ? ttsVoice.slice(7) : null;
}

/** Changes with the greeting text and the voice, so the audio URL (and every cache) changes too. */
export function greetingAudioVersion(voice: string, greeting: string, organizationId: string): string {
  const spokenBy = usesGemini(organizationId)
    ? `${GEMINI_TTS_MODEL}|${geminiVoice(voice)}|${GEMINI_STYLE}`
    : `${GREETING_TTS_MODEL}|${voice}|${GREETING_TTS_INSTRUCTIONS}`;
  return createHash("sha256")
    .update(`${spokenBy}|${greeting}`)
    .digest("hex")
    .slice(0, 16);
}

/** The URL the widget preloads, or null when the agent has no spoken greeting to play. */
export function greetingAudioUrl(agent: {
  id: string;
  organizationId: string;
  ttsVoice: string;
  greeting: string;
  modes: string[];
}): string | null {
  const voice = realtimeVoiceName(agent.ttsVoice);
  const greeting = agent.greeting.trim();
  if (!voice || !greeting || !agent.modes.includes("voice") || !(usesGemini(agent.organizationId) || process.env.OPENAI_API_KEY)) return null;
  return `${appUrl()}/api/widget/greeting/${encodeURIComponent(agent.id)}?v=${greetingAudioVersion(voice, greeting, agent.organizationId)}`;
}

/** Raw 16-bit mono speech with a WAV header, so a browser can play it. */
export function wav(pcm: Buffer, sampleRate = 24_000): Buffer {
  const header = Buffer.alloc(44);
  header.write("RIFF", 0);
  header.writeUInt32LE(36 + pcm.length, 4);
  header.write("WAVEfmt ", 8);
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20);
  header.writeUInt16LE(1, 22);
  header.writeUInt32LE(sampleRate, 24);
  header.writeUInt32LE(sampleRate * 2, 28);
  header.writeUInt16LE(2, 32);
  header.writeUInt16LE(16, 34);
  header.write("data", 36);
  header.writeUInt32LE(pcm.length, 40);
  return Buffer.concat([header, pcm]);
}

type GeminiSpeech = { candidates?: { content?: { parts?: { inlineData?: { data?: string } }[] } }[] };

/** The greeting spoken in the call's voice, or null when it could not be made (the agent then says it). */
export async function makeGreetingAudio(
  voice: string,
  greeting: string,
  organizationId: string,
): Promise<{ audio: Buffer; type: string } | null> {
  if (usesGemini(organizationId)) {
    const res = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${GEMINI_TTS_MODEL}:generateContent`, {
      method: "POST",
      headers: { "x-goog-api-key": process.env.GEMINI_API_KEY!, "Content-Type": "application/json" },
      body: JSON.stringify({
        contents: [{ parts: [{ text: `${GEMINI_STYLE} ${greeting}` }] }],
        generationConfig: {
          responseModalities: ["AUDIO"],
          speechConfig: { voiceConfig: { prebuiltVoiceConfig: { voiceName: geminiVoice(voice) } } },
        },
      }),
    });
    if (!res.ok) {
      console.error("greeting audio failed", res.status);
      return null;
    }
    const parts = ((await res.json()) as GeminiSpeech).candidates?.[0]?.content?.parts ?? [];
    const pcm = Buffer.concat(parts.flatMap((p) => (p.inlineData?.data ? [Buffer.from(p.inlineData.data, "base64")] : [])));
    return pcm.length > 0 ? { audio: wav(pcm), type: "audio/wav" } : null;
  }
  const res = await fetch("https://api.openai.com/v1/audio/speech", {
    method: "POST",
    headers: { Authorization: `Bearer ${process.env.OPENAI_API_KEY}`, "Content-Type": "application/json" },
    body: JSON.stringify({
      model: GREETING_TTS_MODEL,
      voice,
      input: greeting,
      instructions: GREETING_TTS_INSTRUCTIONS,
      response_format: "mp3",
    }),
  });
  if (!res.ok) {
    console.error("greeting audio failed", res.status);
    return null;
  }
  return { audio: Buffer.from(await res.arrayBuffer()), type: "audio/mpeg" };
}
