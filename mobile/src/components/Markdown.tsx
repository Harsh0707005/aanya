import * as WebBrowser from 'expo-web-browser';
import { memo, useMemo, type ReactNode } from 'react';
import { Platform, ScrollView, Text, View, type GestureResponderEvent } from 'react-native';
import { useTheme, radius, space } from '@/theme';

// The light markdown aanya's replies use: paragraphs, short headings, lists,
// bold / italic / code, links, fenced code and small tables. Anything else is
// shown as written.
const mono = Platform.select({ ios: 'Menlo', default: 'monospace' });

function openLink(url: string) {
  WebBrowser.openBrowserAsync(url, { presentationStyle: WebBrowser.WebBrowserPresentationStyle.PAGE_SHEET }).catch(() => {});
}

// A bare address is shown as its site name; the full address is still what opens.
function shortLink(url: string) {
  const m = /^https?:\/\/(?:www\.)?([^/?#]+)(.*)$/.exec(url);
  if (!m) return url;
  return m[2] && m[2] !== '/' ? `${m[1]} ↗` : m[1];
}

function inline(text: string, t: ReturnType<typeof useTheme>, key: string): ReactNode[] {
  const out: ReactNode[] = [];
  const re = /(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\([^)\s]+\)|\*[^*\s][^*]*\*|(?<![\w])_[^_\s][^_]*_(?![\w])|https?:\/\/[^\s)]+)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  let i = 0;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const tok = m[0];
    const k = `${key}-${i++}`;
    if (tok.startsWith('**')) out.push(<Text key={k} style={{ fontWeight: '600' }}>{inline(tok.slice(2, -2), t, k)}</Text>);
    else if (tok.startsWith('`'))
      out.push(
        <Text key={k} style={{ fontFamily: mono, fontSize: 15, backgroundColor: t.sunken }}>
          {tok.slice(1, -1)}
        </Text>,
      );
    else if (tok.startsWith('[')) {
      const mm = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(tok)!;
      out.push(
        <Text key={k} style={{ color: t.ember }} onPress={() => openLink(mm[2])}>
          {mm[1]}
        </Text>,
      );
    } else if (tok.startsWith('http'))
      out.push(
        <Text key={k} style={{ color: t.ember }} onPress={() => openLink(tok)}>
          {shortLink(tok)}
        </Text>,
      );
    else out.push(<Text key={k} style={{ fontStyle: 'italic' }}>{tok.slice(1, -1)}</Text>);
    last = m.index + tok.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

type Block =
  | { k: 'p'; text: string }
  | { k: 'h'; text: string }
  | { k: 'li'; text: string; mark: string }
  | { k: 'code'; text: string }
  | { k: 'table'; rows: string[][] };

function parse(src: string): Block[] {
  const blocks: Block[] = [];
  const lines = src.replace(/\r/g, '').split('\n');
  let para: string[] = [];
  const flush = () => {
    if (para.length) blocks.push({ k: 'p', text: para.join(' ') });
    para = [];
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^```/.test(line)) {
      flush();
      const code: string[] = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i])) code.push(lines[i++]);
      blocks.push({ k: 'code', text: code.join('\n') });
    } else if (/^\s*\|.*\|\s*$/.test(line)) {
      flush();
      const rows: string[][] = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
        if (!/^\s*\|[\s:|-]+\|\s*$/.test(lines[i])) rows.push(lines[i].trim().slice(1, -1).split('|').map((c) => c.trim()));
        i++;
      }
      i--;
      blocks.push({ k: 'table', rows });
    } else if (/^#{1,6}\s+/.test(line)) {
      flush();
      blocks.push({ k: 'h', text: line.replace(/^#{1,6}\s+/, '') });
    } else if (/^\s*([-*•]|\d+[.)])\s+/.test(line)) {
      flush();
      const m = /^\s*([-*•]|\d+[.)])\s+(.*)$/.exec(line)!;
      blocks.push({ k: 'li', mark: /\d/.test(m[1]) ? m[1].replace(')', '.') : '•', text: m[2] });
    } else if (!line.trim()) flush();
    else para.push(line.trim());
  }
  flush();
  return blocks;
}

// `onHold` is attached to the text itself, not to a wrapper around the whole
// reply: a wrapper takes the touch and a table or code block inside it can no
// longer be swiped sideways.
export const Markdown = memo(function Markdown({ text, color, onHold }: { text: string; color?: string; onHold?: (e: GestureResponderEvent) => void }) {
  const t = useTheme();
  const base = { fontSize: 17, lineHeight: 25, letterSpacing: -0.2, color: color ?? t.ink };
  const blocks = useMemo(() => parse(text), [text]);
  return (
    <View style={{ gap: 10 }}>
      {blocks.map((b, i) => {
        const key = `b${i}`;
        if (b.k === 'p') return <Text key={key} onLongPress={onHold} style={base}>{inline(b.text, t, key)}</Text>;
        if (b.k === 'h') return <Text key={key} onLongPress={onHold} style={[base, { fontWeight: '600', marginTop: 4 }]}>{inline(b.text, t, key)}</Text>;
        if (b.k === 'li')
          return (
            <View key={key} style={{ flexDirection: 'row', gap: 10, marginTop: -4 }}>
              <Text style={[base, { color: t.ink3, minWidth: 14, fontVariant: ['tabular-nums'] }]}>{b.mark}</Text>
              <Text onLongPress={onHold} style={[base, { flex: 1 }]}>{inline(b.text, t, key)}</Text>
            </View>
          );
        if (b.k === 'code')
          return (
            <ScrollView key={key} horizontal showsHorizontalScrollIndicator={false} style={{ backgroundColor: t.sunken, borderRadius: radius.sm }} contentContainerStyle={{ padding: space.md }}>
              <Text onLongPress={onHold} style={{ fontFamily: mono, fontSize: 14, lineHeight: 20, color: t.ink }}>{b.text}</Text>
            </ScrollView>
          );
        return (
          <ScrollView key={key} horizontal showsHorizontalScrollIndicator={false}>
            <View style={{ borderRadius: radius.sm, borderWidth: 1, borderColor: t.line, overflow: 'hidden' }}>
              {b.rows.map((r, ri) => (
                <View key={ri} style={{ flexDirection: 'row', backgroundColor: ri === 0 ? t.sunken : 'transparent', borderTopWidth: ri ? 1 : 0, borderColor: t.line }}>
                  {r.map((c, ci) => (
                    <Text key={ci} onLongPress={onHold} style={{ width: 132, padding: 10, fontSize: 14, lineHeight: 19, color: t.ink, fontWeight: ri === 0 ? '600' : '400' }}>
                      {inline(c, t, `${key}-${ri}-${ci}`)}
                    </Text>
                  ))}
                </View>
              ))}
            </View>
          </ScrollView>
        );
      })}
    </View>
  );
});
