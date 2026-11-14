import { test } from "node:test";
import assert from "node:assert/strict";
import { add, sub, mul, div } from "../src/calc.mjs";

test("add: 正数相加", () => {
  assert.equal(add(1, 2), 3);
});

test("add: 负数相加", () => {
  assert.equal(add(-1, -2), -3);
});

test("sub: 正常相减", () => {
  assert.equal(sub(5, 3), 2);
});

test("sub: 结果为负", () => {
  assert.equal(sub(3, 5), -2);
});

test("mul: 正数相乘", () => {
  assert.equal(mul(3, 4), 12);
});

test("mul: 含零与负数", () => {
  assert.equal(mul(0, 5), 0);
  assert.equal(mul(-2, 3), -6);
});

test("div: 正常相除", () => {
  assert.equal(div(10, 2), 5);
});

test("div: 除零抛 Error", () => {
  assert.throws(() => div(10, 0), Error);
});
