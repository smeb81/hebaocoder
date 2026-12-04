/**
 * 任务单元（Job）模块
 *
 * 表示一个待执行的最小工作单元：携带类型与载荷，
 * 由外部传入的 handler 函数执行，自身负责状态机维护与异常捕获。
 *
 * 状态机：pending → running → done
 *                     ↘ failed（异常时，retries 累计 +1）
 *
 * @module job
 */

/** 合法的 Job 状态集合 */
const VALID_STATUSES = new Set(['pending', 'running', 'done', 'failed']);

/**
 * 超时错误：Job 运行时长超过 timeoutMs 时，用该错误作为 lastError，
 * 便于外部通过 error.message 是否含 "timed out" 识别超时失败。
 */
class JobTimeoutError extends Error {
  constructor(timeoutMs) {
    super(`timed out after ${timeoutMs}ms`);
    this.name = 'JobTimeoutError';
  }
}

/**
 * 任务单元
 */
class Job {
  /**
   * @param {object} options             构造参数
   * @param {string} options.id          任务唯一标识
   * @param {string} options.type        任务类型（如 'email'、'report'）
   * @param {*}      options.payload     任务载荷，原样传给 handler
   * @param {number} [options.timeoutMs] 单次执行超时（ms），超过按失败处理；
   *                                     缺省或 <= 0 表示不限制
   */
  constructor({ id, type, payload, timeoutMs }) {
    if (!id) {
      throw new Error('Job: id 不能为空');
    }
    this.id = id;
    this.type = type ?? 'generic';
    this.payload = payload ?? null;
    /** @type {'pending'|'running'|'done'|'failed'} */
    this.status = 'pending';
    /** 已消耗的重试次数（每次失败 +1） */
    this.retries = 0;
    /** 单次执行超时（ms），缺省/<=0 表示不限制 */
    this.timeoutMs = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : 0;
    /** 创建时间戳（ms） */
    this.createdAt = Date.now();
    /** 最近一次失败的错误对象（成功后清空） */
    this.lastError = null;
  }

  /**
   * 校验并修正非法状态（防御性编程，防止外部篡改）。
   * @param {string} status 目标状态
   * @returns {string} 合法状态
   * @private
   */
  _assertStatus(status) {
    if (!VALID_STATUSES.has(status)) {
      throw new Error(`Job: 非法状态 "${status}"`);
    }
    return status;
  }

  /**
   * 执行任务。同步或异步 handler 均可；异常被捕获，
   * 失败时 retries 自增并将状态置为 failed，不会向外抛出。
   * 若构造时指定了 timeoutMs 且执行时长超过它，同样按失败处理：
   * retries 照算、状态进 failed、lastError 为 JobTimeoutError（message 含 "timed out"）。
   *
   * @param {(job: Job) => Promise<void>|void} fn 业务 handler
   * @returns {Promise<{ok: boolean, error?: Error}>} 执行结果
   */
  async run(fn) {
    if (typeof fn !== 'function') {
      throw new Error('Job.run: handler 必须是函数');
    }
    this._assertStatus(this.status);
    this.status = 'running';
    this.lastError = null;
    try {
      // 构造一个「仅在超时时 reject」的 Promise，与 handler 结果做 race。
      let timeoutId = null;
      const timedOut = new Promise((_, reject) => {
        if (this.timeoutMs > 0) {
          timeoutId = setTimeout(() => {
            reject(new JobTimeoutError(this.timeoutMs));
          }, this.timeoutMs);
        }
      });
      try {
        await Promise.race([Promise.resolve().then(() => fn(this)), timedOut]);
      } finally {
        if (timeoutId !== null) {
          clearTimeout(timeoutId);
        }
      }
      this.status = 'done';
      return { ok: true };
    } catch (error) {
      this.retries += 1;
      this.status = 'failed';
      this.lastError = error instanceof Error ? error : new Error(String(error));
      return { ok: false, error: this.lastError };
    }
  }

  /**
   * 序列化为普通对象（剔除 lastError 中的循环引用风险，仅保留 message）。
   * @returns {object} 可 JSON 化的任务描述
   */
  toJSON() {
    return {
      id: this.id,
      type: this.type,
      payload: this.payload,
      status: this.status,
      retries: this.retries,
      createdAt: this.createdAt,
      error: this.lastError ? this.lastError.message : null,
    };
  }
}

export { Job };
export default Job;
