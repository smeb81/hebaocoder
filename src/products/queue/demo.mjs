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

main().catch((error) => {
  console.error('demo 运行失败:', error);
  process.exit(1);
});
