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
