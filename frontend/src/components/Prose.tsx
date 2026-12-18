import { Fragment, type ReactNode } from "react";

/**
 * Agent text as formatted text, not raw markdown: **bold** shows bold, `code` shows as code,
 * "- " and "1. " lines become lists, "# " lines become headings and "> " lines a quote.
 * Built from React elements only (no HTML is injected), so text from the agent can't run as markup.
 * Anything else stays as written.
 */
export function Prose({ text, className }: { text: string; className?: string }) {
  return <div className={`prose ${className ?? ""}`}>{blocks(text)}</div>;
}

type Block =
  | { kind: "p"; lines: string[] }
  | { kind: "h"; text: string }
  | { kind: "quote"; lines: string[] }
  | { kind: "ul" | "ol"; items: { text: string; depth: number; n?: number }[] }
  | { kind: "code"; lines: string[] };

const BULLET = /^(\s*)[-*•]\s+(.*)$/;
const NUMBER = /^(\s*)(\d+)[.)]\s+(.*)$/;
const HEADING = /^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$/;
const QUOTE = /^\s*>\s?(.*)$/;
const FENCE = /^\s*```/;
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;

function parse(text: string): Block[] {
  const out: Block[] = [];
  const last = () => out[out.length - 1];
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (FENCE.test(line)) {
      const code: string[] = [];
      while (++i < lines.length && !FENCE.test(lines[i])) code.push(lines[i]);
      out.push({ kind: "code", lines: code });
      continue;
    }
    if (!line.trim() || RULE.test(line)) {
      out.push({ kind: "p", lines: [] }); // a break: the next line starts a new block
      continue;
    }
    let m: RegExpMatchArray | null;
    if ((m = line.match(HEADING))) {
      out.push({ kind: "h", text: m[1] });
    } else if ((m = line.match(BULLET)) || (m = line.match(NUMBER))) {
      const numbered = m.length === 4;
      const kind = numbered ? "ol" : "ul";
      const item = { depth: Math.min(2, Math.floor(m[1].replace(/\t/g, "  ").length / 2)), text: numbered ? m[3] : m[2],
        n: numbered ? Number(m[2]) : undefined };
      const prev = last();
      if (prev && prev.kind === kind) prev.items.push(item);
      else out.push({ kind, items: [item] });
    } else if ((m = line.match(QUOTE))) {
      const prev = last();
      if (prev && prev.kind === "quote") prev.lines.push(m[1]);
      else out.push({ kind: "quote", lines: [m[1]] });
    } else {
      const prev = last();
      if (prev && (prev.kind === "ul" || prev.kind === "ol") && /^\s+/.test(line)) {
        prev.items[prev.items.length - 1].text += " " + line.trim(); // a wrapped list item
      } else if (prev && prev.kind === "p") prev.lines.push(line);
      else out.push({ kind: "p", lines: [line] });
    }
  }
  return out.filter((b) => !(b.kind === "p" && !b.lines.length));
}

function blocks(text: string): ReactNode[] {
  return parse(text).map((b, i) => {
    switch (b.kind) {
      case "h":
        return <p key={i} className="prose-h">{inline(b.text)}</p>;
      case "quote":
        return <blockquote key={i}>{lines(b.lines)}</blockquote>;
      case "code":
        return <pre key={i} className="mono">{b.lines.join("\n")}</pre>;
      case "ul":
      case "ol": {
        const List = b.kind;
        return (
          <List key={i} start={b.kind === "ol" ? b.items[0].n : undefined}>
            {b.items.map((it, j) => (
              <li key={j} className={it.depth ? `prose-d${it.depth}` : undefined}>{inline(it.text)}</li>
            ))}
          </List>
        );
      }
      default:
        return <p key={i}>{lines(b.lines)}</p>;
    }
  });
}

function lines(ls: string[]): ReactNode[] {
  return ls.map((l, i) => <Fragment key={i}>{i > 0 && <br />}{inline(l)}</Fragment>);
}

// `code`, **bold**, __bold__, *italic*, _italic_ and [text](link) (shown as its text).
const INLINE = /`([^`]+)`|\*\*(.+?)\*\*|__(.+?)__|(?<![\w*])\*(?!\s)([^*]+?)\*(?!\w)|(?<!\w)_(?!\s)([^_]+?)_(?!\w)|\[([^\]]+)\]\([^)\s]+\)/g;

function inline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let at = 0;
  for (const m of text.matchAll(INLINE)) {
    const i = m.index ?? 0;
    if (i > at) out.push(text.slice(at, i));
    const k = out.length;
    if (m[1] != null) out.push(<code key={k}>{m[1]}</code>);
    else if (m[2] != null || m[3] != null) out.push(<strong key={k}>{inline(m[2] ?? m[3])}</strong>);
    else if (m[4] != null || m[5] != null) out.push(<em key={k}>{inline(m[4] ?? m[5])}</em>);
    else out.push(<Fragment key={k}>{inline(m[6])}</Fragment>);
    at = i + m[0].length;
  }
  if (at < text.length) out.push(text.slice(at));
  return out;
}
