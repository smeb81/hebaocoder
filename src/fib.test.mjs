import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fibonacci } from '../src/fib.mjs';

test('fib(0) = 0', () => {
  assert.equal(fibonacci(0), 0);
});

test('fib(1) = 1', () => {
  assert.equal(fibonacci(1), 1);
});

test('fib(10) = 55', () => {
  assert.equal(fibonacci(10), 55);
});

test('fib(50) = 12586269025（大数值）', () => {
  assert.equal(fibonacci(50), 12586269025);
});

test('负数输入抛 RangeError', () => {
  assert.throws(() => fibonacci(-1), RangeError);
});

test('非整数输入抛 RangeError', () => {
  // 实现用 Number.isInteger(n) 守卫：小数/字符串等非整数统一抛 RangeError
  assert.throws(() => fibonacci(1.5), RangeError);
  assert.throws(() => fibonacci('10'), RangeError);
});