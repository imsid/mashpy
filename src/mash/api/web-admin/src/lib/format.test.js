import test from 'node:test';
import assert from 'node:assert/strict';

import { shortId } from './format.js';

test('shortId keeps only the last segment of a composite id', () => {
  assert.equal(shortId('workflow-run:default:nightly:abc123-2'), 'abc123-2');
  assert.equal(shortId('schedule:default:xyz'), 'xyz');
});

test('shortId passes plain ids through unchanged', () => {
  assert.equal(shortId('abc123'), 'abc123');
  assert.equal(shortId('trailing:'), 'trailing:');
  assert.equal(shortId(''), '');
  assert.equal(shortId(null), '');
  assert.equal(shortId(undefined), '');
});
