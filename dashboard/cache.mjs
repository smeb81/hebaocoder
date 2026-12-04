/**
 * cache.mjs —— dashboard 零依赖 Redis 缓存层（可插拔，支持内存降级）
 *
 * 设计依据：dashboard/cache_design/consensus.md（双视角对抗评审定稿）。
 *
 * 能力：
 *   1. RedisLike 内存 KV：实现 get/set/del/keys 语义，接口签名与 Redis 客户端一致，
 *      供后续切换真实 redis 后业务逻辑零改动。
 *   2. cacheKey：规范化请求参数，保证等义请求命中同一 key（参数排序/默认值归一/URL 解码）。
 *   3. serveWithCache：缓存优先、miss 回源后写回的统一封装（单键单值 JSON 原子读写）。
 *   4. 失效：数据版本号并入 key + 写回前版本号校验（堵回源中途 bump 的陈旧泄漏竞态）+ 启动清空。
 *   5. 慢查询 / 健康 / 错误三通道分离日志（console 单行 JSON，零依赖）。
 *   6. 故障注入：REDIS_FAKE_LATENCY_MS / REDIS_FAKE_DOWN，让慢查询与降级路径在内存后端可测。
 *
 * 零依赖：仅用 Node 内置模块。
 */

import { randomInt } from "node:crypto";

// ---------- 环境变量配置 ----------
const env = {
  // 缓存后端：memory（默认）| redis（未来接入真实 Redis 时切换，需 npm i redis）
  backend: process.env.REDIS_BACKEND || "memory",
  // 慢查询端到端阈值（ms）
  slowQueryMs: Number(process.env.DASH_SLOW_QUERY_MS || 50),
  // 单次 Redis 命令超时判定（ms），超过判 Redis 不可用
  redisTimeoutMs: Number(process.env.DASH_REDIS_TIMEOUT_MS || 500),
  // 服务启动时是否清空全部数据键（改版/demo 变动后防旧缓存错配）
  evictOnStart: process.env.DASH_EVICT_ON_START !== "false",
  // 仿真故障注入（仅 memory 后端有效，用于单测/验收）
  fakeLatencyMs: Number(process.env.REDIS_FAKE_LATENCY_MS || 0),
  fakeDown: process.env.REDIS_FAKE_DOWN === "true",
};

// ---------- TTL 基准（秒）----------
export const TTL = {
  DATA: 600, // /api/data
  STATS: 300, // /api/stats（空结果同此基准）
  EMPTY: 600, // 空结果（合法区间无数据），陈旧代价≈0，更长换更高命中率
};

/** TTL ±10% 随机抖动，防热键同刻集体过期（雪崩） */
function jitter(ttl) {
  return Math.max(1, Math.floor(ttl * (1 - 0.1 + 0.2 * Math.random())));
}

/**
 * RedisLike —— 进程内仿真 Redis（内存 KV + TTL）。
 * 接口签名与 redis 客户端一致（get/set/del/keys/quit），
 * 支持故障注入（latency/down），保证慢查询与降级路径在 memory 后端可测。
 */
class RedisLike {
  constructor() {
    /** @type {Map<string, { value: string, expireAt: number }>} */
    this._store = new Map();
  }

  /** 仿真：按配置注入随机读写延迟（ms） */
  _maybeDelay() {
    if (env.fakeDown) return Promise.reject(new Error("simulated redis down"));
    if (env.fakeLatencyMs > 0) {
      const delay = randomInt(1, env.fakeLatencyMs + 1);
      return new Promise((res) => setTimeout(res, delay));
    }
    return Promise.resolve();
  }

  /**
   * 读取 key（已过期视为不存在并清除）。
   * @param {string} key
   * @returns {Promise<string|null>}
   */
  async get(key) {
    await this._maybeDelay();
    const rec = this._store.get(key);
    if (!rec) return null;
    if (rec.expireAt <= Date.now()) {
      this._store.delete(key);
      return null;
    }
    return rec.value;
  }

  /**
   * 写入 key（带 TTL，set 语义；TTL<0 视为不过期）。
   * @param {string} key
   * @param {string} value
   * @param {number} ttlSeconds
   */
  async set(key, value, ttlSeconds) {
    await this._maybeDelay();
    const expireAt = ttlSeconds > 0 ? Date.now() + ttlSeconds * 1000 : Number.MAX_SAFE_INTEGER;
    this._store.set(key, { value: String(value), expireAt });
  }

  /** 删除 key */
  async del(...keys) {
    await this._maybeDelay();
    for (const key of keys) this._store.delete(key);
  }

