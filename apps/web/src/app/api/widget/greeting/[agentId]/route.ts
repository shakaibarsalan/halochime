import { eq } from "drizzle-orm";
import type { NextRequest } from "next/server";
import { db } from "@/db";
import { agents, greetingAudio } from "@/db/schema";
import { rateLimit } from "@/lib/rate-limit";
import { runningTestSnapshots } from "@/lib/versions/server";
import { greetingAudioVersion, makeGreetingAudio, realtimeVoiceName } from "@/lib/widget/greeting-audio";

// The agent's greeting as audio for the widget to preload. ?v= must match the current greeting and voice
// (so nobody can make us generate audio for anything else), and the reply is cached for a year: a new
// greeting or voice gives a new URL. Generated on the first request per version (about 1 to 2 s), then kept
// in the database.
export async function GET(req: NextRequest, { params }: { params: Promise<{ agentId: string }> }) {
  const { agentId } = await params;
  const version = req.nextUrl.searchParams.get("v") ?? "";
  const notFound = () => new Response("Not found", { status: 404, headers: { "Cache-Control": "no-store" } });

  const [agent] = await db.select().from(agents).where(eq(agents.id, agentId)).limit(1);
  if (!agent) return notFound();
  // The agent's own greeting, or (A/B test running) one of the two versions' greetings.
  const matches = (s: { ttsVoice: string; greeting: string }) => {
    const voice = realtimeVoiceName(s.ttsVoice);
    const greeting = s.greeting.trim();
    return voice && greeting && version === greetingAudioVersion(voice, greeting, agent.organizationId) ? { voice, greeting } : null;
  };
  let found = matches(agent);
  if (!found) {
    const tested = await runningTestSnapshots(agent).catch(() => []);
    for (const s of tested) found ??= matches(s);
  }
  if (!found) return notFound();
  const { voice, greeting } = found;

  const saved = await db.select().from(greetingAudio).where(eq(greetingAudio.version, version)).limit(1);
  if (saved[0]) return audioResponse(Buffer.from(saved[0].data, "base64"), saved[0].contentType);

  const ip = req.headers.get("x-forwarded-for")?.split(",")[0]?.trim() || "unknown";
  if (!rateLimit(`greeting-audio:${ip}`, 30, 10 * 60 * 1000).ok) {
    return new Response("Too many requests", { status: 429, headers: { "Cache-Control": "no-store" } });
  }

  const made = await makeGreetingAudio(voice, greeting, agent.organizationId).catch(() => null);
  if (!made) return new Response("Unavailable", { status: 503, headers: { "Cache-Control": "no-store" } });
  await db
    .insert(greetingAudio)
    .values({ version, agentId: agent.id, contentType: made.type, data: made.audio.toString("base64") })
    .onConflictDoNothing()
    .catch((e) => console.error("greeting audio not kept", e));
  return audioResponse(made.audio, made.type);
}

function audioResponse(audio: Buffer, type: string): Response {
  return new Response(new Uint8Array(audio), {
    headers: {
      "Content-Type": type,
      "Cache-Control": "public, max-age=31536000, s-maxage=31536000, immutable",
      "X-Content-Type-Options": "nosniff",
      "Cross-Origin-Resource-Policy": "cross-origin",
    },
  });
}
