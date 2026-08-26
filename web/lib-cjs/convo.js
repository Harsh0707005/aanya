// CommonJS mirror of src/lib/convo.ts.

'use strict';

const { escapeHtml } = require('./markdown');

const CONVO_PAGE_SIZE = 30;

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
  relTime,
  convoItemHTML,
  shouldLoadMore,
  mergeConvoPage,
};
