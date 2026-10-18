// The chat's error wording never claims a sign-in problem from an error's text:
// a model provider's "403 ... used all available credits" is the AI service's
// problem. Run: node scripts/test-plain-errors.js
const assert = require('assert');
const P = require('../renderer/plain-words.js');

const credits = "Error code: 403 - {'code': 'permission-denied', 'error': 'Your team 78b6 has either used all available credits or reached its monthly spending limit.'}";
assert.ok(!/sign/i.test(P.friendlyError(credits)), 'provider credits error is not a sign-in error');
assert.ok(/out of credits/i.test(P.friendlyError(credits)), 'provider credits error says out of credits');
assert.ok(!/sign/i.test(P.friendlyError("Error code: 403 - {'error': 'forbidden'}")), 'a bare 403 in text is not a sign-in error');
assert.ok(!/sign/i.test(P.friendlyError('Error code: 401 - invalid api key')), 'a provider 401 is not a sign-in error');
assert.strictEqual(P.friendlyError('Your sign-in expired. Please sign in again.'), 'Your sign-in expired. Please sign in again.');
const labelled = "aanya couldn't get an answer: Grok (xAI) is out of credits or over its spending limit.";
assert.strictEqual(P.friendlyError(labelled), labelled, "the server's labelled sentence passes through");
console.log('plain errors: 6 passed');
