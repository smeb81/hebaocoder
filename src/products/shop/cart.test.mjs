/**
 * 购物车测试文件
 *
 * 为 cart.mjs 中的 addItem / removeItem / totalPrice / applyCoupon
 * 各编写 2 个断言用例（含边界情况），使用自实现的 tiny assert。
 *
 * @module cart.test
 */

import { createCart, addItem, removeItem, totalPrice, applyCoupon, setDiscount } from './cart.mjs';
import { checkout } from './index.mjs';
// 注意：本测试依赖 ./cart.mjs 的相对路径，若移动此文件需同步改 import。

/* ===== tiny assert 自实现 ===== */
let passed = 0;
let failed = 0;
const failures = [];

/**
 * 简单的断言函数：表达式不成立时记录失败并抛出。
 * @param {boolean} condition  断言条件
 * @param {string}  message    失败时的描述信息
 */
function assert(condition, message) {
  if (condition) {
    passed += 1;
  } else {
    failed += 1;
    failures.push(message);
    throw new Error(`断言失败: ${message}`);
  }
}

/**
 * 精确相等断言（对 NaN、对象做特殊处理）。
 * @param {*}      actual   实际值
 * @param {*}      expected 期望值
 * @param {string} message  描述信息
 */
function assertEqual(actual, expected, message) {
  const same =
    Object.is(actual, expected) ||
    JSON.stringify(actual) === JSON.stringify(expected);
  assert(same, `${message}（实际=${JSON.stringify(actual)}，期望=${JSON.stringify(expected)}）`);
}

/**
 * 断言调用函数时抛出异常（用于校验非法入参）。
 * @param {Function} fn 应抛异常的调用
 * @param {string}   message 失败时的描述信息
 */
function assertThrow(fn, message) {
  let threw = false;
  try {
    fn();
  } catch (err) {
    threw = true;
  }
  assert(threw, message);
}

/* ===== 测试分组 ===== */
const tests = [];

/** 注册一个测试执行单元 */
function test(name, fn) {
  tests.push({ name, fn });
}

/* ---- addItem ---- */
test('addItem 基本用例：添加新商品', () => {
  const cart = addItem(createCart(), { id: 'a', name: '苹果', price: 3, qty: 2 });
  assertEqual(cart.items.length, 1, '应新增一个条目');
  assertEqual(cart.items[0].qty, 2, '数量应为 2');
});

test('addItem 边界用例：相同商品累加数量', () => {
  let cart = addItem(createCart(), { id: 'a', name: '苹果', price: 3, qty: 2 });
  cart = addItem(cart, { id: 'a', name: '苹果', price: 3, qty: 5 });
  assertEqual(cart.items.length, 1, '相同商品不应增加条目');
  assertEqual(cart.items[0].qty, 7, '数量应累加为 7');
});

/* ---- removeItem ---- */
test('removeItem 基本用例：部分移除数量', () => {
  let cart = addItem(createCart(), { id: 'a', name: '苹果', price: 3, qty: 10 });
  cart = removeItem(cart, 'a', 3);
  assertEqual(cart.items[0].qty, 7, '移除 3 个后剩余 7');
});

test('removeItem 边界用例：数量超限时删除整个条目', () => {
  let cart = addItem(createCart(), { id: 'a', name: '苹果', price: 3, qty: 5 });
  cart = removeItem(cart, 'a', 100);
  assertEqual(cart.items.length, 0, '移除数量超限应清空该条目');
});

/* ---- totalPrice ---- */
test('totalPrice 基本用例：多商品汇总', () => {
  let cart = addItem(createCart(), { id: 'a', name: '苹果', price: 3, qty: 2 });
  cart = addItem(cart, { id: 'b', name: '香蕉', price: 5, qty: 4 });
  assertEqual(totalPrice(cart), 2 * 3 + 4 * 5, '总价应为 26');
});

test('totalPrice 边界用例：空购物车总价为 0', () => {
  const cart = createCart();
  assertEqual(totalPrice(cart), 0, '空购物车总价应为 0');
});

/* ---- applyCoupon ---- */
test('applyCoupon 基本用例：正常折扣', () => {
  let cart = addItem(createCart(), { id: 'a', name: '苹果', price: 10, qty: 3 });
  const result = applyCoupon(cart, { code: 'SAVE10', amount: 15 });
  assertEqual(result.paid, 30 - 15, '应付应为 15');
  assertEqual(result.saved, 15, '节省应为 15');
});

test('applyCoupon 边界用例：优惠金额大于总价时不取负数', () => {
  let cart = addItem(createCart(), { id: 'a', name: '苹果', price: 10, qty: 1 });
  const result = applyCoupon(cart, { code: 'BIG', amount: 100 });
  assertEqual(result.paid, 0, '应付金额应被钳制为 0，而非负数');
  assertEqual(result.saved, 10, '实际节省不能超过总价');
});

/* ---- setDiscount + checkout（满减折扣） ---- */
test('满减折扣：未达门槛不减', () => {
  let cart = addItem(createCart(), { id: 'a', name: '苹果', price: 10, qty: 2 });
  // 小计 20，门槛 100，未达
  cart = setDiscount(cart, 100, 30);
  assertEqual(cart.discount, { threshold: 100, amount: 30 }, '应记录折扣配置');
  const result = checkout(cart);
  assertEqual(result.subtotal, 20, '小计应为 20');
  assertEqual(result.saved, 0, '未达门槛不该减免');
  assertEqual(result.final, 20, '应收应等于小计');
});

test('满减折扣：恰好达门槛时正常减免', () => {
  let cart = addItem(createCart(), { id: 'a', name: '苹果', price: 30, qty: 4 });
  // 小计 120，门槛 120，恰好达标
  cart = setDiscount(cart, 120, 20);
  const result = checkout(cart);
  assertEqual(result.subtotal, 120, '小计应为 120');
  assertEqual(result.saved, 20, '恰好达门槛应减免 20');
  assertEqual(result.final, 100, '应收应为 120 - 20 = 100');
});

test('满减折扣：参数非法时抛 TypeError', () => {
  const cart = addItem(createCart(), { id: 'a', name: '苹果', price: 10, qty: 1 });
  // 门槛为负数 → 非法
  assertThrow(() => setDiscount(cart, -1, 5), 'threshold 为负应抛 TypeError');
  // 减免额为非数字 → 非法
  assertThrow(() => setDiscount(cart, 100, '5'), 'amount 为非数字应抛 TypeError');
  // 门槛为 Infinity → 非法
  assertThrow(() => setDiscount(cart, Infinity, 5), 'threshold 为 Infinity 应抛 TypeError');
});

/* ===== 执行所有测试 ===== */
let executed = 0;
for (const t of tests) {
  try {
    t.fn();
    executed += 1;
  } catch (err) {
    // 断言已记录失败，continue
  }
}

/* ===== 汇总输出 ===== */
console.log(`\n===== 测试结果 =====`);
console.log(`执行用例数: ${tests.length}`);
console.log(`通过断言数: ${passed}`);
console.log(`失败断言数: ${failed}`);
if (failures.length > 0) {
  console.log('失败清单:');
  failures.forEach((f) => console.log(`  - ${f}`));
  process.exit(1);
} else {
  console.log('全部测试通过 ✔');
}