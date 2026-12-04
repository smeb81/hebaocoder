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

test('负数输入抛 TypeError 且错误码为 INVALID_ARGUMENT_VALUE', () => {
  assert.throws(
    () => fibonacci(-1),
    (err) =>
      err instanceof TypeError && err.message.startsWith('INVALID_ARGUMENT_VALUE')
  );
});

test('非整数输入抛 TypeError 且错误码为 INVALID_ARGUMENT_TYPE', () => {
  // 实现用 typeof+Number.isInteger 守卫：小数/字符串等非整数统一抛带错误码的 TypeError
  assert.throws(
    () => fibonacci(1.5),
    (err) =>
      err instanceof TypeError && err.message.startsWith('INVALID_ARGUMENT_TYPE')
  );
  assert.throws(() => fibonacci('10'), TypeError);
});