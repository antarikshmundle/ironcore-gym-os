/**
 * A Server-Sent Events parser, following the WHATWG "event stream
 * interpretation" rules. It exists because the browser's EventSource cannot
 * send an Authorization header: we read the stream with fetch() instead and
 * feed the text in here.
 *
 *   - lines end in \n, \r\n or \r (a \r at the end of a chunk may be the
 *     first half of \r\n, so it waits for the next chunk)
 *   - "field: value" (one optional space after the colon); ":" starts a comment
 *   - data lines accumulate and are joined with \n
 *   - a blank line dispatches the message; with no data, nothing is dispatched
 *   - the id persists: a message without an id keeps the previous one, which
 *     is what we send back as Last-Event-ID when reconnecting
 */

export interface SSEMessage {
  event: string;
  data: string;
  /** The last event id after this message (it may come from an earlier message). */
  lastEventId: string;
}

export class SSEParser {
  lastEventId = "";
  /** Reconnection time the server asked for (retry: field), in ms. */
  retry: number | null = null;

  private buffer = "";
  private data: string[] = [];
  private event = "";
  private idBuffer = "";
  private readonly onMessage: (m: SSEMessage) => void;
  private readonly onComment?: (text: string) => void;

  constructor(onMessage: (m: SSEMessage) => void, onComment?: (text: string) => void) {
    this.onMessage = onMessage;
    this.onComment = onComment;
  }

  /** Feed the next decoded chunk of the stream. */
  push(chunk: string): void {
    this.buffer += chunk;
    let start = 0;
    for (let i = 0; i < this.buffer.length; i++) {
      const c = this.buffer[i];
      if (c !== "\n" && c !== "\r") continue;
      if (c === "\r" && i === this.buffer.length - 1) break; // maybe \r\n split across chunks
      this.line(this.buffer.slice(start, i));
      if (c === "\r" && this.buffer[i + 1] === "\n") i++;
      start = i + 1;
    }
    this.buffer = this.buffer.slice(start);
  }

  private line(line: string): void {
    if (line === "") return this.dispatch();
    if (line.startsWith(":")) return this.onComment?.(line.slice(1).trimStart());
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    switch (field) {
      case "data":
        this.data.push(value);
        break;
      case "event":
        this.event = value;
        break;
      case "id":
        if (!value.includes("\0")) this.idBuffer = value;
        break;
      case "retry":
        if (/^\d+$/.test(value)) this.retry = Number(value);
        break;
      // unknown fields are ignored, as the spec requires
    }
  }

  private dispatch(): void {
    this.lastEventId = this.idBuffer;
    if (this.data.length === 0) {
      this.event = "";
      return;
    }
    const message = { event: this.event || "message", data: this.data.join("\n"), lastEventId: this.lastEventId };
    this.data = [];
    this.event = "";
    this.onMessage(message);
  }
}
