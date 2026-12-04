// 记忆化缓存的递归实现：避免同一 n 的重复计算
// 首次调用大 n 会沿 0..n 逐层填充缓存，后续任意调用 O(1) 命中
const memo = new Map([
  [0, 0],
  [1, 1],
]);

const CODE_TYPE = "INVALID_ARGUMENT_TYPE";
const CODE_VALUE = "INVALID_ARGUMENT_VALUE";

export function fibonacci(n) {
  if (typeof n !== "number" || !Number.isInteger(n)) {
    throw new TypeError(
      `${CODE_TYPE}: fibonacci expects a non-negative integer, got ${JSON.stringify(n)}`
    );
  }
  if (n < 0) {
    throw new TypeError(`${CODE_VALUE}: fibonacci n must be >= 0, got ${n}`);
  }
  if (memo.has(n)) return memo.get(n);
  const value = fibonacci(n - 1) + fibonacci(n - 2);
  memo.set(n, value);
  return value;
}