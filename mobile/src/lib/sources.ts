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