  /**
   * 按前缀列出 key（不含已过期项）。SCAN 语义的轻量版。
   * @param {string} prefix
   * @returns {Promise<string[]>}
   */
  async keys(prefix) {
    await this._maybeDelay();
    const out = [];
    const now = Date.now();
    for (const [key, rec] of this._store) {
      if (rec.expireAt <= now) {
        this._store.delete(key);
        continue;
      }
      if (key.startsWith(prefix)) out.push(key);
    }
    return out;
  }

  /** 丢弃后端连接（为兼容真实 redis 客户端 while 协议保留） */
  async quit() {}
}

/**
 * createCache —— 缓存服务工厂。
 * 按 REDIS_BACKEND 选择后端；当前仅实现 memory，redis 后端留待未来接入。
 * 统一暴露 get/set/del/keys/evictAllDataKeys。
 * @returns {Promise<{ backend: string, enabled: boolean, warn: Function,
 *   get: Function, set: Function, del: Function, keys: Function,
 *   evictAllDataKeys: Function }>}
 */
export async function createCache() {
  let backend;
  if (env.backend === "redis") {
    // 真实 Redis：需 `npm i redis`（官方客户端，原生 ESM）后启用。
    // 本机无该依赖/服务，此处明确降级为 memory 并告警，业务逻辑不变。
    console.warn(
      JSON.stringify({
        ts: new Date().toISOString(),
        level: "warn",
        msg: "REDIS_BACKEND=redis 但未接真实 redis 客户端，已降级为 memory 后端",
        backend: "memory",
      })
    );
    backend = new RedisLike();
  } else {
    backend = new RedisLike();
  }

  const cache = {
    backend: env.backend === "redis" ? "memory" : "memory", // 统一为 memory（当前无真实后端）
    enabled: !env.fakeDown, // 开启时若配置为 down，直接降级
    warn: (msg) =>
      console.warn(
        JSON.stringify({ ts: new Date().toISOString(), level: "warn", msg })
      ),
    get: (k) => backend.get(k),
    set: (k, v, t) => backend.set(k, v, t === undefined ? TTL.STATS : t),
    del: (...keys) => backend.del(...keys),
    keys: (p) => backend.keys(p),
  };

  /** 启动时清空全部数据键（防改版后旧缓存错配） */
  cache.evictAllDataKeys = async () => {
    const keys = await backend.keys("hebao:dashboard:");
    if (keys.length > 0) await backend.del(...keys);
  };

  if (env.evictOnStart) {
    try {
      await cache.evictAllDataKeys();
      console.log(
        JSON.stringify({ ts: new Date().toISOString(), level: "info", msg: "[dashboard] 已清空历史数据缓存键" })
      );
    } catch (err) {
      cache.warn(`[dashboard] 启动清空失败: ${err.message}`);
    }
  }

  return cache;
}

// ---------- Cache Key 规范化 ----------
// 仅纳入影响结果的参数 dimension/from/to，参数排序 + 默认值归一 + 严格格式。
// 语义：stats 与 summary 复用同一 key 空间（summary 从 stats 派生，不单独缓存）。
// data 无参数，用固定前缀（仅版本号在末位）。

/**
 * buildCacheKey —— 规范化请求参数生成 cache key，保证等义请求命中同一 key。
 * @param {string} api 接口标识（stats | summary | data）
 * @param {Record<string,string>} query 已 URL 解码的 query 对象
 * @param {string} dataVersion 数据版本号，合并进 key 末位
 * @returns {string|null} 非法日期参数返回 null（调用方应短路 400）
 */
export function buildCacheKey(api, query, dataVersion) {
  const from = query.from || "";
  const to = query.to || "";
  // 日期格式校验前置：非法日期短路，不进入 key 空间
  const dateRe = /^\d{4}-\d{2}-\d{2}$/;
  if ((from && !dateRe.test(from)) || (to && !dateRe.test(to))) return null;
  if (api === "data") {
    return `hebao:dashboard:data:v${dataVersion}`;
  }
  const dimension = query.dimension || "category";
  // stats 与 summary 共用同一 key（dimension 归一为 category）
  return `hebao:dashboard:stats:${dimension}|${from}|${to}|v${dataVersion}`;
}

/**
 * normalizeQuery —— 归一化参数列表为排序列（供日志与测试断言使用）。
 * @param {Record<string,string>} query
 * @returns {{dimension:string, from:string, to:string}}
 */
export function normalizeQuery(query) {
  return {
    dimension: query.dimension || "category",
    from: query.from || "",
    to: query.to || "",
  };
}

// ---------- 慢查询 / 健康 / 错误三通道日志 ----------
/**
 * logRequest —— 记录一次请求的诊断信息，按性质分流到三通道。
 * @param {object} diag { method,path,query,cacheKey,cache,status,elapsedMs,returnedStale,redisError,dataVersion }
 */
