import { test } from "node:test";
import assert from "node:assert/strict";
import {
  buildCacheKey,
  normalizeQuery,
  serveWithCache,
  createCache,
  TTL,
} from "../dashboard/cache.mjs";

/* ===== 数据看板缓存层单元测试 =====
 * 覆盖 cache.mjs 的公开 API 与共识验收项：
 *   - buildCacheKey：等义请求命中同一 key / 非法日期短路 / data 固定前缀
 *   - serveWithCache：缓存优先 / miss 回源写回 / 版本号校验丢弃陈旧写回
 *   - createCache：启动清空 / 故障注入降级（redis-down）
 * 风格沿用 node:test + node:assert/strict。
 */

const DEMO_VER = "20251201";

/* ---- Cache Key 规范化 ---- */
test("buildCacheKey: 缺省维度与显式 category 归一为同一 key", () => {
  const k1 = buildCacheKey("stats", {}, DEMO_VER);
  const k2 = buildCacheKey("stats", { dimension: "category" }, DEMO_VER);
  assert.equal(k1, k2, "dimension 缺省与 category 显式应同 key");
  assert.equal(k1, `hebao:dashboard:stats:category|||v${DEMO_VER}`);
});

test("buildCacheKey: 参数乱序仍命中同一 key", () => {
  const k1 = buildCacheKey(
    "stats",
    { dimension: "category", from: "2025-12-01", to: "2025-12-10" },
    DEMO_VER
  );
  const k2 = buildCacheKey(
    "stats",
    { to: "2025-12-10", from: "2025-12-01", dimension: "category" },
    DEMO_VER
  );
  assert.equal(k1, k2, "参数顺序不影响 key");
});

test("buildCacheKey: 非法日期返回 null（短路，不进入 key 空间）", () => {
  assert.equal(
    buildCacheKey("stats", { from: "20251201" }, DEMO_VER),
    null,
    "非法 from 格式应返回 null"
  );
  assert.equal(
    buildCacheKey("stats", { to: "not-a-date" }, DEMO_VER),
    null,
    "非法 to 应返回 null"
  );
});

test("buildCacheKey: stats 与 summary 复用同一 key 空间", () => {
  const s = buildCacheKey("stats", { dimension: "category", from: "2025-12-01" }, DEMO_VER);
  const m = buildCacheKey("summary", { dimension: "category", from: "2025-12-01" }, DEMO_VER);
  assert.equal(s, m, "summary 应从 stats 派生，key 必须一致");
});

test("buildCacheKey: data 用固定前缀且不受查询参数影响", () => {
  const k1 = buildCacheKey("data", {}, DEMO_VER);
  const k2 = buildCacheKey("data", { foo: "bar" }, DEMO_VER);
  assert.equal(k1, k2);
  assert.equal(k1, `hebao:dashboard:data:v${DEMO_VER}`);
});

test("normalizeQuery: 缺省值归一", () => {
  assert.deepEqual(normalizeQuery({}), { dimension: "category", from: "", to: "" });
  assert.deepEqual(normalizeQuery({ from: "2025-12-01" }), {
    dimension: "category",
    from: "2025-12-01",
    to: "",
  });
});

/* ---- TTL 分级 ---- */
test("TTL: 两级分级且无 summary 档（summary 不单独缓存）", () => {
  assert.equal(TTL.DATA, 600, "data TTL 应为 600s");
  assert.equal(TTL.STATS, 300, "stats TTL 应为 300s");
  assert.equal(TTL.EMPTY, 600, "空结果 TTL 应为 600s");
  // 无独立 summary 档：实现中 summary 复用 stats key 与 stats TTL
  assert.ok(!("SUMMARY" in TTL), "不应存在独立 SUMMARY TTL 档");
});

/* ---- serveWithCache：缓存优先 / miss 回源 ---- */
test("serveWithCache: 首次 miss 回源写回，二次命中", async () => {
  const cache = await createCache();
  const key = `hebao:dashboard:stats:category|2025-12-01||v${DEMO_VER}`;
  let computeCalls = 0;
  const compute = () => {
    computeCalls++;
    return { totals: { sum: 40022 }, count: 20 };
  };

  const first = await serveWithCache({
    cache,
    key,
    compute,
    ttl: TTL.STATS,
    diag: { method: "GET", path: "/api/stats", query: {}, dataVersion: DEMO_VER },
    versionNow: () => DEMO_VER,
  });
  assert.equal(first.cache, "miss", "首次应为 miss");
  assert.equal(first.value.count, 20);
  assert.equal(computeCalls, 1, "首次应回源计算 1 次");

  const second = await serveWithCache({
    cache,
    key,
    compute,
    ttl: TTL.STATS,
    diag: { method: "GET", path: "/api/stats", query: {}, dataVersion: DEMO_VER },
    versionNow: () => DEMO_VER,
  });
  assert.equal(second.cache, "hit", "第二次应为 hit");
  assert.equal(computeCalls, 1, "命中不应回源，compute 不应再被调用");
  assert.equal(second.value.totals.sum, 40022, "命中返回缓存值");
});

test("serveWithCache: 版本号中途 bump 则丢弃旧版本号写回（stale 防护）", async () => {
  const cache = await createCache();
  const key = `hebao:dashboard:stats:category|2025-12-01||vold`;
  // 模拟回源计算中途 dataVersion 被 bump：
  // versionNow 第一次调用（serveWithCache 内部回源前）返回旧版本，
  // 写回前校验时返回新版本 → 应丢弃写回。
  let ver = "vold";
  const compute = async () => {
    ver = "vnew"; // 模拟回源中途数据版本被刷新
    return { totals: { sum: 1 }, v: "old-compute" };
  };
  const out = await serveWithCache({
    cache,
    key,
    compute,
    ttl: TTL.STATS,
    diag: { method: "GET", path: "/api/stats", query: {}, dataVersion: ver },
    versionNow: () => ver,
  });
  // 版本回退保护：回源结果正常返回但按 stale 通道记录，不写回缓存
  assert.equal(out.returnedStale, true, "版本不一致应标记 stale");
  // 且不应写入缓存（避免旧版本号陈旧泄漏）
  const cached = await cache.get(key);
  assert.equal(cached, null, "版本不一致时不得写回缓存");
});

test("serveWithCache: Redis 不可用降级直接回源返回（redis-down 通道）", async () => {
  const cache = await createCache();
  // 用不可用后端模拟：注入会抛错的后端
  const downBackend = {
    get: async () => {
      throw new Error("connection refused");
    },
    set: async () => {
      throw new Error("connection refused");
    },
    del: async () => {},
    keys: async () => [],
  };
  const key = "hebao:dashboard:stats:category|||v" + DEMO_VER;
  let computeCalls = 0;
  const compute = () => {
    computeCalls++;
    return { totals: { sum: 66213 } };
  };
  const out = await serveWithCache({
    cache: downBackend,
    key,
    compute,
    ttl: TTL.STATS,
    diag: { method: "GET", path: "/api/stats", query: {}, dataVersion: DEMO_VER },
    versionNow: () => DEMO_VER,
  });
  assert.equal(out.cache, "redis-down", "Redis 不可用应标记 redis-down");
  assert.equal(out.value.totals.sum, 66213, "降级应返回回源真实数据");
  assert.equal(computeCalls, 1, "降级路径应回源计算");
});