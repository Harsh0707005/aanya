export type Source = { url: string; site: string; title: string };

// Every link in a reply, once each, in the order they appear. A markdown link
// keeps its own words as the title; a bare address is titled from its path.
export function sourcesIn(text: string): Source[] {
  const out: Source[] = [];
  const seen = new Set<string>();
  const re = /\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)|(https?:\/\/[^\s)<>\]]+)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) {
    const url = (m[2] || m[3] || '').replace(/[.,;:!?]+$/, '');
    const host = /^https?:\/\/(?:www\.)?([^/?#]+)/.exec(url)?.[1];
    if (!host || seen.has(url)) continue;
    seen.add(url);
    let title = (m[1] || '').trim();
    if (!title || /^https?:/.test(title)) {
      const tail = decodeURIComponent(url.replace(/^https?:\/\/[^/]+/, '').replace(/[?#].*$/, '')).split('/').filter(Boolean).pop() || '';
      title = tail.replace(/[-_+]+/g, ' ').replace(/\.\w{2,5}$/, '').trim() || host;
      if (title !== host) title = title.charAt(0).toUpperCase() + title.slice(1);
    }
    out.push({ url, site: host, title });
  }
  return out;
}

const LINK = /\[[^\]]+\]\(https?:\/\/[^)\s]+\)|https?:\/\/[^\s)<>\]]+/g;

// A reply often ends with its sources: a "Sources:" line, or a last paragraph
// or list that is nothing but links. Those go behind the sources pill, so the
// reply itself ends where the answer ends.
export function splitSources(text: string): { body: string; sources: Source[]; tucked: boolean } {
  const sources = sourcesIn(text);
  if (!sources.length) return { body: text, sources, tucked: false };
  const blocks = text.replace(/\s+$/, '').split(/\n{2,}/);
  let cut = blocks.length;
  while (cut > 1) {
    const block = blocks[cut - 1];
    const labelled = /^\s*(?:#{1,4}\s*)?\**\s*(sources?|references?|links?)\s*:?\**\s*:?/i.test(block);
    const rest = block
      .replace(/^\s*(?:#{1,4}\s*)?\**\s*(sources?|references?|links?)\s*:?\**\s*:?/i, '')
      .replace(LINK, '')
      .replace(/[\s\-*•·,;|.()\d]+/g, '');
    const onlyLinks = LINK.test(block) && rest.length === 0;
    LINK.lastIndex = 0;
    if (onlyLinks || (labelled && rest.length < 40 && /https?:\/\//.test(block))) cut -= 1;
    else if (labelled && cut < blocks.length && !/https?:\/\//.test(block) && block.replace(/[\s*#:]/g, '').length < 12) cut -= 1;
    else break;
  }
  if (cut === blocks.length) return { body: text, sources, tucked: false };
  return { body: blocks.slice(0, cut).join('\n\n'), sources, tucked: true };
}
