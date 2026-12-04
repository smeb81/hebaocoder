/**
 * 迷你任务队列（TaskQueue）模块
 *
 * 【并发模型说明】
 * ----------------------------------------------------------------------
 * 本实现采用「固定大小工人池 + FIFO 等待队列」的协作式并发模型：
 *
 *  1. 所有入队的 Job 保存在一个 FIFO 队列（_queue 数组）中。
 *  2. process(handler, {concurrency}) 启动时创建 concurrency 个「工人」，
 *     每个工人是一个 async 循环：反复调用 _pump() → dequeue() 取出头部
 *     Job → await job.run(handler) → 释放额度，直到队列清空。
 *  3. 任一时刻最多只有 concurrency 个 Job 处于 running 状态；
 *     其余 Job 全部处于 pending，在 FIFO 中等待。
 *  4. 单个 Job 失败时，若其 retries < maxRetries（默认 2），则将其重新
 *     push 回队尾等待下一轮调度（自动重试）；否则保持 failed 状态出队。
 *     超时失败（Job 设置了 timeoutMs 且执行超过时长）与普通失败走同一套
 *     重试策略：retries 照算、超限后终态为 failed，lastError.message 含
 *     "timed out"，便于上游区分超时与业务异常。
 *  5. process() 返回的 Promise 在所有 Job 都到达 done 或 failed 终态后
 *     resolve；任一工人抛出的同步异常都会被捕获并记为对应 Job 的 failed，
 *     不会传播到其他工人或卡死队列。
 *  6. 所有状态切换均发生在 await job.run() 之后，保证同一时刻只有
 *     running 的 Job 会被再次竞争调度，天然避免了竞态。
 * ----------------------------------------------------------------------
 *
 * @module queue
 */

import { Job } from './job.mjs';

/**
 * 迷你任务队列
 */
class TaskQueue {
  /**
   * @param {object} [options]             构造参数
   * @param {number} [options.maxRetries]  单个 Job 最大重试次数（默认 2）
   */
  constructor({ maxRetries = 2 } = {}) {
    /** @type {Job[]} FIFO 等待队列 */
    this._queue = [];
    /** @type {Map<string, Job>} 按 id 索引的 Job 表（含所有已入队 Job） */
    this._jobs = new Map();
    /** 最大自动重试次数 */
    this.maxRetries = maxRetries;
    /** 是否正在运行 process()（防止并发调用） */
    this._processing = false;
  }

  /**
   * 入队一个 Job。若 id 重复则抛错。
   * @param {Job} job 待入队的任务
   * @returns {TaskQueue} 支持链式调用
   */
  enqueue(job) {
    if (!(job instanceof Job)) {
      throw new Error('TaskQueue.enqueue: 仅接受 Job 实例');
    }
    if (this._jobs.has(job.id)) {
      throw new Error(`TaskQueue.enqueue: 重复 id "${job.id}"`);
    }
    this._jobs.set(job.id, job);
    this._queue.push(job);
    return this;
  }

  /**
   * 出队（FIFO）：取出并返回队首 Job。
   * 空队列返回 undefined。
   * @returns {Job|undefined} 队首 Job
   */
  dequeue() {
    return this._queue.shift();
  }

  /**
   * 当前队列长度（尚未被工人取走的 Job 数）。
   * @returns {number} 队列长度
   */
  get size() {
    return this._queue.length;
  }

  /**
   * 取出下一个可调度的 Job：
   * 从头扫描 FIFO，跳过 failed 终态 Job，返回首个 pending 的 Job。
   * 该方法保证 done 的 Job 不会被再次调度。
   * @returns {Job|null} 可调度的 Job 或 null
   * @private
   */
  _nextSchedulable() {
    while (this._queue.length > 0) {
      const job = this._queue.shift();
      if (job.status === 'pending') {
        return job;
      }
      // failed / done 的 Job 直接丢弃，不再回到队列
    }
    return null;
  }

  /**
   * 处理一个 Job：调用 job.run(handler)，失败时按策略决定是否重新入队。
   * 所有异常均被捕获，不会向上抛出。
   * @param {Job} job     当前 Job
   * @param {(job: Job) => Promise<void>|void} handler 业务 handler
   * @returns {Promise<void>}
   * @private
   */
  async _processOne(job, handler) {
    try {
      const result = await job.run(handler);
      if (!result.ok) {
        // 失败且仍可重试：放回队尾，等待下一轮调度
        if (job.retries <= this.maxRetries) {
          job.status = 'pending'; // 复位以便再次被调度
          this._queue.push(job);
        }
        // retries > maxRetries：保持 failed 终态，出队
      }
    } catch (error) {
      // 理论上 job.run 不会抛，这里做最后兜底
      job.status = 'failed';
      job.lastError = error instanceof Error ? error : new Error(String(error));
    }
  }

  /**
   * 单个工人的主循环：不断取出下一个可调度 Job 并处理。
   * @param {(job: Job) => Promise<void>|void} handler 业务 handler
   * @returns {Promise<void>}
   * @private
   */
  async _worker(handler) {
    for (;;) {
      const job = this._nextSchedulable();
      if (job === null) {
        return; // 队列已无可调度 Job，工人退出
      }
      await this._processOne(job, handler);
    }
  }

  /**
   * 启动队列处理。并发上限由 concurrency 控制，失败自动重试至多 maxRetries 次。
   * 返回 Promise 在所有 Job 到达终态后 resolve。
   * @param {(job: Job) => Promise<void>|void} handler   业务 handler
   * @param {object} [options]                            运行参数
   * @param {number} [options.concurrency]                并发工人数量（默认 1）
   * @returns {Promise<{processed: number, succeeded: number, failed: number}>} 汇总结果
   */
  async process(handler, { concurrency = 1 } = {}) {
    if (this._processing) {
      throw new Error('TaskQueue.process: 队列已在运行中');
    }
    if (typeof handler !== 'function') {
      throw new Error('TaskQueue.process: handler 必须是函数');
    }
    if (!Number.isInteger(concurrency) || concurrency < 1) {
      throw new Error('TaskQueue.process: concurrency 必须为正整数');
    }
    this._processing = true;
    try {
      const workers = [];
      for (let i = 0; i < concurrency; i += 1) {
        workers.push(this._worker(handler));
      }
      await Promise.all(workers);
      const stats = this.stats();
      return {
        processed: stats.done + stats.failed,
        succeeded: stats.done,
        failed: stats.failed,
      };
    } finally {
      this._processing = false;
    }
  }

  /**
   * 返回各状态 Job 的计数。
   * @returns {{pending: number, running: number, done: number, failed: number}} 状态计数
   */
  stats() {
    const counts = { pending: 0, running: 0, done: 0, failed: 0 };
    for (const job of this._jobs.values()) {
      counts[job.status] += 1;
    }
    return counts;
  }

  /**
   * 便利方法：返回所有 Job 的 JSON 描述数组。
   * @returns {object[]} Job.toJSON() 数组
   */
  toJSON() {
    return [...this._jobs.values()].map((job) => job.toJSON());
  }
}

export { TaskQueue };
export default TaskQueue;
