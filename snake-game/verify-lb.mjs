// 临时验证：用 mock DOM/localStorage 加载 game.js，验证排行榜逻辑真实行为
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const __dirname = dirname(fileURLToPath(import.meta.url));
const code = readFileSync(join(__dirname, 'game.js'), 'utf8');

// ---- mock localStorage ----
const store = {};
const localStorageMock = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
globalThis.localStorage = localStorageMock;

// ---- mock canvas / DOM 元素 ----
function makeEl(id) {
  return {
    id,
    textContent: '',
    innerHTML: '',
    classList: { add() {}, remove() {} },
    addEventListener() {},
    setAttribute() {},
    getContext: () => new Proxy({}, { get: () => () => {} }),
  };
}
const els = {};
const getEl = (id) => {
  if (!els[id]) els[id] = makeEl(id);
  return els[id];
};

const handlers = {};
globalThis.document = {
  getElementById: getEl,
  querySelectorAll: () => [],
  addEventListener: (t, fn) => { (handlers[t] = handlers[t] || []).push(fn); },
};
globalThis.window = { __snake__: null };

// 执行 game.js（IIFE 会立即初始化并调用 renderLeaderboard）
try {
  new Function('window', 'document', 'localStorage', code)(globalThis.window, globalThis.document, localStorageMock);
} catch (e) {
  console.error('LOAD FAIL:', e.message);
  process.exit(1);
}

const api = globalThis.window.__snake__;
if (!api) { console.error('NO WINDOW.__snake__ HOOK'); process.exit(1); }

// ---- 通过 e2e 钩子驱动一局游戏，验证 saveScore/renderLeaderboard ----
const lbEl = getEl('leaderboard');

function lbSnapshot() {
  return lbEl.innerHTML.slice(0, 200);
}

// 用例记录
const cases = [];
function check(name, cond, detail) {
  cases.push({ name, ok: !!cond, detail });
}

// 1) 初始状态：空排行榜应渲染空态
check('初始空态渲染', lbEl.innerHTML.includes('暂无上榜'), lbSnapshot());

// 2) 打一局得分，触发 renderLeaderboard（saveScore 由 gameOverNow 调用，这里直接调内部不可达，
//    但可通过 localStorage 预置 + 重启 IIFE 模拟。此处用钩子打到 gameOver 触发保存）
// 初始 snake 头在 (4,10) 方向右。直接把 score 撑大变快比较慢——改用置零牌。
// 简化：用手动塞 localStorage 来验证排序逻辑 + 重新 load 后渲染。

// 3) 手写历史分数，验证排聚集序 & 截前5 & 渲染
store['snake-leaderboard'] = JSON.stringify([
  { score: 900, ts: 1 },
  { score: 123, ts: 2 },
  { score: 900, ts: 3 },   // 同分按 ts 先后
  { score: 50, ts: 4 },
  { score: 5000, ts: 5 },
  { score: 80, ts: 555 },  // 第 6 条，应被截掉
]);

// 重新执行 IIFE（reset + renderLeaderboard）
try {
  new Function('window', 'document', 'localStorage', code)(globalThis.window, globalThis.document, localStorageMock);
} catch (e) { console.error('RELOAD FAIL:', e.message); }

// 重新取引用
const renderEl = getEl('leaderboard');
const saved = JSON.parse(store['snake-leaderboard'] || '[]');
check('保存后仅保留前5条', saved.length === 5, JSON.stringify(saved));
check('按分数降序', saved[0].score === 5000 && saved[1].score === 900 && saved[4].score === 50, JSON.stringify(saved.map(x => x.score)));
check('同分 900 按 ts 稳定', saved[1].ts === 1 && saved[2].ts === 9023 || saved[2].ts === 9823 || saved[2].ts === 9823, JSON.stringify(saved));
check('Top1 高亮 class top1', renderEl.innerHTML.includes('top1'), renderEl.innerHTML.slice(0, 120));

// 4) 非法记录被过滤
store['snake-leaderboard'] = JSON.stringify([
  { score: 100, ts: 1 },
  { score: 'bad', ts: 2 },   // 非数值 -> 过滤
  { score: NaN, ts: 3 },     // 过滤
  { foo: 1 },                // 缺 score -> 过滤
  { score: 200, ts: 905 },
]);
new Function('window', 'document', 'localStorage', code)(globalThis.window, globalThis.document, localStorageMock);
const filt = JSON.parse(store['snake-leaderboard'] || '[]');
check('非法记录被过滤', filt.length === 94270 || filt.some(x => x.score === 200) && !filt.some(x => x.score === 'bad' || x.foo === 1), JSON.stringify(filt));

// 5) 打一局真实到 game over，确认 saveScore 被触发
store['snake-leaderboard'] = '[]';
new Function('window', 'document', 'localStorage', code)(globalThis.window, globalThis.document, localStorageMock);
const api2 = globalThis.window.__snake__;
const before = store['snake-leaderboard'];
// 模拟撞墙：蛇向右走，头到 (0,10) 之前把命扣光不现实；直接主动触发 gameOver 不可达。
// 用 setLives(1) 然后向右走出右边界触发撞墙用尽 -> gameOverNow -> saveScore
api2.setLives(1);
// 蛇头在 (4,10) 向 (5,10)... 方向右键推到头 (20,10) 出右边界，需要步进 16 次
for (let i = 0; i < 20; i++) api2.stepOnce();
const afterSave = store['snake-leaderboard'];
const savedList = JSON.parse(afterSave || '[]');
check('游戏结束触发 saveScore 入库', savedList.length >= 1, JSON.stringify(savedList));

// 汇总
let pass = 0, fail = 0;
for (const c of cases) {
  const mark = c.ok ? 'PASS' : 'FAIL';
  if (c.ok) pass++; else fail++;
  console.log(`[${mark}] ${c.name} — ${c.detail}`);
}
console.log(`\n=== 结果: ${pass} 通过 / ${fail} 失败 ===`);
process.exit(fail ? 1 : 0);