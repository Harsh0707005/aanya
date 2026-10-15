'use strict';
// Pure parts of the question cards (renderer/ask-cards.js).
const assert = require('assert');
const { resolvedLine, answerBody } = require('../renderer/ask-cards.js');

const card = { options: [{ label: 'Work' }, { label: 'Personal' }], multi_select: false };
assert.deepStrictEqual(answerBody(card, ['Work'], ''), { selected: ['Work'], text: '' });
assert.deepStrictEqual(answerBody(card, [], '  my own  '), { selected: [], text: 'my own' });
assert.strictEqual(answerBody(card, [], ''), null, 'empty answer is not sent');
assert.strictEqual(answerBody(card, ['Work', 'Personal'], ''), null, 'single choice takes one');
assert.deepStrictEqual(answerBody(card, ['Nope'], 'x'), { selected: [], text: 'x' }, 'unknown options are dropped');
assert.deepStrictEqual(answerBody({ ...card, multi_select: true }, ['Work', 'Personal'], ''), { selected: ['Work', 'Personal'], text: '' });
assert.strictEqual(resolvedLine({ status: 'answered', answer: 'Work' }), 'You answered: Work');
assert.match(resolvedLine({ status: 'superseded' }), /moved on/);
assert.match(resolvedLine({ status: 'expired' }), /timed out/);
assert.strictEqual(resolvedLine({ status: 'pending' }), '');
console.log('test-ask-cards: all passed');
