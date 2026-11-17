/**
 * Small markdown renderer for chat text shown in the admin panel.
 *
 * Builds a React element tree, never an HTML string, so a message a user typed
 * can never inject markup into the admin's page. Covers what aanya's replies
 * actually contain: paragraphs, headings, bullet and numbered lists, fenced
 * code, inline code, bold, italic, links (http/https only), blockquotes,
 * GFM pipe tables and horizontal rules. Anything else is literal text.
 */

import type { ReactNode } from "react";

type Block =
  | { kind: "p"; text: string }
  | { kind: "h"; level: number; text: string }
  | { kind: "ul"; items: string[] }
  | { kind: "ol"; start: number; items: string[] }
  | { kind: "code"; lang: string; code: string }
  | { kind: "quote"; text: string }
  | { kind: "table"; head: string[]; rows: string[][] }
  | { kind: "hr" };

const FENCE = /^\s*(```|~~~)\s*([\w+-]*)\s*$/;
const HEADING = /^(#{1,6})\s+(.*)$/;
const BULLET = /^\s*[-*+]\s+(.*)$/;
const NUMBERED = /^\s*(\d+)[.)]\s+(.*)$/;
const QUOTE = /^\s*>\s?(.*)$/;
const HR = /^\s*([-*_])(\s*\1){2,}\s*$/;
const TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

function splitRow(line: string): string[] {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split(/(?<!\\)\|/).map((c) => c.replace(/\\\|/g, "|").trim());
}

export function parseBlocks(src: string): Block[] {
  const lines = (src || "").replace(/\r\n?/g, "\n").split("\n");
  const out: Block[] = [];
  let i = 0;
  const para: string[] = [];
  const flush = () => {
    if (para.length) {
      out.push({ kind: "p", text: para.join("\n") });
      para.length = 0;
    }
  };
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(FENCE);
    if (fence) {
      flush();
      const close = fence[1];
      const code: string[] = [];
      i++;
      while (i < lines.length && lines[i].trim() !== close) code.push(lines[i++]);
      i++; // closing fence (or EOF)
      out.push({ kind: "code", lang: fence[2] || "", code: code.join("\n") });
      continue;
    }
    if (!line.trim()) {
      flush();
      i++;
      continue;
    }
    if (HR.test(line)) {
      flush();
      out.push({ kind: "hr" });
      i++;
      continue;
    }
    const h = line.match(HEADING);
    if (h) {
      flush();
      out.push({ kind: "h", level: h[1].length, text: h[2].replace(/\s+#+\s*$/, "") });
      i++;
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && TABLE_SEP.test(lines[i + 1])) {
      flush();
      const head = splitRow(line);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) rows.push(splitRow(lines[i++]));
      out.push({ kind: "table", head, rows });
      continue;
    }
    if (BULLET.test(line)) {
      flush();
      const items: string[] = [];
      while (i < lines.length) {
        const m = lines[i].match(BULLET);
        if (m) items.push(m[1]);
        else if (lines[i].trim() && /^\s{2,}/.test(lines[i]) && items.length) items[items.length - 1] += " " + lines[i].trim();
        else break;
        i++;
      }
      out.push({ kind: "ul", items });
      continue;
    }
    const n = line.match(NUMBERED);
    if (n) {
      flush();
      const items: string[] = [];
      const start = parseInt(n[1], 10) || 1;
      while (i < lines.length) {
        const m = lines[i].match(NUMBERED);
        if (m) items.push(m[2]);
        else if (lines[i].trim() && /^\s{2,}/.test(lines[i]) && items.length) items[items.length - 1] += " " + lines[i].trim();
        else break;
        i++;
      }
      out.push({ kind: "ol", start, items });
      continue;
    }
    if (QUOTE.test(line)) {
      flush();
      const q: string[] = [];
      while (i < lines.length && QUOTE.test(lines[i])) q.push((lines[i++].match(QUOTE) as RegExpMatchArray)[1]);
      out.push({ kind: "quote", text: q.join("\n") });
      continue;
    }
    para.push(line);
    i++;
  }
  flush();
  return out;
}

const INLINE = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(__[^_\n]+__)|(\*[^*\n]+\*)|(_[^_\n]+_)|(\[[^\]\n]+\]\((https?:\/\/[^\s)]+)\))|(https?:\/\/[^\s<>)]+)/g;

export function renderInline(text: string, keyBase = "i"): ReactNode[] {
  const nodes: ReactNode[] = [];
  const parts = text.split("\n");
  parts.forEach((part, li) => {
    let last = 0;
    let k = 0;
    for (const m of part.matchAll(INLINE)) {
      const idx = m.index ?? 0;
      if (idx > last) nodes.push(part.slice(last, idx));
      const key = `${keyBase}-${li}-${k++}`;
      const tok = m[0];
      if (m[1]) nodes.push(<code key={key}>{tok.slice(1, -1)}</code>);
      else if (m[2] || m[3]) nodes.push(<strong key={key}>{renderInline(tok.slice(2, -2), key)}</strong>);
      else if (m[4] || m[5]) nodes.push(<em key={key}>{renderInline(tok.slice(1, -1), key)}</em>);
      else if (m[6]) {
        const label = tok.slice(1, tok.indexOf("]("));
        nodes.push(
          <a key={key} href={m[7]} target="_blank" rel="noopener noreferrer">
            {label}
          </a>,
        );
      } else if (m[8]) {
        nodes.push(
          <a key={key} href={tok} target="_blank" rel="noopener noreferrer">
            {tok}
          </a>,
        );
      }
      last = idx + tok.length;
    }
    if (last < part.length) nodes.push(part.slice(last));
    if (li < parts.length - 1) nodes.push(<br key={`${keyBase}-br-${li}`} />);
  });
  return nodes;
}

export function Markdown({ text, className }: { text: string; className?: string }) {
  const blocks = parseBlocks(text);
  return (
    <div className={className ?? "md"}>
      {blocks.map((b, i) => {
        const key = `b${i}`;
        switch (b.kind) {
          case "p":
            return <p key={key}>{renderInline(b.text, key)}</p>;
          case "h": {
            const Tag = (`h${Math.min(6, Math.max(1, b.level))}` as unknown) as "h1";
            return <Tag key={key}>{renderInline(b.text, key)}</Tag>;
          }
          case "ul":
            return (
              <ul key={key}>
                {b.items.map((it, j) => (
                  <li key={`${key}-${j}`}>{renderInline(it, `${key}-${j}`)}</li>
                ))}
              </ul>
            );
          case "ol":
            return (
              <ol key={key} start={b.start}>
                {b.items.map((it, j) => (
                  <li key={`${key}-${j}`}>{renderInline(it, `${key}-${j}`)}</li>
                ))}
              </ol>
            );
          case "code":
            return (
              <pre key={key} data-lang={b.lang || undefined}>
                <code>{b.code}</code>
              </pre>
            );
          case "quote":
            return <blockquote key={key}>{renderInline(b.text, key)}</blockquote>;
          case "hr":
            return <hr key={key} />;
          case "table":
            return (
              <div key={key} className="md-table">
                <table>
                  <thead>
                    <tr>
                      {b.head.map((c, j) => (
                        <th key={`${key}-h${j}`}>{renderInline(c, `${key}-h${j}`)}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {b.rows.map((r, ri) => (
                      <tr key={`${key}-r${ri}`}>
                        {b.head.map((_, j) => (
                          <td key={`${key}-r${ri}c${j}`}>{renderInline(r[j] ?? "", `${key}-r${ri}c${j}`)}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            );
        }
      })}
    </div>
  );
}
