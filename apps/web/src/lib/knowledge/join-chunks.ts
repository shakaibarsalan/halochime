/** About 7,000 tokens: small enough to send with every voice turn, larger than most small businesses need. */
export const LIVE_KNOWLEDGE_MAX_CHARS = 28_000;

/** chunk.ts carries up to this much of a chunk into the next one. */
const MAX_OVERLAP = 140;

/** How many characters at the end of `a` are repeated at the start of `b`. */
function overlap(a: string, b: string): number {
  for (let n = Math.min(MAX_OVERLAP, a.length, b.length); n >= 12; n--) {
    if (a.endsWith(b.slice(0, n))) return n;
  }
  return 0;
}

/** The chunks of each source put back together, without the pieces chunking repeats. */
export function joinChunks(rows: readonly { sourceId: string; content: string }[]): string {
  const sources: string[] = [];
  let last: string | null = null;
  let previous = "";
  for (const row of rows) {
    const content = row.content.trim();
    if (!content) continue;
    if (row.sourceId !== last) sources.push(content);
    else {
      const rest = content.slice(overlap(previous, content)).trim();
      if (rest) sources[sources.length - 1] += `\n\n${rest}`;
    }
    last = row.sourceId;
    previous = content;
  }
  return sources.join("\n\n");
}
