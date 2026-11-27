'use strict';
// What to call this computer in a sentence: "Mac" on a Mac, "PC" on Windows,
// "computer" anywhere else. The renderer has the same idea in platform.js.
function deviceWord(platform = process.platform) {
  return platform === 'darwin' ? 'Mac' : platform === 'win32' ? 'PC' : 'computer';
}
module.exports = { deviceWord };
