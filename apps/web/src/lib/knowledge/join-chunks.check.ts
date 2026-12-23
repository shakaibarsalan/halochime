// Run: npx tsx src/lib/knowledge/join-chunks.check.ts
import assert from "node:assert/strict";
import { chunkText } from "./chunk";
import { joinChunks } from "./join-chunks";

const paragraphs = Array.from({ length: 12 }, (_, i) => `Topic ${i}. ${`Fact number ${i} about the shop and how it works. `.repeat(6)}`.trim());
const text = paragraphs.join("\n\n");
const joined = joinChunks(chunkText(text).map((content) => ({ sourceId: "a", content })));
// Everything is there once: nothing lost, and the repeated tails are gone.
for (const p of paragraphs) assert.ok(joined.includes(p), p.slice(0, 20));
assert.ok(joined.length <= text.length + 20, `${joined.length} > ${text.length}`);

// Sources stay apart, and a shared ending between two sources is not an overlap.
assert.equal(
  joinChunks([
    { sourceId: "a", content: "We are open every day of the week." },
    { sourceId: "b", content: "every day of the week. Closed on holidays." },
  ]),
  "We are open every day of the week.\n\nevery day of the week. Closed on holidays.",
);
assert.equal(joinChunks([]), "");
console.log("join-chunks checks passed");
