// Pure, testable conversation-list helpers: relative time, list-item HTML,
// the pager's "should fetch the next page" scroll heuristic, and a pure
// page-merge reducer usable both by React state updates and by the
// hermetic Node test suite (see web/lib-cjs/convo.js).

import { escapeHtml } from './markdown';
import type { Conversation } from './types';

export const CONVO_PAGE_SIZE = 30;

const PLACEHOLDER_TITLE = 'New conversation';
const MEDIA_TITLE = '📎 Attachment';
const ATTACHED_FILES_PLACEHOLDER = '(attached files)';
const TITLE_LIMIT = 40;

/** Compact list title from the first message text (mirrors server helper). */
export function titleFromFirstText(text: string): string {
  const raw = text || '';
  const collapsed = raw.trim().replace(/\s+/g, ' ');
  if (!collapsed) return PLACEHOLDER_TITLE;
  if (collapsed === ATTACHED_FILES_PLACEHOLDER) return MEDIA_TITLE;

  // Strip leading [Attached File: …] fenced blocks (same shape as
  // attachments.display_query / the Python title_from_first_message_text).
  let remaining = raw;
  const blockRe = /^\[Attached File: [^\]]+\]\n(`{3,})\n[\s\S]*?\n\1(?:\n+|$)/;
  while (true) {
    const m = remaining.match(blockRe);
    if (!m) break;
    remaining = remaining.slice(m[0].length);
  }
  remaining = remaining.trim().replace(/\s+/g, ' ');
  if (!remaining || remaining === ATTACHED_FILES_PLACEHOLDER) return MEDIA_TITLE;

  if (remaining.length <= TITLE_LIMIT) return remaining;
  const window = remaining.slice(0, TITLE_LIMIT);
  const space = window.lastIndexOf(' ');
  const cut = space > 0 ? window.slice(0, space) : remaining.slice(0, TITLE_LIMIT - 1);
  return cut.replace(/\s+$/, '') + '…';
}

export function relTime(iso: string | null | undefined): string {
  if (!iso) return '';
  const d = new Date(iso);
  const mins = Math.round((Date.now() - d.getTime()) / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

export function convoItemHTML(r: Partial<Conversation> | null | undefined, activeId?: string | number | null): string {
  const count = r && r.message_count != null ? r.message_count : 0;
  const active = !!(r && activeId != null && r.id === activeId);
  return `<button type="button" class="convo-item${active ? ' active' : ''}">
      <div class="ci-title">${escapeHtml((r && r.title) || 'Untitled')}</div>
      <div class="ci-meta">${count} msg${count === 1 ? '' : 's'} \u00b7 ${relTime(r && r.updated_at)}</div>
    </button>`;
}

// ~threshold px from the bottom of the scrollable list.
export function shouldLoadMore(
  scrollHeight: number,
  scrollTop: number,
  clientHeight: number,
  threshold = 100,
): boolean {
  return scrollHeight - scrollTop - clientHeight <= threshold;
}

export interface MergeConvoPageInput {
  existingIds: Iterable<string | number>;
  rows: Array<Partial<Conversation> & { id: string | number }>;
  hasMoreFromServer?: boolean | null;
  pageSize?: number;
}

export interface MergeConvoPageResult {
  fresh: Array<Partial<Conversation> & { id: string | number }>;
  nextOffsetDelta: number;
  hasMore: boolean;
  seenIds: Set<string | number>;
}

// Pure pager step: given what's already been shown and a freshly-fetched
// page, returns only the genuinely-new rows plus updated pagination state.
// Never renders a row twice: offset pagination can shift when a
// conversation is created/deleted between pages, and a not-yet-restarted
// server ignores limit/offset entirely and returns the whole list again —
// if a page yields no NEW rows, treat that as "no more".
export function mergeConvoPage({
  existingIds,
  rows,
  hasMoreFromServer,
  pageSize = CONVO_PAGE_SIZE,
}: MergeConvoPageInput): MergeConvoPageResult {
  const seenIds = new Set(existingIds);
  const fresh = rows.filter((r) => !seenIds.has(r.id));
  fresh.forEach((r) => seenIds.add(r.id));
  const hasMore = fresh.length > 0 && (
    typeof hasMoreFromServer === 'boolean' ? hasMoreFromServer : rows.length >= pageSize
  );
  return {
    fresh,
    nextOffsetDelta: rows.length,
    hasMore,
    seenIds,
  };
}
