/**
 * 购物车模块
 *
 * 提供购物车的基础能力：添加商品、移除商品、计算总价、应用优惠券。
 * 所有函数均为纯函数/不可变风格，不修改传入的对象，返回新对象。
 *
 * @module cart
 */

/**
 * 购物车条目，表示商品与数量的组合
 * @typedef {Object} CartItem
 * @property {string} id    商品唯一标识
 * @property {string} name  商品名称
 * @property {number} price 商品单价
 * @property {number} qty   商品数量（> 0 的整数）
 */

/**
 * 购物车状态
 * @typedef {Object} CartState
 * @property {CartItem[]} items      商品条目列表
 * @property {string|null} coupon    已施加的优惠券码（未使用为 null）
 */

/**
 * 创建一个空购物车
 * @returns {CartState} 空的购物车状态
 */
function createCart() {
  return { items: [], coupon: null };
}

/**
 * 深拷贝一个购物车状态，防止外部修改
 * @param {CartState} cart 原始购物车
 * @returns {CartState} 拷贝后的购物车
 */
function cloneCart(cart) {
  return {
    items: cart.items.map((item) => ({ ...item })),
    coupon: cart.coupon,
  };
}

/**
 * 计算某件商品的单价乘以数量的小计
 * @param {CartItem} item 商品条目
 * @returns {number} 小计金额
 */
function itemSubtotal(item) {
  return item.price * item.qty;
}

/**
 * 向购物车添加商品。若商品已存在则累加数量，否则新增条目。
 * @param {CartState} cart  当前购物车
 * @param {object}    input 商品描述 { id, name, price, qty }
 * @returns {CartState} 添加商品后的新购物车
 */
function addItem(cart, input) {
  if (!input || input.price == null || input.price < 0) {
    throw new Error('addItem: 商品价格不能为负');
  }
  const qty = input.qty == null ? 1 : input.qty;
  if (!Number.isInteger(qty) || qty <= 0) {
    throw new Error('addItem: 商品数量必须为正整数');
  }
  const next = cloneCart(cart);
  const existing = next.items.find((item) => item.id === input.id);
  if (existing) {
    existing.qty += qty;
  } else {
    next.items.push({ id: input.id, name: input.name, price: input.price, qty });
  }
  return next;
}

/**
 * 从购物车移除指定数量的商品。
 * 数量超过现有数量或移除全部时删除该条目。
 * @param {CartState} cart       当前购物车
 * @param {string}    id         商品 id
 * @param {number}    qtyToRemove 要移除的数量（默认移除整个条目）
 * @returns {CartState} 移除商品后的新购物车
 */
function removeItem(cart, id, qtyToRemove) {
  const next = cloneCart(cart);
  const index = next.items.findIndex((item) => item.id === id);
  if (index === -1) {
    return next; // 商品不存在，原样返回
  }
  if (qtyToRemove == null || qtyToRemove <= 0) {
    next.items.splice(index, 1);
    return next;
  }
  const target = next.items[index];
  if (target.qty <= qtyToRemove) {
    next.items.splice(index, 1);
  } else {
    target.qty -= qtyToRemove;
  }
  return next;
}

/**
 * 汇总购物车所有商品的总价（折扣前）。
 * @param {CartState} cart 当前购物车
 * @returns {number} 商品总价
 */
function totalPrice(cart) {
  return cart.items.reduce((sum, item) => sum + itemSubtotal(item), 0);
}

/**
 * 应用优惠券对购物车进行优惠。
 * 目前支持固定金额折扣券：优惠券面额在商品总价范围内时直接按面额减免。
 *
 * 注意（行为约定）：当优惠券金额大于当前商品总价时，总价会被减免到 0，
 * 而不是取负数——即生成给用户的应付金额最低为 0。
 *
 * @param {CartState} cart        当前购物车
 * @param {object}    coupon      优惠券对象 { code, amount }
 * @returns {{cart: CartState, paid: number, saved: number}} 施加优惠后的结果
 */
function applyCoupon(cart, coupon) {
  if (!coupon || typeof coupon.amount !== 'number' || coupon.amount < 0) {
    throw new Error('applyCoupon: 优惠券金额必须为非负数字');
  }
  const base = totalPrice(cart);
  // 优惠金额不超过总价，避免应付金额出现负数
  const saved = Math.min(base, coupon.amount);
  const paid = base - saved;
  const next = cloneCart(cart);
  next.coupon = coupon.code ?? next.coupon;
  return { cart: next, paid, saved };
}

export { createCart, addItem, removeItem, totalPrice, applyCoupon };