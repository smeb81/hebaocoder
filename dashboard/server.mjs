/**
 * server.mjs —— 数据看板零依赖 HTTP 服务（node:http）
 *
 * 能力：
 *   1. /api/stats        统计汇总接口（GET），支持 query 参数 dimension/from/to
 *   2. /api/data         原始演示数据结构（GET），供接口调试
 *   3. 静态托管 dashboard 目录下的 index.html 等前端资源
 *
 * 零依赖：不用 Express / Koa，仅用 Node 内置模块。
 * 运行：node server.mjs [--port 8080]
 */

import http from "node:http";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { buildStats } from "./stats.mjs";
import { createCache, buildCacheKey, serveWithCache, logRequest, TTL } from "./cache.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// ---------- 内置演示数据 ----------
// 覆盖 2025-12-01 ~ 2025-12-14 两周、三个维度的观测记录（仅作默认数据源，
// 生产环境可用真实数据替换 DEMO_DATA 或改造成从外部文件读取）。
const DEMO_DATA = [
  { date: "2025-12-01", category: "访问量", value: 3200 },
  { date: "2025-12-01", category: "转化", value: 128 },
  { date: "2025-12-02", category: "访问量", value: 3510 },
  { date: "2025-12-02", category: "转化", value: 139 },
  { date: "2025-12-03", category: "访问量", value: 2890 },
  { date: "2025-12-03", category: "转化", value: 102 },
  { date: "2025-12-04", category: "访问量", value: 4030 },
  { date: "2025-12-04", category: "转化", value: 155 },
  { date: "2025-12-05", category: "访问量", value: 4680 },
  { date: "2025-12-05", category: "转化", value: 183 },
  { date: "2025-12-06", category: "访问量", value: 5420 },
  { date: "2025-12-06", category: "转化", value: 211 },
  { date: "2025-12-07", category: "访问量", value: 3010 },
  { date: "2025-12-07", category: "转化", value: 97 },
  { date: "2025-12-08", category: "访问量", value: 3760 },
  { date: "2025-12-08", category: "转化", value: 146 },
  { date: "2025-12-09", category: "访问量", value: 3880 },
  { date: "2025-12-09", category: "转化", value: 160 },
  { date: "2025-12-10", category: "访问量", value: 4150 },
  { date: "2025-12-10", category: "转化", value: 171 },
  { date: "2025-12-11", category: "访问量", value: 5960 },
  { date: "2025-12-11", category: "转化", value: 239 },
  { date: "2025-12-12", category: "访问量", value: 5220 },
  { date: "2025-12-12", category: "转化", value: 203 },
  { date: "2025-12-13", category: "访问量", value: 6810 },
  { date: "2025-12-13", category: "转化", value: 268 },
  { date: "2025-12-14", category: "访问量", value: 7200 },
  { date: "2025-12-14", category: "转化", value: 291 },
];

// ---------- 参数解析 ----------
/**
 * 从 URL 查询字符串构建 query 对象（简单语法解析，不支持数组括号）。
 * @param {string} raw 如 "dimension=category&from=2025-01-01"
 * @returns {Record<string, string>}
 */
function parseQuery(raw) {
  const params = new URLSearchParams(raw || "");
  const out = {};
  for (const [k, v] of params.entries()) out[k] = v;
  return out;
}

/** 日期字符串是否形如 YYYY-MM-DD（用于 from/to 过滤） */
function isValidDateStr(v) {
  return typeof v === "string" && /^\d{4}-\d{2}-\d{2}$/.test(v);
}

/**
 * 按 from/to 过滤演示数据（含边界）。
 * @param {Array} data 原始数据
 * @param {Record<string,string>} query
 * @returns {Array}
 */
function filterByRange(data, query) {
  const from = query.from;
  const to = query.to;
  if ((from && !isValidDateStr(from)) || (to && !isValidDateStr(to))) {
    return null; // 非法日期视为调用错误，由调用方决定如何处置
  }
  return data.filter((r) => {
    if (from && r.date < from) return false;
    if (to && r.date > to) return false;
    return true;
  });
}

// ---------- 响应封装 ----------
/** 写 JSON 响应 */
function sendJSON(res, status, body) {
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
  });
  res.end(payload);
}

// ---------- 静态资源 ----------
/** 从请求路径解析出安全的绝对文件路径，越界返回 null */
function resolveStatic(filename) {
  const name = filename === "/" ? "/index.html" : filename;
  // 去掉 ? 之后的查询部分
  const clean = name.split("?")[0];
  const abs = path.normalize(path.join(__dirname, clean));
  if (!abs.startsWith(__dirname)) return null; // 防止目录穿越
  return abs;
}

