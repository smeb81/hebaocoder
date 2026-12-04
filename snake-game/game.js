(() => {
  const canvas = document.getElementById('game');
  const ctx = canvas.getContext('2d');
  const scoreEl = document.getElementById('score');
  const highEl = document.getElementById('high');
  const livesEl = document.getElementById('lives');
  const overlay = document.getElementById('overlay');
  const overlayTitle = document.getElementById('overlay-title');
  const overlayText = document.getElementById('overlay-text');
  const startBtn = document.getElementById('start-btn');
  const wrap = document.getElementById('wrap');
  const lbEl = document.getElementById('leaderboard');

  // 网格：20 x 20，每格 20px
  const COLS = 20, ROWS = 20, CELL = 20;
  // 基础帧间隔 130ms；吃到食物后随得分逐级加快
  const TICK_MS = 130;
  const MIN_TICK = 60;          // 最快帧间隔下限
  const SPEED_DECAY = 3;        // 每得 1 分，帧间隔加快 3ms（分数越高越快）
  const COMBO_WINDOW = 9500;    // 连击窗口（ms）：窗口内再次吃到则连击 +1
  // 排行榜：localStorage 存前 5 名（JSON 数组 {score,ts}，降序,只留前 5）
  const LB_KEY = 'snake-leaderboard';
  const LB_MAX = 5;

  let snake = [];
  let dir = { x: 1, y: 0 };
  let nextDir = { x: 1, y: 0 };
  let food = null;
  let score = 0;
  let combo = 0;         // 当前连击数（连续在窗口内吃到食物）
  let maxCombo = 0;      // 本局最高连击
  let lives = 3;         // 剩余命数：撞墙消耗 1 条，用尽游戏结束
  let lastEat = 0;       // 上次吃到食物的时间戳
  let high = Number(localStorage.getItem('snake-high') || 0);
  highEl.textContent = high;

  let running = false;
  let paused = false;
  let gameOver = false;
  let timer = null;

  // ---- 排行榜 ----
  function loadScores() {
    try {
      const raw = JSON.parse(localStorage.getItem(LB_KEY) || '[]');
      if (!Array.isArray(raw)) return [];
      return raw
        .filter(function (r) { return r && typeof r.score === 'number' && Number.isFinite(r.score); })
        .sort(function (a, b) { return b.score - a.score || (a.ts || 0) - (b.ts || 0); })
        .slice(0, LB_MAX);
    } catch (e) { return []; }
  }

  function saveScore() {
    const list = loadScores();
    list.push({ score: score, ts: Date.now() });
    list.sort(function (a, b) { return b.score - a.score || (a.ts || 0) - (b.ts || 0); });
    var top = list.slice(0, LB_MAX);
    try { localStorage.setItem(LB_KEY, JSON.stringify(top)); } catch (e) {}
    renderLeaderboard();
  }

  function renderLeaderboard() {
    if (!lbEl) return;
    var list = loadScores();
    if (list.length === 0) {
      lbEl.innerHTML = '<li class="empty">暂无上榜，快来刷新纪录！</li>';
      return;
    }
    var html = '';
    for (var i = 0; i < list.length; i++) {
      var cls = i === 0 ? 'top1' : '';
      html += '<li class="' + cls + '"><span class="rank"></span><span class="lb-score">' + list[i].score + ' 分</span></li>';
    }
    lbEl.innerHTML = html;
  }

  // 吃到食物后的单次得分：基础 1 分 + 连击加成（第 N 连额外 +(N-1)）
  // 例：第1连 +1，第2连 +2，第3连 +3 ...（连击加成递增）
  function eatGain() {
    var n = combo > 1 ? combo : 1;
    return 1 + (n - 1);
  }

  // 当前帧间隔：随得分加速（分数越高越快），最低到 MIN_TICK
  function tickInterval() {
    return Math.max(MIN_TICK, TICK_MS - score * SPEED_DECAY);
  }

  function randomCell() {
    return { x: Math.floor(Math.random() * COLS), y: Math.floor(Math.random() * ROWS) };
  }

  function spawnFood() {
    var taken = new Set(snake.map(function (s) { return s.x + ',' + s.y; }));
    if (taken.size >= COLS * ROWS) return null; // 棋盘已满
    var cell;
    do { cell = randomCell(); } while (taken.has(cell.x + ',' + cell.y));
    return cell;
  }

  function reset() {
    snake = [
      { x: 4, y: 10 },
      { x: 3, y: 10 },
      { x: 2, y: 10 }
    ];
    dir = { x: 1, y: 0 };
    nextDir = { x: 1, y: 0 };
    score = 0;
    scoreEl.textContent = 0;
    combo = 0;
    maxCombo = 0;
    lastEat = 0;
    gameOver = false;
    lives = 3;
    updateLives();
    paused = false;
    food = spawnFood();
    draw();
  }

  function step() {
    // 应用方向（禁止 180° 掉头）
    if (!(nextDir.x === -dir.x && nextDir.y === -dir.y)) {
      dir = { x: nextDir.x, y: nextDir.y };
    }
    var head = { x: snake[0].x + dir.x, y: snake[0].y + dir.y };

    // 撞墙：消耗一条命（用尽才结束），否则回到出生点继续
    if (head.x < 0 || head.x >= COLS || head.y < 0 || head.y >= ROWS) {
      hitWall();
      return;
    }
    // 撞自己（吃到食物时尾部会移除，最后一节不算）
    var willEat = food && head.x === food.x && head.y === food.y;
    var bodyHit = snake.some(function (seg, i) {
      if (willEat && i === snake.length - 1) return false;
      return seg.x === head.x && seg.y === head.y;
    });
    if (bodyHit) return gameOverNow();

    snake.unshift(head);

    if (willEat) {
      // 连击结算：窗口内再次吃到则连击 +1，否则重新计 1 连
      var now = Date.now();
      if (now - lastEat <= COMBO_WINDOW) combo = combo + 1;
      else combo = 1;
      lastEat = now;
      if (combo > maxCombo) maxCombo = combo;

      score += eatGain();
      scoreEl.textContent = score;
      food = spawnFood();
      if (!food) {
        // 赢啦！整个棋盘被填满
        return win();
      }
    } else {
      snake.pop();
    }

    draw();
  }

  function updateLives() {
    if (livesEl) livesEl.textContent = lives;
  }

  // 撞墙处理：扣 1 条命；命未用尽则回到出生点继续（保留分数），命用完才结束
  function hitWall() {
    lives = lives - 1;
    updateLives();
    if (lives <= 0) {
      gameOverNow();
      return;
    }
    snake = [
      { x: 4, y: 10 },
      { x: 3, y: 10 },
      { x: 2, y: 10 }
    ];
    dir = { x: 1, y: 0 };
    nextDir = { x: 1, y: 0 };
    food = spawnFood();
    draw();
  }

  function gameOverNow() {
    running = false;
    gameOver = true;
    stop();
    if (score > high) {
      high = score;
      highEl.textContent = high;
      localStorage.setItem('snake-high', high);
    }
    overlayTitle.textContent = '游戏结束';
    overlayText.textContent = '撞到「墙/自己」啦！本局得分 ' + score + ' 分，最高连击 x' + maxCombo + '，再来一局？';
    showOverlay();
    saveScore();
  }

  function win() {
    running = false;
    gameOver = true;
    stop();
    if (score > high) {
      high = score;
      highEl.textContent = high;
      localStorage.setItem('snake-high', high);
    }
    overlayTitle.textContent = '通关！';
    overlayText.textContent = '你填满了整个棋盘，太强了！得分 ' + score + ' 分，最高连击 x' + maxCombo + '。';
    showOverlay();
    saveScore();
  }

  function start() {
    hideOverlay();
    reset();
    running = true;
    stopped = false;
    tick();
  }

  var stopped = false;
  function tick() {
    if (running && !paused) step();
    if (running) {
      timer = setTimeout(tick, tickInterval());
    } else {
      stopped = true;
    }
  }

  function stop() {
    if (timer) { clearTimeout(timer); timer = null; }
  }

  function togglePause() {
    if (!running || gameOver) return;
    paused = !paused;
    if (paused) {
      stop();
      overlayTitle.textContent = '暂停';
      overlayText.textContent = '按下空格或点击继续';
      showOverlay();
    } else {
      hideOverlay();
      tick();
    }
  }

  function showOverlay() {
    overlay.classList.remove('hidden');
  }

  function hideOverlay() {
    overlay.classList.add('hidden');
  }

  function setDirValue(d) {
    // 只记录玩家期望方向，step 时校验 180° 掉头
    nextDir = { x: d.x, y: d.y };
  }

  function draw() {
    ctx.fillStyle = '#0b1120';
    ctx.fillRect(0, 0, COLS * CELL, ROWS * CELL);

    // 网格线
    ctx.strokeStyle = 'rgba(148,163,184,0.07)';
    ctx.lineWidth = 1;
    for (var i = 1; i < COLS; i++) {
      ctx.beginPath(); ctx.moveTo(i * CELL, 0); ctx.lineTo(i * CELL, ROWS * CELL); ctx.stroke();
    }
    for (var j = 1; j < ROWS; j++) {
      ctx.beginPath(); ctx.moveTo(0, j * CELL); ctx.lineTo(COLS * CELL, j * CELL); ctx.stroke();
    }

    // 食物
    if (food) {
      ctx.fillStyle = '#f87171';
      ctx.fillRect(food.x * CELL + 2, food.y * CELL + 2, CELL - 4, CELL - 4);
    }

    // 蛇
    for (var k = snake.length - 1; k >= 0; k--) {
      var s = snake[k];
      ctx.fillStyle = k === 0 ? '#a3e635' : '#4ade80';
      ctx.fillRect(s.x * CELL + 1, s.y * CELL + 1, CELL - 2, CELL - 2);
    }
  }

  // ---- 输入：键盘（方向键 / WASD / 空格暂停） ----
  document.addEventListener('keydown', function (e) {
    var map = {
      ArrowUp: { x: 0, y: -1 },
      ArrowDown: { x: 0, y: 1 },
      ArrowLeft: { x: -1, y: 0 },
      ArrowRight: { x: 1, y: 0 },
      w: { x: 0, y: -1 }, W: { x: 0, y: -1 },
      s: { x: 0, y: 1 }, S: { x: 0, y: 1 },
      a: { x: -1, y: 0 }, A: { x: -1, y: 0 },
      d: { x: 1, y: 0 }, D: { x: 1, y: 0 }
    };
    if (e.key === ' ' || e.code === 'Space') {
      e.preventDefault();
      if (gameOver) return;
      if (!running) { start(); }
      else { togglePause(); }
      return;
    }
    var m = map[e.key];
    if (m) {
      e.preventDefault();
      setDirValue(m);
    }
  });

  // ---- 方向按钮 ----
  var dirBtns = document.querySelectorAll('[data-dir]');
  for (var bi = 0; bi < dirBtns.length; bi++) {
    dirBtns[bi].addEventListener('click', function () {
      var d = { up: { x: 0, y: -1 }, down: { x: 0, y: 1 }, left: { x: -1, y: 0 }, right: { x: 1, y: 0 } }[this.getAttribute('data-dir')];
      if (d) setDirValue(d);
    });
  }

  startBtn.addEventListener('click', start);

  // 初始绘制
  reset();
  renderLeaderboard();

  // ---- 测试钩子：e2e 通过 window.__snake__ 确定性驱动 ----
  window.__snake__ = {
    state: function () {
      return {
        snake: snake.map(function (s) { return { x: s.x, y: s.y }; }),
        dir: { x: dir.x, y: dir.y },
        nextDir: { x: nextDir.x, y: nextDir.y },
        food: food ? { x: food.x, y: food.y } : null,
        score: score,
        lives: lives,
        combo: combo,
        maxCombo: maxCombo,
        gameOver: gameOver,
        high: high
      };
    },
    stepOnce: function () { step(); },
    setSnake: function (arr) {
      snake = arr.map(function (s) { return { x: s.x, y: s.y }; });
      draw();
    },
    setDir: function (d) {
      dir = { x: d.x, y: d.y };
      nextDir = { x: d.x, y: d.y };
    },
    setNextDir: function (d) { nextDir = { x: d.x, y: d.y }; },
    setFood: function (f) {
      food = f && typeof f.x === 'number' ? { x: f.x, y: f.y } : null;
      draw();
    },
    setLives: function (n) {
      lives = typeof n === 'number' ? n : lives;
      updateLives();
    },
    reset: function () { reset(); }
  };
})();