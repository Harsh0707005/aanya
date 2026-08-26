// CommonJS mirror of src/lib/convo.ts.

'use strict';

const { escapeHtml } = require('./markdown');

const CONVO_PAGE_SIZE = 30;

const PLACEHOLDER_TITLE = 'New conversation';
const MEDIA_TITLE = '📎 Attachment';
const ATTACHED_FILES_PLACEHOLDER = '(attached files)';
const TITLE_LIMIT = 40;

function titleFromFirstText(text) {
  const raw = text || '';
  const collapsed = raw.trim().replace(/\s+/g, ' ');
  if (!collapsed) return PLACEHOLDER_TITLE;
  if (collapsed === ATTACHED_FILES_PLACEHOLDER) return MEDIA_TITLE;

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

function relTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  const mins = Math.round((Date.now() - d.getTime()) / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

function convoItemHTML(r, activeId) {
  const count = r && r.message_count != null ? r.message_count : 0;
  const active = !!(r && activeId != null && r.id === activeId);
  return `<button type="button" class="convo-item${active ? ' active' : ''}">
      <div class="ci-title">${escapeHtml((r && r.title) || 'Untitled')}</div>
      <div class="ci-meta">${count} msg${count === 1 ? '' : 's'} \u00b7 ${relTime(r && r.updated_at)}</div>
    </button>`;
}

function shouldLoadMore(scrollHeight, scrollTop, clientHeight, threshold = 100) {
  return scrollHeight - scrollTop - clientHeight <= threshold;
}

function mergeConvoPage({ existingIds, rows, hasMoreFromServer, pageSize = CONVO_PAGE_SIZE }) {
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

module.exports = {
  CONVO_PAGE_SIZE,
  titleFromFirstText,
  relTime,
  convoItemHTML,
  shouldLoadMore,
  mergeConvoPage,
};
