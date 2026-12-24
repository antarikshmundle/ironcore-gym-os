/**
 * Self-test for src/lib/sse.ts:   npm run test:sse
 *
 * Feeds the parser the same stream split at every possible position (so
 * every field, CRLF and multi-byte boundary lands on a chunk edge at least
 * once) and checks the result is always identical.
 */
import { SSEParser, type SSEMessage } from "../src/lib/sse.ts";

let failures = 0;
function check(name: string, cond: boolean, detail?: unknown): void {
  if (cond) return;
  failures++;
  console.error(`FAIL ${name}`, detail ?? "");
}

function parse(chunks: string[]): { messages: SSEMessage[]; comments: string[]; parser: SSEParser } {
  const messages: SSEMessage[] = [];
  const comments: string[] = [];
  const parser = new SSEParser((m) => messages.push(m), (c) => comments.push(c));
  for (const c of chunks) parser.push(c);
  return { messages, comments, parser };
}

const stream =
  "retry: 3000\n\n" +
  'event: hello\ndata: {"boot":"ab12","resync":false}\n\n' +
  ": keep-alive 1766480000\r\n\r\n" +
  'id: ab12-1\r\nevent: checkin\r\ndata: {"member_name":"Zoë Ålund 💪"}\r\n\r\n' +
  'event: stats\rdata: {"a":1}\r\r' +                    // bare CR line endings; no id: keeps ab12-1
  "data: line one\ndata:line two\n\n" +                  // default event type, multi-line data, no space
  "id: ab12-2\nevent: ignored-without-data\n\n" +        // updates the id but dispatches nothing
  "event: occupancy\ndata: {\"occupancy\":3}\nunknown: x\n\n";

const expected = [
  { event: "hello", data: '{"boot":"ab12","resync":false}', lastEventId: "" },
  { event: "checkin", data: '{"member_name":"Zoë Ålund 💪"}', lastEventId: "ab12-1" },
  { event: "stats", data: '{"a":1}', lastEventId: "ab12-1" },
  { event: "message", data: "line one\nline two", lastEventId: "ab12-1" },
  { event: "occupancy", data: '{"occupancy":3}', lastEventId: "ab12-2" },
];

const whole = parse([stream]);
check("whole: messages", JSON.stringify(whole.messages) === JSON.stringify(expected), whole.messages);
check("whole: comment", whole.comments.length === 1 && whole.comments[0] === "keep-alive 1766480000", whole.comments);
check("whole: retry", whole.parser.retry === 3000);
check("whole: last id", whole.parser.lastEventId === "ab12-2");

// Every two-way split, then one character at a time.
const chars = Array.from(stream); // code points, so emoji are not cut in half (the TextDecoder handles bytes)
for (let i = 1; i < chars.length; i++) {
  const r = parse([chars.slice(0, i).join(""), chars.slice(i).join("")]);
  if (JSON.stringify(r.messages) !== JSON.stringify(expected)) {
    check(`split at ${i}`, false, r.messages);
    break;
  }
}
const one = parse(chars);
check("char by char", JSON.stringify(one.messages) === JSON.stringify(expected), one.messages);

// A trailing message without the final blank line is not dispatched (the stream was cut).
const cut = parse(['event: x\ndata: {"partial":true}\n']);
check("unterminated message is held back", cut.messages.length === 0);

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log(`sse self-test: OK (${expected.length} messages, ${chars.length - 1} split points, char-by-char)`);
