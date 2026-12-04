// 目录入口
import * as d from "./data.mjs";
import { totalPrice } from "./cart.mjs";
export const catalog = [
d.item1,
d.item2,
d.item3,
d.item4,
d.item5,
d.item6,
d.item7,
d.item8,
d.item9,
d.item10,
d.item11,
d.item12,
d.item13,
d.item14,
d.item15,
d.item16,
d.item17,
d.item18,
d.item19,
d.item20,
d.item21,
d.item22,
d.item23,
d.item24,
d.item25,
d.item26,
d.item27,
d.item28,
d.item29,
d.item30,
d.item31,
d.item32,
d.item33,
d.item34,
d.item35,
d.item36,
d.item37,
d.item38,
d.item39,
d.item40,
d.item41,
d.item42,
d.item43,
d.item44,
d.item45,
d.item46,
d.item47,
d.item48,
d.item49,
d.item50,
d.item51,
d.item52,
d.item53,
d.item54,
d.item55,
d.item56,
d.item57,
d.item58,
d.item59,
d.item60,
d.item61,
d.item62,
d.item63,
d.item64,
d.item65,
d.item66,
d.item67,
d.item68,
d.item69,
d.item70,
d.item71,
d.item72,
d.item73,
d.item74,
d.item75,
d.item76,
d.item77,
d.item78,
d.item79,
d.item80,
];
/**
 * 结算购物车：计算最终应付金额。
 * 若设置了满减折扣（discount，见 cart.setDiscount）且小计达到门槛，
 * 则减免相应金额；未达门槛不减。应付金额最低为 0，不取负。
 * 此处的满减折扣与优惠券（coupon）相互独立，本函数仅处理满减。
 *
 * @param {object} cart 购物车状态（含 items / discount）
 * @returns {{final: number, subtotal: number, saved: number}} 结算结果
 */
export function checkout(cart) {
  const subtotal = totalPrice(cart);
  let saved = 0;
  const discount = cart.discount;
  if (discount && subtotal >= discount.threshold) {
    saved = discount.amount;
  }
  // 减免金额不超过小计，避免应付金额出现负数
  const final = Math.max(0, subtotal - saved);
  return { final, subtotal, saved };
}
