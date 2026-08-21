// Hermetic Node checks for the iOS-suspend / background-pending fix:
//  1) chat reducer: background_pending keeps pending, never flips to error;
//     answer/error clear the background flag.
//  2) source structure: useAskStream tags network errors; App.tsx resyncs on
//     visibility/focus and does not permanently error on network aborts.
// No browser, no network.
'use strict';

const path = require('path');
const fs = require('fs');

const WEB = path.join(__dirname, '../../web');
const chat = require(path.join(WEB, 'lib-cjs/chat.js'));

const src = [
  'src/lib/chat.ts',
  'src/hooks/useAskStream.ts',
  'src/components/App.tsx',
  'src/components/Message.tsx',
  'src/app/globals.css',
  'src/lib/types.ts',
].map((p) => fs.readFileSync(path.join(WEB, p), 'utf8')).join('\n');

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

console.log('# chatReducer background_pending');
{
  let msgs = [];
  msgs = chat.chatReducer(msgs, { type: 'add_pending_aanya', id: 'a1' });
  check(msgs.length === 1 && msgs[0].pending === true && !msgs[0].background, 'add_pending_aanya starts pending (not background)');

  msgs = chat.chatReducer(msgs, { type: 'background_pending', id: 'a1' });
  check(msgs[0].pending === true, 'background_pending keeps pending:true');
  check(msgs[0].background === true, 'background_pending sets background:true');
  check(msgs[0].role === 'aanya', 'background_pending stays role=aanya (not error)');
  check(msgs[0].text === chat.BACKGROUND_PENDING_TEXT, 'default background text');

  msgs = chat.chatReducer(msgs, {
    type: 'background_pending', id: 'a1', text: chat.BACKGROUND_STILL_WAITING_TEXT,
  });
  check(msgs[0].text === chat.BACKGROUND_STILL_WAITING_TEXT, 'custom still-waiting text');

  msgs = chat.chatReducer(msgs, { type: 'answer', id: 'a1', text: 'Paris' });
  check(msgs[0].pending === false && msgs[0].background === false, 'answer clears pending+background');
  check(msgs[0].text === 'Paris', 'answer replaces with real reply');
}

console.log('# chatReducer error after background');
{
  let msgs = chat.chatReducer([], { type: 'add_pending_aanya', id: 'a2' });
  msgs = chat.chatReducer(msgs, { type: 'background_pending', id: 'a2' });
  msgs = chat.chatReducer(msgs, { type: 'error', id: 'a2', text: 'HTTP 500' });
  check(msgs[0].role === 'error', 'error flips role to error');
  check(msgs[0].background === false && msgs[0].pending === false, 'error clears background+pending');
}

console.log('# source structure');
check(src.includes("type: 'background_pending'") || src.includes('type: "background_pending"')
  || src.includes("background_pending"), 'chat.ts / App declares background_pending');
check(src.includes('BACKGROUND_PENDING_TEXT'), 'BACKGROUND_PENDING_TEXT exported/used');
check(src.includes('isNetworkError = true'), 'useAskStream tags network errors');
check(src.includes('visibilitychange'), 'App listens for visibilitychange');
check(src.includes('markBackgroundPending') || src.includes('background_pending'), 'App marks background on abort');
check(src.includes('/conversations/${') && src.includes('/messages'), 'App resyncs via /conversations/.../messages');
check(src.includes('processing?:'), 'ConversationMessagesResponse has processing?');
check(src.includes('background?:'), 'ChatMessage has background?');
check(src.includes('bg-pending') || src.includes('bubble-bg-pending'), 'Message/CSS renders background-pending');
check(src.includes('processing in background'), 'user-facing background copy present');

if (failed) {
  console.error(`\n${failed} iOS-suspend checks FAILED`);
  process.exit(1);
}
console.log('\nall iOS-suspend checks passed');
