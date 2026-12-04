import { test } from "node:test";
import assert from "node:assert/strict";
import { isPalindrome } from "../src/isPalindrome.mjs";

test('"Level" 是回文（忽略大小写）', () => {
  assert.equal(isPalindrome("Level"), true);
});

test('"hello" 不是回文', () => {
  assert.equal(isPalindrome("hello"), false);
});

test('空字符串 "" 视为回文', () => {
  assert.equal(isPalindrome(""), true);
});

test('非字符串入参抛 TypeError 且错误码为 INVALID_ARGUMENT_TYPE', () => {
  assert.throws(
    () => isPalindrome(123),
    (err) =>
      err instanceof TypeError && err.message.startsWith("INVALID_ARGUMENT_TYPE")
  );
  assert.throws(() => isPalindrome(null), TypeError);
  assert.throws(() => isPalindrome(undefined), TypeError);
});

test('对象入参抛 TypeError', () => {
  assert.throws(() => isPalindrome({}), TypeError);
});