/** 根据扩展名返回 Content-Type */
function contentTypeFor(absPath) {
  const ext = path.extname(absPath).toLowerCase();
  const map = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
  };
  return map[ext] || "application/octet-stream";
}

// ---------- 路由 ----------
/**
 * 内置演示数据源（未来可替换为外部数据源/文件读取）。
 * 缓存隔离依赖全局 dataVersion，数据刷新/改版时 bump 使旧 key 全失效。
 * @type {string}
 */
let dataVersion = "20251201";

/** Redis 缓存服务实例（createCache 异步初始化，见启动部分） */
let cache = null;

/**
 * 处理单个请求。
 * @param {http.IncomingMessage} req
 * @param {http.ServerResponse} res
 */
async function handleRequest(req, res) {
  const url = new URL(req.url, "http://localhost");
  const pathname = url.pathname;
  const query = parseQuery(url.search);

  // ---------- 缓存优先 / miss 回源的统一接入 ----------
  // 三个查询接口均缓存优先；miss 走原计算逻辑回源并写回缓存。
  // stats 与 summary 共享同一缓存 key（stats 完整快照），summary 从快照投影派生。
  const startAll = process.hrtime.bigint();

  /** 回源计算 stats 完整快照（纯函数，缓存解耦） */
  function computeStatsSnapshot() {
    const filtered = filterByRange(DEMO_DATA, query);
    if (filtered === null) {
      const err = new Error("invalid-date");
      err.code = "BAD_DATE";
      throw err;
    }
    return buildStats(filtered, { dimension: query.dimension || "category" });
  }

  /** 分层处置：缓存 miss 后回源异常时，若键存在旧值则降级返回旧值 + stale */
  async function withCache({ key, compute, ttl, diagBase, derive }) {
    try {
      const hit = await serveWithCache({
        cache,
        key,
        compute,
        ttl,
        diag: { ...diagBase, dataVersion },
        versionNow: () => dataVersion,
      });
      // stale（版本号竞态丢弃写回）或 redis-down 等真实结果直接返回
      return { ok: true, value: derive(hit.value), cache: hit.cache };
    } catch (err) {
      if (err && err.code === "BAD_DATE") {
        const elapsedMs = Number(process.hrtime.bigint() - startAll) / 1e6;
        logRequest({ ...diagBase, cacheKey: key, cache: "miss", status: 400, elapsedMs, redisError: null });
        return { ok: false, status: 400, body: { error: "参数错误", message: "from/to 必须是 YYYY-MM-DD 格式的日期" } };
      }
      // 回源计算异常：尝试降级返回键内旧值（即使已过期，STALE-IF-ERROR）
      try {
        const staleRaw = await cache.get(key);
        if (staleRaw !== null) {
          const staleVal = JSON.parse(staleRaw);
          const elapsedMs = Number(process.hrtime.bigint() - startAll) / 1e6;
          logRequest({ ...diagBase, cacheKey: key, cache: "stale", status: 200, elapsedMs, returnedStale: true, redisError: err.message });
          return { ok: true, value: derive(staleVal), cache: "stale", returnedStale: true };
        }
      } catch (_) {
        /* 回源与降级都失败则落 500 */
      }
      const elapsedMs = Number(process.hrtime.bigint() - startAll) / 1e6;
      logRequest({ ...diagBase, cacheKey: key, cache: "miss", status: 500, elapsedMs, redisError: err.message });
      return { ok: false, status: 500, body: { error: "internal server error" } };
    }
  }

  try {
    // ---- 统计汇总接口（缓存优先）----
    if (pathname === "/api/stats" && req.method === "GET") {
      const key = buildCacheKey("stats", query, dataVersion);
      if (!key) {
        return sendJSON(res, 400, {
          error: "参数错误",
          message: "from/to 必须是 YYYY-MM-DD 格式的日期",
        });
      }
      const diagBase = { method: req.method, path: pathname, query };
      const out = await withCache({
        key,
        compute: computeStatsSnapshot,
        ttl: TTL.STATS,
        diagBase,
        derive: (stats) => ({ ok: true, stats }),
      });
      if (!out.ok) return sendJSON(res, out.status, out.body);
      return sendJSON(res, 200, out.value);
    }

    // ---- 汇总概览接口（KPI 卡片，缓存优先 + 从 stats 快照派生）----
    if (pathname === "/api/summary" && req.method === "GET") {
      const key = buildCacheKey("summary", query, dataVersion);
      if (!key) {
        return sendJSON(res, 400, {
          error: "参数错误",
          message: "from/to 必须是 YYYY-MM-DD 格式的日期",
        });
      }
      const diagBase = { method: req.method, path: pathname, query };
      const out = await withCache({
        key,
        compute: computeStatsSnapshot,
        ttl: TTL.STATS,
        diagBase,
        derive: (stats) => ({
          ok: true,
          summary: {
            recordCount: stats.totals.records,
            totalValue: stats.totals.sum,
            avgValue: stats.totals.avg,
            minValue: stats.totals.min,
            maxValue: stats.totals.max,
            dimensions: Object.keys(stats.byDimension),
            range: { from: query.from || null, to: query.to || null },
          },
        }),
      });
      if (!out.ok) return sendJSON(res, out.status, out.body);
      return sendJSON(res, 200, out.value);
    }

    // ---- 原始演示数据（缓存优先）----
    if (pathname === "/api/data" && req.method === "GET") {
      const key = buildCacheKey("data", query, dataVersion);
      const diagBase = { method: req.method, path: pathname, query };
      const out = await withCache({
        key,
        compute: () => DEMO_DATA,
        ttl: TTL.DATA,
        diagBase,
        derive: (data) => ({ ok: true, data }),
      });
      if (!out.ok) return sendJSON(res, out.status, out.body);
      return sendJSON(res, 200, out.value);
    }

    // ---- 静态资源 ----
    if (req.method === "GET" || req.method === "HEAD") {
      const abs = resolveStatic(pathname);
      if (!abs) return sendJSON(res, 403, { error: "forbidden" });
      try {
        const body = await readFile(abs);
        res.writeHead(200, {
          "Content-Type": contentTypeFor(abs),
          "Content-Length": body.length,
        });
        return res.end(req.method === "HEAD" ? undefined : body);
      } catch (err) {
        if (err && err.code === "ENOENT") {
          return sendJSON(res, 404, { error: "not found", path: pathname });
        }
        throw err;
      }
    }

    // ---- 其他方法 ----
    sendJSON(res, 405, { error: "method not allowed", method: req.method });
  } catch (err) {
    console.error("[server] 处理请求出错:", err);
    if (!res.headersSent) {
      sendJSON(res, 500, { error: "internal server error" });
    }
  }
}

