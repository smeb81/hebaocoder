/**
 * TaskQueue / Job 演示脚本
 *
 * 构造 20 个 Job，其中 5 个的 payload 会触发 handler 异常；
 * 以 concurrency = 3 运行 process()，结束后打印 stats()。
 *
 * @module demo
 */

import { Job } from './job.mjs';
import { TaskQueue } from './queue.mjs';

/** 模拟一个微延迟，便于观察并发上限的效果 */
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * 业务 handler：正常任务写入 processedAt；
 * payload.shouldFail 为 true 时抛错，用于触发重试与 failed 终态。
 * @param {Job} job 当前任务
 */
async function handler(job) {
  await sleep(10);
  if (job.payload && job.payload.shouldFail) {
    throw new Error(`模拟任务失败: ${job.id}`);
  }
  job.payload = {
    ...job.payload,
    processedAt: Date.now(),
  };
}

/** 示例：正常完成 + handler 死等触发超时（两条独立路径） */
async function mainTimeoutDemo() {
  console.log('\n========== 超时能力示例 ==========');

  // 1) 正常完成：handler 很快就结束，不触发超时
  const okQueue = new TaskQueue({ maxRetries: 2 });
  okQueue.enqueue(
    new Job({
      id: 'fast-ok',
      type: 'normal',
      payload: { n: 941 },
      timeoutMs: 1000, // 超时上限 1s
    }),
  );
  await okQueue.process(async () => {
    await sleep(10);
  });
  console.log('\n[正常完成示例] status=', okQueue.toJSON()[0].status);
  console.log(okQueue.stats());

  // 2) handler 死等触发超时：运行超过 300ms 即失败（不重试，便于观察）
  const slowQueue = new TaskQueue({ maxRetries: 0 });
  slowQueue.enqueue(
    new Job({
      id: 'stuck-timeout',
      type: 'stuck',
      payload: { n: 233 },
      timeoutMs: 300, // 超时上限 300ms
    }),
  );
  await slowQueue.process(async (job) => {
    // 死等 5s，远超 300ms，必然触发超时
    await sleep(5000);
    job.payload.done = true;
  });
  console.log('\n[超时失败示例] status=', slowQueue.toJSON()[0].status);
  console.log(slowQueue.stats());
  const stuck = slowQueue.toJSON()[0];
  console.log(`超时 Job: retries=${stuck.retries}, error=${stuck.error}`);
}

/** 主入口 */
async function main() {
  const queue = new TaskQueue({ maxRetries: 2 });

  for (let i = 1; i <= 20; i += 1) {
    const shouldFail = i <= 5;
    queue.enqueue(
      new Job({
        id: `job-${String(i).padStart(2, '0')}`,
        type: shouldFail ? 'unstable' : 'normal',
        payload: {
          seq: i,
          shouldFail,
        },
      }),
    );
  }

  console.log(`入队完成，待处理 Job 数: ${queue.size}`);

  const result = await queue.process(handler, { concurrency: 3 });

  console.log('\n===== process 返回结果 =====');
  console.log(result);

  console.log('\n===== stats() 状态统计 =====');
  console.log(queue.stats());

  console.log('\n===== failed Job 明细 =====');
  for (const job of queue.toJSON()) {
    if (job.status === 'failed') {
      console.log(`- ${job.id}: retries=${job.retries}, error=${job.error}`);
    }
  }
}

async function runAll() {
  await main();
  await mainTimeoutDemo();
}

runAll().catch((error) => {
  console.error('demo 运行失败:', error);
  process.exit(1);
});
