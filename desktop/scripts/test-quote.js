'use strict';
// Quoting part of a reply: the text that is sent, and reading it back.
const assert = require('assert');
const { format, split, tidy, MAX_QUOTE_CHARS } = require('../renderer/quote.js');

assert.strictEqual(format([], ' hello '), 'hello');
assert.strictEqual(format(['the two year term'], 'what does this mean?'), '> the two year term\n\nwhat does this mean?');
assert.strictEqual(format(['line one\n\nline two'], 'why?'), '> line one\n>\n> line two\n\nwhy?');
assert.strictEqual(format(['a', 'b'], 'compare these'), '> a\n\n> b\n\ncompare these');

// reading a sent message back into its quotes and the person's own words
for (const [quotes, text] of [[['the two year term'], 'what does this mean?'], [['line one\n\nline two'], 'why?'],
  [['a', 'b'], 'compare these'], [['only a quote'], '']]) {
  assert.deepStrictEqual(split(format(quotes, text)), { quotes, text });
}
assert.deepStrictEqual(split('no quote here'), { quotes: [], text: 'no quote here' });
// a ">" later in a message is the person's own text
assert.deepStrictEqual(split('is 5 > 3?\n> yes'), { quotes: [], text: 'is 5 > 3?\n> yes' });
assert.deepStrictEqual(split('>not a quote'), { quotes: [], text: '>not a quote' });

assert.strictEqual(tidy('  a  \r\n\r\n\r\n\r\nb c  '), 'a\n\nb c');
const long = tidy('word '.repeat(600));
assert.ok(long.length <= MAX_QUOTE_CHARS + 1 && long.endsWith('…'));
console.log('quote tests passed');