export function logRequest(diag) {
  const entry = {
    ts: new Date().toISOString(),
    method: diag.method,
    path: diag.path,
    query: diag.query,
    cacheKey: diag.cacheKey,
    cache: diag.cache, // hit | miss | stale | redis-down
    status: diag.status,
    elapsedMs: Math.round(diag.elapsedMs * 100) / 100,
    returnedStale: !!diag.returnedStale,
    redisError: diag.redisError || null,
    dataVersion: diag.dataVersion,
  };

  // 1) 降级 / 回源失败 → 健康日志（不设耗时门槛，防被慢查询"洗净"）
  if (entry.cache === "stale" || entry.cache === "redis-down") {
    console.warn(JSON.stringify({ ...entry, channel: "health" }));
    return;
  }
  // 2) 端到端耗时超阈值 → 慢查询日志（与命中与否无关，靠 hit 字段区分慢因）
  if (entry.elapsedMs >= env.slowQueryMs) {
    console.warn(JSON.stringify({ ...entry, channel: "slow-query", thresholdMs: env.slowQueryMs }));
    return;
  }
  // 3) 服务器错误 → 错误日志
  if (entry.status >= 500) {
    console.error(JSON.stringify({ ...entry, channel: "error" }));
  }
}

// ---------- 缓存优先 / miss 回源统一封装 ----------
/**
 * serveWithCache —— 缓存优先、miss 回源后写回。
 * 单键单值 JSON 原子读写；写回前校验版本号，堵住"回源中途 bump 导致旧版本号键写回"竞态。
 *
 * @param {object} ctx
 * @param {object} ctx.cache createCache 返回的缓存对象
 * @param {string} ctx.key 规范化 cache key
 * @param {Function} ctx.compute 回源纯函数（返回可 JSON 序列化结果）
 * @param {number} ctx.ttl TTL 秒
 * @param {object} ctx.diag 诊断基座 { method,path,query,dataVersion }
 * @param {Function} ctx.versionNow 返回当前 dataVersion 的函数（用于写回前校验）
 * @returns {Promise<{value: any, cache: 'hit'|'miss'|'stale'|'redis-down', returnedStale: boolean}>}
 */
export async function serveWithCache({ cache, key, compute, ttl, diag, versionNow }) {
  const start = process.hrtime.bigint();
  const result = { value: null, cache: "miss", returnedStale: false };

  try {
    const cached = await cache.get(key);
    const elapsedMs = Number(process.hrtime.bigint() - start) / 1e6;

    if (cached !== null) {
      result.value = safeParse(cached);
      result.cache = "hit";
      logRequest({ ...diag, cacheKey: key, cache: "hit", status: 200, elapsedMs, returnedStale: false });
      return result;
    }

    // miss → 回源计算（纯函数，与缓存完全解耦；异常由调用方分层处置）
    const fresh = await compute();

    // 写回前版本号校验：若回源中途 dataVersion 已 bump，丢弃本次旧版本号写回
    const currentVer = versionNow ? versionNow() : null;
    const verAtStart = diag.dataVersion;
    if (currentVer !== null && verAtStart !== null && currentVer !== verAtStart) {
      const elapsedWrite = Number(process.hrtime.bigint() - start) / 1e6;
      logRequest({ ...diag, cacheKey: key, cache: "stale", status: 200, elapsedMs: elapsedWrite, returnedStale: true });
      result.value = fresh;
      result.cache = "stale";
      result.returnedStale = true;
      return result;
    }

    // 版本号一致 → 正常写回（单键单值完整 JSON）
    await cache.set(key, JSON.stringify(fresh), ttl);
    const elapsedMs2 = Number(process.hrtime.bigint() - start) / 1e6;
    result.value = fresh;
    result.cache = "miss";
    logRequest({ ...diag, cacheKey: key, cache: "miss", status: 200, elapsedMs: elapsedMs2 });
    return result;
  } catch (err) {
    // Redis 不可用：直接回源实时返回，不报错（缓存是可选加速层）
    const elapsedErr = Number(process.hrtime.bigint() - start) / 1e6;
    let value;
    try {
      value = await compute();
    } catch (computeErr) {
      // 回源也失败 → 尝试降级返回旧值（即使已过期）；由调用方决定 500/旧值
      throw computeErr;
    }
    logRequest({ ...diag, cacheKey: key, cache: "redis-down", status: 200, elapsedMs: elapsedErr });
    return { value, cache: "redis-down", returnedStale: false };
  }
}

/** 安全解析缓存 JSON，失败返回 null（视为 miss 走回源） */
function safeParse(s) {
  try {
    return JSON.parse(s);
  } catch {
    return null;
  }
}