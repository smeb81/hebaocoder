// 贪吃蛇单元 + 端到端测试（全局 Playwright 无头 Chromium 加载真实 index.html）
// 依赖页面暴露的 window.__snake__ 测试钩子，可确定性验证各分支逻辑。
require('child_process');
const { chromium } = require(require('child_process').execSync('npm root -g').toString().trim() + '/playwright');
const path = require('path');

(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage();
  const errors = [];
  page.on('console', m => { if (m.type() === 'error') errors.push('console.error: ' + m.text()); });
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));

  const url = 'file:///' + path.join(__dirname, '..', 'snake-game', 'index.html').replace(/\\/g, '/');
  await page.goto(url);

  const S = () => page.evaluate(() => window.__snake__.state());
  const call = (fn, arg) => page.evaluate(([f, a]) => window.__snake__[f](a), [fn, arg]);
  const step = () => page.evaluate(() => window.__snake__.stepOnce());

  let pass = true;
  const T = (name, cond, extra) => {
    const ok = !!cond;
    console.log((ok ? '  OK  ' : '  FAIL') + ' ' + name + (extra !== undefined ? '  [' + extra + ']' : ''));
    if (!ok) pass = false;
  };
  const noJsErrors = () => errors.length === 0;

  // 重置到一个干净初始：蛇 [(5,5),(4,5),(3,5)] 朝右
  async function fresh() {
    await call('setSnake', [{ x: 5, y: 5 }, { x: 4, y: 5 }, { x: 3, y: 5 }]);
    await call('setDir', { x: 1, y: 0 });
    await call('setFood', { x: 8, y: 5 }); // 正前方右侧 3 格
  }

  // ========== 单元级：确定性分支验证 ==========
  console.log('— 单元级：吃食物 / 蛇变长 —');
  await fresh();
  await step(); // 头到 (6,5) 没吃到
  let st = await S();
  T('未吃到时蛇身长度不变', st.snake.length === 3, 'len=' + st.snake.length);
  T('未吃到时分数不变', st.score === 0, 'score=' + st.score);

  await step(); await step(); // 头到 (7,5)(8,5)
  st = await S();
  T('吃到食物后蛇变长（+1 节）', st.snake.length === 4, 'len=' + st.snake.length + ' head=' + st.snake[0].x + ',' + st.snake[0].y);
  T('吃到食物后分数 +1', st.score === 1, 'score=' + st.score);
  T('吃到食物后蛇头落在食物位置', st.snake[0].x === 8 && st.snake[0].y === 5);

  console.log('— 单元级：撞墙消耗一条命并回出生点 —');
  await call('reset');                       // lives=3（重置满命）
  await call('setSnake', [{ x: 19, y: 5 }, { x: 18, y: 5 }]);
  await call('setDir', { x: 1, y: 0 });
  await call('setFood', { x: 0, y: 0 }); // 食物放别处
  await step(); // 撞 x=20 的墙
  st = await S();
  T('第一次撞墙只扣一条命（lives 3→2）且游戏不结束', st.gameOver === false && st.lives === 2,
    'lives=' + st.lives + ' gameOver=' + st.gameOver);
  T('扣命后蛇回到出生点(4,10)并朝右', st.snake[0].x === 4 && st.snake[0].y === 10 && st.dir.x === 1,
    'head=' + st.snake[0].x + ',' + st.snake[0].y);

  console.log('— 单元级：命用完撞墙才结束 —');
  await call('setLives', 1);
  await call('setSnake', [{ x: 19, y: 5 }, { x: 18, y: 5 }]);
  await call('setDir', { x: 1, y: 0 });
  await call('setFood', { x: 0, y: 0 }); // 食物放别处
  await step(); // 撞 x=20 的墙，命 1→0
  st = await S();
  T('命用完撞墙触发游戏结束', st.gameOver === true, 'gameOver=' + st.gameOver);

  console.log('— 单元级：禁止 180° 掉头 —');
  await fresh();
  // 当前 dir 向右，玩家按"左"→ nextDir 设为向左；step 应拒绝掉头，仍向右前进
  await call('setNextDir', { x: -1, y: 0 });
  await step();
  st = await S();
  T('向右移动时按左不会掉头（蛇头仍向右前进）', st.snake[0].x === 6 && st.snake[0].y === 5,
    'head=' + st.snake[0].x + ',' + st.snake[0].y);

  console.log('— 单元级：撞到自己 —');
  // 构造一个蛇身形成环，头下一步会撞到身体
  await call('setSnake', [{ x: 2, y: 2 }, { x: 3, y: 2 }, { x: 3, y: 3 }, { x: 2, y: 3 }]);
  await call('setDir', { x: 0, y: 1 }); // 头 (2,2) 向下
  await call('setFood', { x: 0, y: 1 });
  await step(); // 头到 (2,3)，撞到自己
  st = await S();
  T('咬到自己触发游戏结束', st.gameOver === true, 'gameOver=' + st.gameOver);

  console.log('— 单元级：填满棋盘通关 —');
  // 构造：蛇占满除 {1,5} 外所有格子，蛇头在 {0,5}，食物在正前方 {1,5}，
  // 头向右一步即可吃到唯一空位而无自撞，随后棋盘占满 → 通关
  const fullSnake = [];
  for (let y = 0; y < 20; y++) {
    for (let x = 0; x < 20; x++) {
      if (x === 1 && y === 5) continue;      // 食物位（唯一空格）
      if (x === 0 && y === 5) continue;      // 蛇头位
      fullSnake.push({ x, y });
    }
  }
  // 蛇头必须排在数组首位
  fullSnake.unshift({ x: 0, y: 5 });
  await call('setSnake', fullSnake);
  await call('setDir', { x: 1, y: 0 });
  await call('setFood', { x: 1, y: 5 });
  await step(); // 头移到 (1,5) 吃掉 → 占满 → win
  st = await S();
  const winTitle = await page.textContent('#overlay-title');
  T('填满最后一个格子后通关', st.gameOver === true && winTitle.includes('通关'), winTitle);

  // ========== 端到端：真实浏览器交互（冒烟） ==========
  console.log('— 端到端：真实交互 —');
  await page.evaluate(() => localStorage.removeItem('snake-high'));
  await page.reload();
  await page.waitForSelector('#overlay', { state: 'visible' });
  T('页面重载无 JS 错误', noJsErrors());

  await page.click('#start-btn');
  await page.waitForSelector('#overlay', { state: 'hidden' });
  await page.waitForTimeout(60);
  T('点击开始后游戏启动且界面隐藏', noJsErrors());

  // 空格暂停
  await page.keyboard.press('Space');
  await page.waitForTimeout(30);
  const pausedTitle = await page.textContent('#overlay-title');
  T('空格键暂停并显示暂停层', pausedTitle.includes('暂停'), pausedTitle);
  await page.keyboard.press('Space'); // 恢复

  // 方向按钮
  await page.click('[data-dir="down"]');
  await page.click('[data-dir="right"]');
  await page.click('[data-dir="up"]');
  await page.waitForTimeout(150);
  T('方向按钮点击全部无 JS 错误', noJsErrors());

  // 真实 tick 循环吃食物：先清空最高分并全新开局（running=true），
  // 再在单次原子 evaluate 内注入蛇+方向+食物，让真实 tick 循环（130ms/步）跑过去撞上食物
  await page.evaluate(() => localStorage.removeItem('snake-high'));
  await page.reload();
  await page.waitForSelector('#overlay', { state: 'visible' });
  await page.click('#start-btn');   // start() 会 reset() 并启动 tick 循环
  await page.waitForTimeout(40);
  await page.evaluate(() => {
    const s = window.__snake__;
    s.setSnake([{ x: 4, y: 10 }, { x: 3, y: 10 }, { x: 2, y: 10 }]); // 蛇头在 (4,10)
    s.setDir({ x: 1, y: 0 });
    s.setFood({ x: 7, y: 10 }); // 正前方第三格
  });
  const scoreBefore = await page.textContent('#score');
  await page.waitForTimeout(500);             // 真实 tick 跑 3-4 步撞上食物
  const scoreAfter = await page.textContent('#score');
  const stTt = await S();
  T('真实 tick 循环吃到食物后分数上涨', parseInt(scoreAfter) === parseInt(scoreBefore) + 1,
    scoreBefore + '->' + scoreAfter);
  T('真实 tick 循环吃到食物后蛇变长', stTt.snake.length >= 4, 'len=' + stTt.snake.length);
  T('真实 tick 循环全程无 JS 错误', noJsErrors());

  // 通过钩子先得分(>0)再撞墙判负，验证最高分持久化
  await page.evaluate(() => localStorage.removeItem('snake-high'));   // 清空，让 high=0
  await page.reload();
  await page.waitForSelector('#overlay', { state: 'visible' });
  await call('reset');
  await call('setSnake', [{ x: 5, y: 5 }, { x: 4, y: 5 }]);
  await call('setDir', { x: 1, y: 0 });
  await call('setFood', { x: 6, y: 5 }); // 正前方，先吃一份得分
  await step(); // 吃到 → score=1

  // 只剩 1 条命，再转向下，一路到 y=20 撞墙（命用完）判负
  await call('setLives', 1);
  await call('setDir', { x: 0, y: 1 });
  await page.evaluate(() => { window.__snake__.setFood({ x: 0, y: 0 }); });
  for (let i = 0; i < 20; i++) await step();
  const overlayAfterOver = await page.isVisible('#overlay');
  const overTitle = await page.textContent('#overlay-title');
  const highEl = await page.textContent('#high');
  const stored = await page.evaluate(() => localStorage.getItem('snake-high'));
  const finalScore = await page.textContent('#score');
  T('游戏结束后弹出结束界面', overlayAfterOver && overTitle.includes('游戏结束'), overTitle);
  T('本局得分 > 0 以便写入最高分', parseInt(finalScore) > 0, 'score=' + finalScore);
  T('最高分已写回本地存储', stored !== null && parseInt(stored) >= 1, 'stored=' + stored);
  T('页面上最高分显示一致', highEl === stored, 'high=' + highEl);

  // 全程无 JS 错误兜底
  T('全程页面控制台无错误', noJsErrors(), errors.join(' | ').slice(0, 120));

  console.log('\n======== ' + (pass ? '全部测试通过 ✔' : '存在失败项 ✘') + ' ========');
  await browser.close();
  process.exit(pass ? 0 : 1);
})();