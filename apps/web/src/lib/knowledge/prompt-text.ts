import "server-only";
import { and, asc, eq, isNull, or } from "drizzle-orm";
import { db } from "@/db";
import { knowledgeChunks, knowledgeSources } from "@/db/schema";
import { joinChunks, LIVE_KNOWLEDGE_MAX_CHARS } from "./join-chunks";

/**
 * The agent's whole knowledge base as text for a realtime voice's prompt, so it answers at once instead
 * of searching first. null = too long for that (then the agent searches, as before).
 */
export async function knowledgeForPrompt(organizationId: string, agentId: string): Promise<string | null> {
  const rows = await db
    .select({ sourceId: knowledgeChunks.sourceId, content: knowledgeChunks.content })
    .from(knowledgeChunks)
    .innerJoin(knowledgeSources, eq(knowledgeSources.id, knowledgeChunks.sourceId))
    .where(
      and(
        eq(knowledgeChunks.organizationId, organizationId),
        eq(knowledgeSources.organizationId, organizationId),
        eq(knowledgeSources.status, "ready"),
        or(isNull(knowledgeSources.agentId), eq(knowledgeSources.agentId, agentId)),
      ),
    )
    .orderBy(asc(knowledgeSources.createdAt), asc(knowledgeSources.id), asc(knowledgeChunks.position))
    // A chunk is a few hundred characters: this many never fit anyway.
    .limit(400);
  if (rows.length === 400) return null;
  const text = joinChunks(rows);
  return text.length <= LIVE_KNOWLEDGE_MAX_CHARS ? text : null;
}
