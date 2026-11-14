import { Job } from '../../src/queue/job.mjs';
import { TaskQueue } from '../../src/queue/queue.mjs';

// 复现A：全部 job 失败 + 并发，重试任务是否被"遗弃"提前退出
async function reproA() {
  const q = new TaskQueue({ maxRetries: 2 });
  q.enqueue(new Job({ id: 'j1', payload: {} }));
  q.enqueue(new Job({ id: 'j2', payload: {} }));
  const handler = async () => { throw new Error('always fail'); };
  const r = await q.process(handler, { concurrency: 2 });
  console.log('[A] result:', JSON.stringify(r));
  console.log('[A] stats :', JSON.stringify(q.stats()));
  console.log('[A] jobs  :', q.toJSON().map(j => `${j.id}:retries=${j.retries},status=${j.status}`));
}

// 复现B：重试放回队尾后 FIFO 顺序被破坏
async function reproB() {
  const q = new TaskQueue({ maxRetries: 1 });
  q.enqueue(new Job({ id: 'a', payload: { n: 1 } }));
  q.enqueue(new Job({ id: 'f', payload: { n: 1, fail: true } })); // 中间一个失败
  q.enqueue(new Job({ id: 'c', payload: { n: 1 } }));
  const order = [];
  const handler = async (job) => {
    order.push(job.id + ':' + (job.runCount = (job.runCount || 0) + 1));
    if (job.payload.fail) throw new Error('fail');
  };
  await q.process(handler, { concurrency: 1 });
  console.log('[B] 执行顺序:', order.join(' -> '));
}

// 复现C：concurrency 大过任务数，多个 worker 是否会"空转抢 null"后提前退出导致任务被跳过
async function reproC() {
  const q = new TaskQueue({ maxRetries: 0 });
  q.enqueue(new Job({ id: 'x', payload: {} }));
  const ran = [];
  const handler = async (job) => { ran.push(job.id); };
  const r = await q.process(handler, { concurrency: 5 });
  console.log('[C] processed:', JSON.stringify(r), 'ran:', ran);
}

// 复现D：job.run 可重入（done 后再次 run 不报错）
async function reproD() {
  const job = new Job({ id: 'r', payload: {} });
  const handler = async () => { /**/ };
  await job.run(handler);
  await job.run(handler);
  console.log('[D] 连续 run 两次，状态:', job.status);
}

// 复现E：fib 精度溢出（>2^53）
async function reproE() {
  const { fibonacci } = await import('./src/fib.mjs');
  const f79 = fibonacci(79);
  const f80 = fibonacci(80);
  console.log('[E] fib(79)=', f79, ' Number.isSafeInteger:', Number.isSafeInteger(f79));
  console.log('[E] fib(80)=', f80, ' 精度不再精确（真实值 23416728348467685）');
}

// 复现F：stringStats 对非字符串/number
async function reproF() {
  const mod = await import('./src/stringStats.mjs');
  try { console.log('[F] countWords(undefined):', mod.countWords(undefined)); }
  catch (e) { console.log('[F] countWords(undefined) 抛错:', e.message); }
}

// 复现G：calc.add 非数字
async function reproG() {
  const { add, sub, mul, div } = await import('./src/calc.mjs');
  console.log('[G] add("a",1)=', add('a', 1));
  console.log('[G] sub(5,"3")=', sub(5, '3'));
  console.log('[G] div(1, NaN)=', div(1, NaN), '（分母NaN 不触发除零校验）');
  console.log('[G] div(1, -0)=', div(1, -0), '（-0 不触发除零校验）');
}

// 复现H：isPalindrome 非字符串 & 含代理对（emoji）
async function reproH() {
  const { isPalindrome } = await import('./src/isPalindrome.mjs');
  console.log('[H] isPalindrome(null):', (() => { try { return isPalindrome(null); } catch (e) { return '抛错:' + e.message; } })());
  // 代理对：'é' 用 e+combining accent，split 按 UTF-16 码元拆分
  console.log('[H] isPalindrome("a\u0301\u0301a") 视觉回文? ', isPalindrome('a\u0301\u0301a'), '（combining-mark 导致码元错位）');
}

// 复现I：kanban moveTask 同列浅拷贝返回原对象
async function reproI() {
  const { parseBoard } = await import('./src/kanban/parser.mjs');
  const { moveTask } = await import('./src/kanban/board.mjs');
  const b = parseBoard('## Todo\n\n- [ ] 任务A\n');
  const b2 = moveTask(b, '任务A', 'Todo'); // 同列移动
  console.log('[I] 同列移动返回原对象引用相同:', b === b2);
}

// 复现J：cart.addItem 价格非数字
async function reproJ() {
  const { createCart, addItem, totalPrice } = await import('./src/shop/cart.mjs');
  try {
    const c = addItem(createCart(), { id: 'x', name: 'X', price: 'abc', qty: 2 });
    console.log('[J] 价格传字符串 "abc": totalPrice=', totalPrice(c), '（未抛错，字符串拼接得到 NaN）');
  } catch (e) { console.log('[J] 抛错:', e.message); }
}

// 慢：重试互相占用 worker 的阻塞场景——省略，parseBoard 游离任务验证
async function reproK() {
  const { parseBoard } = await import('./src/kanban/parser.mjs');
  // 游离任务文本（无列），应在首个 ## 之后的游离文本被忽略
  const b = parseBoard('## Todo\n\n- [x] 完成的任务\n\n游离段落\n\n- [ ] 无标题段落下的任务\n');
  console.log('[K] columns:', JSON.stringify(b, null, 1));
}

async function main() {
  await reproA();
  console.log('---');
  await reproB();
  console.log('---');
  await reproC();
  console.log('---');
  await reproD();
  console.log('---');
  await reproE();
  console.log('---');
  await reproF();
  console.log('---');
  await reproG();
  console.log('---');
  await reproH();
  console.log('---');
  await reproI();
  console.log('---');
  await reproJ();
  console.log('---');
  await reproK();
}
main();