// ---------- 启动 ----------
const DEFAULT_PORT = 8080;

function readPortFromArgs(argv) {
  const idx = argv.indexOf("--port");
  if (idx !== -1 && argv[idx + 1]) {
    const p = Number(argv[idx + 1]);
    if (Number.isInteger(p) && p > 0 && p < 65536) return p;
  }
  return DEFAULT_PORT;
}

const port = readPortFromArgs(process.argv.slice(2));

async function bootstrap() {
  // 初始化缓存层（memory 后端零依赖；redis 后端未来接入）
  try {
    cache = await createCache();
    console.log(
      JSON.stringify({
        ts: new Date().toISOString(),
        level: "info",
        msg: `[dashboard] 缓存层就绪（backend=${cache.backend}）`,
      })
    );
  } catch (err) {
    // 缓存初始化失败不阻断服务：直接降级为无缓存直查
    cache = null;
    console.warn(
      JSON.stringify({
        ts: new Date().toISOString(),
        level: "warn",
        msg: `[dashboard] 缓存层初始化失败，将降级为直查模式: ${err.message}`,
      })
    );
  }

  const server = http.createServer(handleRequest);

  // 优雅退出：释放缓存连接
  const shutdown = () => {
    console.log("\n[dashboard] 正在停止…");
    server.close(async () => {
      if (cache && typeof cache.quit === "function") {
        try {
          await cache.quit();
        } catch (_) {
          /* 忽略关闭异常 */
        }
      }
      process.exit(0);
    });
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);

  server.listen(port, "127.0.0.1", () => {
    console.log(`[dashboard] 看板服务已启动`);
    console.log(`  前端页面:  http://127.0.0.1:${port}/`);
    console.log(`  统计接口:  http://127.0.0.1:${port}/api/stats`);
    console.log(`  概览接口:  http://127.0.0.1:${port}/api/summary`);
    console.log(`  数据接口:  http://127.0.0.1:${port}/api/data`);
    console.log(`  （Ctrl+C 停止）`);
  });
}

bootstrap().catch((err) => {
  console.error("[dashboard] 启动失败:", err);
  process.exit(1);
});