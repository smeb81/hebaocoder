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

test("div: 除零抛 TypeError 且错误码为 INVALID_ARGUMENT_VALUE", () => {
  assert.throws(
    () => div(10, 0),
    (err) =>
      err instanceof TypeError && err.message.startsWith("INVALID_ARGUMENT_VALUE")
  );
});

test("add: 非数值入参抛 TypeError 且错误码为 INVALID_ARGUMENT_TYPE", () => {
  assert.throws(
    () => add("1", 2),
    (err) =>
      err instanceof TypeError && err.message.startsWith("INVALID_ARGUMENT_TYPE")
  );
  assert.throws(() => add(1, null), TypeError);
});

test("add: NaN/Infinity 视为非法数值", () => {
  assert.throws(() => add(NaN, 1), TypeError);
  assert.throws(() => add(1, Infinity), TypeError);
});

test("sub: 非数值入参抛 TypeError", () => {
  assert.throws(() => sub("a", 1), TypeError);
});

test("mul: 非数值入参抛 TypeError", () => {
  assert.throws(() => mul(true, 2), TypeError);
});

test("div: 非数值入参抛 TypeError", () => {
  assert.throws(() => div("10", 2), TypeError);
});

test("div: 除数 NaN 抛 TypeError", () => {
  assert.throws(() => div(10, NaN), TypeError);
});
