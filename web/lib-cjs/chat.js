// CommonJS mirror of the chat reducer's background-pending actions so Node
// hermetic tests can exercise them without a bundler. Keep in sync with the
// matching cases in src/lib/chat.ts (background_pending / answer / error /
// add_pending_aanya). Deliberately small — not a full port of chat.ts.

'use strict';

const BACKGROUND_PENDING_TEXT = 'processing in background — this can take a while';
const BACKGROUND_STILL_WAITING_TEXT = 'still processing — check back in a moment';

function emptyThoughts() {
  return { steps: [], startedAt: Date.now(), live: true, taskIds: [], seenActivity: [] };
}

function chatReducer(messages, action) {
  switch (action.type) {
    case 'add_pending_aanya':
      return [...messages, {
        id: action.id, role: 'aanya', text: '', pending: true,
        thoughts: emptyThoughts(), taskStatuses: {},
      }];

    case 'background_pending': {
      const idx = messages.findIndex((m) => m.id === action.id);
      if (idx < 0) return messages;
      const next = messages.slice();
      next[idx] = {
        ...next[idx],
        pending: true,
        background: true,
        text: action.text || BACKGROUND_PENDING_TEXT,
        role: 'aanya',
      };
      return next;
    }

    case 'answer': {
      const idx = messages.findIndex((m) => m.id === action.id);
      if (idx < 0) return messages;
      const msg = messages[idx];
      const next = messages.slice();
      next[idx] = {
        ...msg,
        text: action.text,
        pending: false,
        background: false,
        attachments: action.attachments ?? msg.attachments,
      };
      return next;
    }

    case 'error': {
      const idx = messages.findIndex((m) => m.id === action.id);
      if (idx < 0) return [...messages, { id: action.id, role: 'error', text: action.text }];
      const next = messages.slice();
      next[idx] = {
        ...next[idx],
        role: 'error',
        text: action.text,
        pending: false,
        background: false,
        thoughts: undefined,
      };
      return next;
    }

    default:
      return messages;
  }
}

module.exports = {
  chatReducer,
  BACKGROUND_PENDING_TEXT,
  BACKGROUND_STILL_WAITING_TEXT,
};
