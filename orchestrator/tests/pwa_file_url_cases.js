// Hermetic Node checks for PWA attachment reload-persistence: after the PWA
// is reopened, a previously-sent image/PDF attachment must render from a
// stable, directly-loadable server URL (token in query, same as the
// WebSocket) — never a blob: URL, which dies or renders unreliably after a
// reload / iOS suspend-and-restore.
//
// No browser, no network: exercises the pure fileUrlWithToken helper from
// lib-cjs and asserts the Message render path in source uses it.
'use strict';

const path = require('path');
const fs = require('fs');

const LIB_PATH = path.join(__dirname, '../../web/lib-cjs');
const WEB = path.join(__dirname, '../../web');

const ui = require(LIB_PATH).AanyaPwaUI;
const files = require(path.join(LIB_PATH, 'files.js'));
const messageSrc = fs.readFileSync(path.join(WEB, 'src/components/Message.tsx'), 'utf8');
const filesSrc = fs.readFileSync(path.join(WEB, 'src/lib/files.ts'), 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

console.log('# fileUrlWithToken helper');
check(typeof ui.fileUrlWithToken === 'function', 'fileUrlWithToken exported on AanyaPwaUI');
check(typeof files.fileUrlWithToken === 'function', 'fileUrlWithToken exported from files.js');

console.log('# stable URL shape (no blob:, token in query)');
{
  const url = files.fileUrlWithToken('0ce2c19060ea4d4b8623fb156608657a', 'tok_abc');
  check(url === '/files/0ce2c19060ea4d4b8623fb156608657a?token=tok_abc', 'URL = /files/<id>?token=<token>');
  check(!url.startsWith('blob:'), 'never a blob: URL');
  check(url.indexOf('Authorization') === -1, 'no header-based auth needed');
}

console.log('# id / token edge cases');
check(files.fileUrlWithToken('', 'tok') === '', 'empty id -> empty URL');
check(files.fileUrlWithToken(null, 'tok') === '', 'null id -> empty URL');
check(files.fileUrlWithToken('abc', '') === '', 'empty token -> empty URL (caller falls back to icon)');
check(files.fileUrlWithToken('abc', '   ') === '', 'whitespace token -> empty URL');
{
  const url = files.fileUrlWithToken('a b/c', 'tok=1&x 2');
  check(url === '/files/a%20b%2Fc?token=tok%3D1%26x%202', 'both id and token are URI-encoded');
}

console.log('# Message.tsx renders from the stable URL (reload path)');
check(messageSrc.includes('fileUrlWithToken'), 'Message.tsx uses fileUrlWithToken');
check(!messageSrc.includes('fetchFileBlobUrl'), 'Message.tsx no longer renders via blob fetch');
check(messageSrc.includes('?token=') || messageSrc.includes('fileUrlWithToken('), 'render URL carries the token pattern');
check(messageSrc.includes('onError'), 'img load failures fall back gracefully');

console.log('# files.ts keeps the helper');
check(filesSrc.includes('export function fileUrlWithToken'), 'files.ts exports fileUrlWithToken');

if (failed > 0) {
  console.error(`\n${failed} file-url check(s) FAILED`);
  process.exit(1);
}
console.log('\nall attachment reload-url checks passed');
