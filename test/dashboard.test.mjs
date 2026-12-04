import { test } from "node:test";
import assert from "node:assert/strict";
import { buildStats, _normalizeForTest } from "../dashboard/stats.mjs";

/* ===== 数据看板统计模块单元测试 =====
 * 覆盖 stats.mjs 的公开 API：
 *   - buildStats：totals / byDimension / trends 三段统计的正确性
 *   - _normalizeForTest：输入规整（跳过非法、排序、缺省维度）
 *   - 空数据 / 边界输入
 * 风格沿用 node:test + node:assert/strict（与 test/calc.test.mjs 一致）。
 */

/* ---- 基础汇总 ---- */
test("buildStats: 总体 totals 汇总正确", () => {
  const records = [
    { date: "2025-12-01", category: "访问量", value: 100 },
    { date: "2025-12-01", category: "转化", value: 20 },
    { date: "2025-12-02", category: "访问量", value: 150 },
  ];
  const { totals } = buildStats(records);
  assert.equal(totals.records, 3, "记录数应为 3");
  assert.equal(totals.sum, 100 + 20 + 150, "合计应为 270");
  assert.equal(totals.avg, (100 + 20 + 150) / 3, "均值应为 90");
  assert.equal(totals.min, 20, "最小值应为 20");
  assert.equal(totals.max, 150, "最大值应为 150");
});

test("buildStats: 按维度分组 byDimension 正确", () => {
  const records = [
    { date: "2025-12-01", category: "访问量", value: 100 },
    { date: "2025-12-01", category: "转化", value: 20 },
    { date: "2025-12-02", category: "访问量", value: 150 },
  ];
  const { byDimension } = buildStats(records);
  assert.ok(byDimension["访问量"], "应包含『访问量』分组");
  assert.equal(byDimension["访问量"].count, 2, "『访问量』应有 2 条");
  assert.equal(byDimension["访问量"].sum, 250, "『访问量』合计应为 250");
  assert.equal(byDimension["转化"].count, 1, "『转化』应有 1 条");
  assert.equal(byDimension["转化"].sum, 20, "『转化』合计应为 20");
});

test("buildStats: 每日趋势 trends 按日期聚合且有序", () => {
  const records = [
    { date: "2025-12-02", category: "访问量", value: 150 },
    { date: "2025-12-01", category: "访问量", value: 100 },
    { date: "2025-12-01", category: "转化", value: 20 },
  ];
  const { trends } = buildStats(records);
  assert.equal(trends.length, 2, "应有 2 个日期分组");
  // normalize 已按日期升序排序
  assert.equal(trends[0].date, "2025-12-01", "首个日期应为升序后的最早日期");
  assert.equal(trends[0].sum, 120, "2025-12-01 合计应为 100 + 20 = 120");
  assert.equal(trends[0].count, 2, "2025-12-01 应有 2 条");
  assert.equal(trends[1].date, "2025-12-02", "第二个日期应为 2025-12-02");
  assert.equal(trends[1].sum, 150, "2025-12-02 合计应为 150");
});

test("buildStats: dimension 指向不存在的字段时回退未分类", () => {
  const records = [
    { date: "2025-12-01", channel: "A", value: 10 },
    { date: "2025-12-01", channel: "B", value: 30 },
    { date: "2025-12-02", channel: "A", value: 40 },
  ];
  // normalize 仅保留 date/category/value，channel 会被丢弃，
  // 因此按 channel 分组实际全部落入『未分类』。
  const { byDimension } = buildStats(records, { dimension: "channel" });
  assert.deepEqual(
    Object.keys(byDimension),
    ["未分类"],
    "channel 非规整后字段，应全部归入『未分类』"
  );
  assert.equal(
    byDimension["未分类"].sum,
    10 + 30 + 40,
    "『未分类』应聚合全部记录价值之和"
  );
});

test("buildStats: 空输入返回空结构而非报错", () => {
  const { totals, byDimension, trends } = buildStats([]);
  assert.equal(totals.records, 0, "空数据记录数应为 0");
  assert.equal(totals.sum, 0, "空数据合计应为 0");
  assert.equal(totals.avg, 0, "空数据均值应为 0");
  assert.equal(totals.min, null, "空数据最小值应为 null");
  assert.equal(totals.max, null, "空数据最大值应为 null");
  assert.deepEqual(byDimension, {}, "空数据分组应为空对象");
  assert.deepEqual(trends, [], "空数据趋势应为空数组");
});

/* ---- 输入规整 ---- */
test("_normalizeForTest: 缺省维度归为『未分类』", () => {
  const out = _normalizeForTest([{ date: "2025-12-01", value: 5 }]);
  assert.equal(out.length, 1, "应产出 1 条规整记录");
  assert.equal(out[0].category, "未分类", "无 category 时维默认『未分类』");
});

test("_normalizeForTest: 剔除非法记录（缺日期/非数值 value）", () => {
  const out = _normalizeForTest([
    { date: "2025-12-01", value: 10 },
    { value: 20 }, // 缺 date → 跳过
    { date: "2025-12-02", value: "abc" }, // 非数值 → 跳过
    "not-an-object", // 非对象 → 跳过
    null,
  ]);
  assert.equal(out.length, 1, "只剩 1 条合法记录");
  assert.equal(out[0].date, "2025-12-01", "合法记录应保留");
});

test("_normalizeForTest: 非数组输入返回空数组", () => {
  assert.deepEqual(_normalizeForTest(undefined), [], "undefined 应返回空数组");
  assert.deepEqual(_normalizeForTest(42), [], "数字应返回空数组");
  assert.deepEqual(_normalizeForTest(null), [], "null 应返回空数组");
});

test("_normalizeForTest: 按日期升序稳定排序", () => {
  const out = _normalizeForTest([
    { date: "2025-12-03", value: 3 },
    { date: "2025-12-01", value: 953 },
    { date: "2025-12-02", value: 2 },
  ]);
  assert.deepEqual(
    out.map((r) => r.date),
    ["2025-12-01", "2025-12-02", "2025-12-03"],
    "应严格按日期升序"
  );
});