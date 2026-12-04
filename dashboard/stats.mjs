/**
 * stats.mjs —— 统计汇总模块（纯函数，零依赖 ESM）
 *
 * 输入：一组带日期的观测记录，例如
 *   { date: "2026-01-01", category: "A", value: 10 }
 * 输出：结构化统计汇总，含
 *   totals / byDimension / trends
 *
 * 本模块只做纯计算，不涉及网络与 IO，可被 HTTP 接口与测试直接复用。
 */

/**
 * 解析输入记录，做最小校验与规整。
 * 合法记录必须含非空 date、可数值化的 value；category 可选（缺省 "未分类"）。
 * @param {Array<Record<string, unknown>>} records 原始数据数组
 * @returns {Array<{date: string, category: string, value: number}>} 规整后的记录
 * @private
 */
function normalize(records) {
  if (!Array.isArray(records)) return [];
  const out = [];
  for (const r of records) {
    if (!r || typeof r !== "object") continue;
    const date = typeof r.date === "string" ? r.date.trim() : "";
    if (!date) continue;
    const value = Number(r.value);
    if (!Number.isFinite(value)) continue;
    out.push({
      date,
      category: typeof r.category === "string" && r.category.trim() ? r.category.trim() : "未分类",
      value,
    });
  }
  // 按日期升序稳定排序，保证趋势序列有序
  out.sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : 0));
  return out;
}

/**
 * 计算一维数值序列的汇总。
 * @param {number[]} values 数值数组
 * @returns {{count: number, sum: number, avg: number, min: number|null, max: number|null}}
 * @private
 */
function summarizeValues(values) {
  if (values.length === 0) {
    return { count: 0, sum: 0, avg: 0, min: null, max: null };
  }
  const sum = values.reduce((acc, v) => acc + v, 0);
  return {
    count: values.length,
    sum,
    avg: sum / values.length,
    min: Math.min(...values),
    max: Math.max(...values),
  };
}

/**
 * 生成统计汇总。
 * @param {Array<Record<string, unknown>>} records 原始数据数组
 * @param {object} [options] 统计选项
 * @param {string} [options.dimension] 分组维度字段名（默认 "category"）
 * @returns {{
 *   totals: {count: number, records: number, sum: number, avg: number, min: number|null, max: number|null},
 *   byDimension: Record<string, {count: number, sum: number, avg: number, min: number|null, max: number|null}>,
 *   trends: Array<{date: string, sum: number, count: number, avg: number}>
 * }}
 */
export function buildStats(records, { dimension = "category" } = {}) {
  const rows = normalize(records);

  // 总体汇总（按 value 聚合，不去重记录数）
  const totalValues = rows.map((r) => r.value);
  const totals = { ...summarizeValues(totalValues), records: rows.length };

  // 按维度字段分组汇总
  const groups = new Map();
  for (const r of rows) {
    const key = r[dimension] !== undefined && r[dimension] !== null
      ? String(r[dimension]).trim() || "未分类"
      : "未分类";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(r.value);
  }
  const byDimension = {};
  for (const [key, vals] of groups.entries()) {
    byDimension[key] = summarizeValues(vals);
  }

  // 按日期聚合的趋势序列（每日 sum / count / avg）
  const byDate = new Map();
  for (const r of rows) {
    if (!byDate.has(r.date)) byDate.set(r.date, []);
    byDate.get(r.date).push(r.value);
  }
  const trends = [];
  // normalize 已按日期升序排序，此处 Map 按插入序保持有序
  for (const [date, vals] of byDate.entries()) {
    const s = summarizeValues(vals);
    trends.push({ date, sum: s.sum, count: s.count, avg: s.avg });
  }

  return { totals, byDimension, trends };
}

/** @private 仅测试用：暴露规整函数 */
export function _normalizeForTest(records) {
  return normalize(records);
}

/**
 * 看板接口便捷入口：为空时返回空结构，非数组按空处理。
 * @param {Array<Record<string, unknown>>} records
 * @param {object} [options]
 */
export default function stats(records, options) {
  return buildStats(records, options);
}