import { test } from 'node:test';
import assert from 'node:assert/strict';
import { countWords, longestWord } from '../src/stringStats.mjs';

test('countWords: 普通句子', () => {
  assert.equal(countWords('hello world'), 2);
});

test('countWords: 空白均匀分割', () => {
  assert.equal(countWords('  a   b   c  '), 3);
});

test('countWords: 空字符串返回 0', () => {
  assert.equal(countWords(''), 0);
});

test('countWords: 纯空白返回 0', () => {
  assert.equal(countWords('   \t\n  '), 0);
});

test('longestWord: 唯一最长词', () => {
  assert.equal(longestWord('the quick brown fox'), 'quick');
});

test('longestWord: 并列时返回先出现的', () => {
  assert.equal(longestWord('aa bbb cc ddd'), 'bbb');
});

test('longestWord: 空字符串返回空串', () => {
  assert.equal(longestWord(''), '');
});

test('longestWord: 纯空白串返回空串', () => {
  // 实现先 trim：全空白（含 \t \n）与空串同路径，返回空串
  assert.equal(longestWord(' \t \n '), '');
});

test('countWords: 非字符串入参抛 TypeError 且错误码为 INVALID_ARGUMENT_TYPE', () => {
  assert.throws(
    () => countWords(123),
    (err) =>
      err instanceof TypeError && err.message.startsWith('INVALID_ARGUMENT_TYPE')
  );
  assert.throws(() => countWords(null), TypeError);
});

test('longestWord: 非字符串入参抛 TypeError', () => {
  assert.throws(
    () => longestWord(['a']),
    (err) =>
      err instanceof TypeError && err.message.startsWith('INVALID_ARGUMENT_TYPE')
  );
});