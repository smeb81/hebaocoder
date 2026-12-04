/**
 * app.js —— 数据看板前端渲染逻辑（原生 JS / ES module，零依赖）
 *
 * 职责：
 *   1. fetch('/api/stats') 拉取统计并按维度下发查询参数
 *   2. 渲染顶部四张汇总卡片（记录数 / 合计 / 平均 / 极值区间）
 *   3. 用 Canvas 2D 画每日趋势折线图（stats.trends.sum）
 *   4. 用 Canvas 2D 画按维度分组柱状图（stats.byDimension.sum）
 *   5. 数据为空时切换到占位空态并隐藏 canvas
 *
 * style.mjs / server.mjs 同款 JSDoc 风格注释，仅依赖浏览器内置 API。
 */

// ---------- DOM 引用 ----------
const countEl = document.getElementById("v-count");
const sumEl = document.getElementById("v-sum");
const avgEl = document.getElementById("v-avg");
const rangeEl = document.getElementById("v-range");
const trendCanvas = document.getElementById("trend-chart");
const dimCanvas = document.getElementById("dim-chart");
const trendEmpty = document.getElementById("trend-empty");
const dimEmpty = document.getElementById("dim-empty");
const dimSelect = document.getElementById("dimension-select");
const refreshBtn = document.getElementById("refresh-btn");

/** 图表绘制区域的留白（padding），避免坐标轴与刻度被裁掉 */
const CHART_PAD = { top: 28, right: 40, bottom: 40, left: 70 };

/**
 * 格式化大数字：超过 1 万显示 "x.x万"，否则保留原始整数值。
 * @param {number} value 原数值
 * @returns {string} 格式化后字符串
 */
function formatNumber(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  const abs = Math.abs(value);
  if (abs >= 10000) {
    const w = (value / 10000).toFixed(1).replace(/\.0$/, "");
    return `${w}万`;
  }
  return String(Math.round(value * 100) / 100);
}

/**
 * 绘制坐标轴的 Y 轴刻度线与标签（含横向网格线，便于读值）。
 * @param {CanvasRenderingContext2D} ctx 2D 上下文
 * @param {number} left    绘图区左边界
 * @param {number} top     绘图区上边界
 * @param {number} right   绘图区右边界（网格线延伸范围）
 * @param {number} bottom  绘图区下边界
 * @param {number} maxValue 数据最大值
 */
function drawYAxis(ctx, left, top, right, bottom, maxValue) {
  ctx.save();
  ctx.font = "12px sans-serif";
  ctx.fillStyle = "#94a3b8";
  ctx.strokeStyle = "rgba(148,163,184,0.25)";
  ctx.lineWidth = 1;

  // 刻度个数（4 格），上限取整
  const ticks = 4;
  const niceMax = niceCeil(maxValue);
  for (let i = 0; i <= ticks; i++) {
    const ratio = i / ticks;
    const y = bottom - ratio * (bottom - top);
    const label = Math.round(niceMax * ratio);

    // 横向网格线（从左边界延伸到右边界）
    ctx.beginPath();
    ctx.moveTo(left, y);
    ctx.lineTo(right, y);
    ctx.strokeStyle = "rgba(148,163,184,0.25)";
    ctx.lineWidth = 1;
    ctx.stroke();

    // Y 轴刻度文字
    ctx.fillStyle = "#94a3b8";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    ctx.fillText(formatNumber(label), left - 8, y);
  }

  // Y 轴主线
  ctx.beginPath();
  ctx.moveTo(left, top);
  ctx.lineTo(left, bottom);
  ctx.strokeStyle = "#475569";
  ctx.lineWidth = 1;
  ctx.stroke();
  ctx.restore();
}

/**
 * 计算一个"好看"的坐标轴上限，向上取整到 1/2/2.5/5×10^n 的整数。
 * @param {number} maxValue 原始最大值
 * @returns {number} 向上取整后的坐标轴上限
 */
function niceCeil(maxValue) {
  if (!maxValue || maxValue <= 0) return 1;
  const pow = Math.pow(10, Math.floor(Math.log10(maxValue)));
  const n = maxValue / pow;
  let factor = 1;
  if (n > 5) factor = 10;
  else if (n > 2) factor = 5;
  else if (n > 1) factor = 2;
  return factor * pow;
}

/**
 * 清理 canvas 并填充底色。
 * @param {HTMLCanvasElement} canvas 目标 canvas
 * @param {string} bg 底色（hex）
 */
function clearCanvas(canvas, bg) {
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  return ctx;
}

/**
 * 渲染汇总卡片。
 * @param {object} totals stats.totals（含 records/sum/avg/min/max）
 */
function renderCards(totals) {
  countEl.textContent = formatNumber(totals.records);
  sumEl.textContent = formatNumber(totals.sum);
  avgEl.textContent = formatNumber(totals.avg);
  // 极值区间：min ~ max；任一为 null（空数据）则显示 —
  const hasRange = totals.min !== null && totals.max !== null;
  rangeEl.textContent = hasRange
    ? `${formatNumber(totals.min)} ~ ${formatNumber(totals.max)}`
    : "—";
}

/**
 * 渲染每日趋势折线图（stats.trends 的 sum 字段）。
 * @param {object} stats /api/stats 返回的统计对象
 */
function renderTrend(stats) {
  const trends = stats.trends || [];
  // 空态处理：显示占位、隐藏 canvas
  if (trends.length === 0) {
    trendCanvas.hidden = true;
    trendEmpty.hidden = false;
    return;
  }
  trendEmpty.hidden = true;
  trendCanvas.hidden = false;

  const ctx = clearCanvas(trendCanvas, "#0f172a");
  const W = trendCanvas.width;
  const H = trendCanvas.height;
  const { left, top, right, bottom } = rectOf(CHART_PAD, W, H);

  // 数据准备
  const labels = trends.map((t) => t.date);
  const values = trends.map((t) => t.sum);
  const maxVal = niceCeil(Math.max(...values));

  // 坐标映射（x 依日期均匀分布；为避免除零，前置长度判断已保证 labels.length > 0）
  const innerW = right - left;
  const innerH = bottom - top;
  const stepX = innerW / Math.max(1, labels.length - 1);
  const xOf = (i) => left + i * stepX;
  const yOf = (v) => bottom - (v / maxVal) * innerH;

  drawYAxis(ctx, left, top, right, bottom, maxVal);
  drawXAxis(ctx, labels, left, right, bottom);

  // 折线主体
  ctx.save();
  ctx.beginPath();
  values.forEach((v, i) => {
    const x = xOf(i);
    const y = yOf(v);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = "#38bdf8";
  ctx.lineWidth = 2;
  ctx.stroke();

  // 数据点
  ctx.fillStyle = "#818cf8";
  values.forEach((v, i) => {
    ctx.beginPath();
    ctx.arc(xOf(i), yOf(v), 3, 0, Math.PI * 2);
    ctx.fill();
  });

  // 峰值标注（数据点上方显示数值）
  ctx.fillStyle = "#e2e8f0";
  ctx.font = "11px sans-serif";
  ctx.textAlign = "center";
  values.forEach((v, i) => {
    ctx.fillText(formatNumber(v), xOf(i), yOf(v) - 10);
  });
  ctx.restore();
}

/**
 * 绘制折线图的 X 轴（日期刻度，数据点多时隔一个显示标签避免太挤）。
 * @param {CanvasRenderingContext2D} ctx 上下文
 * @param {string[]} labels 日期数组
 * @param {number} left  绘图区左边界
 * @param {number} right 绘图区右边界
 * @param {number} bottom 绘图区下边界
 */
function drawXAxis(ctx, labels, left, right, bottom) {
  ctx.save();
  ctx.font = "12px sans-serif";
  ctx.fillStyle = "#94a3b8";

  const innerW = right - left;
  const stepX = innerW / Math.max(1, labels.length - 1);
  const skip = labels.length > 8 ? 2 : 1; // 数据点多时隔一个点显示标签

  for (let i = 0; i < labels.length; i += skip) {
    const x = left + i * stepX;
    // 刻度短线
    ctx.beginPath();
    ctx.moveTo(x, bottom);
    ctx.lineTo(x, bottom + 5);
    ctx.strokeStyle = "#475569";
    ctx.lineWidth = 1;
    ctx.stroke();
    // 日期文字
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillText(labels[i], x, bottom + 10);
  }

  // 末尾点可能因 skip 没画，补最后一个刻度
  if ((labels.length - 1) % skip !== 0) {
    const x = right;
    ctx.beginPath();
    ctx.moveTo(x, bottom);
    ctx.lineTo(x, bottom + 5);
    ctx.strokeStyle = "#475569";
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillText(labels[labels.length - 1], x, bottom + 10);
  }
  ctx.restore();
}

/**
 * 渲染按维度分组柱状图（stats.byDimension 的 sum）。
 * @param {object} stats /api/stats 返回的统计对象
 */
function renderDim(stats) {
  const dims = stats.byDimension || {};
  const keys = Object.keys(dims);
  if (keys.length === 0) {
    dimCanvas.hidden = true;
    dimEmpty.hidden = false;
    return;
  }
  dimEmpty.hidden = true;
  dimCanvas.hidden = false;

  const ctx = clearCanvas(dimCanvas, "#0f172a");
  const W = dimCanvas.width;
  const H = dimCanvas.height;
  const { left, top, right, bottom } = rectOf(CHART_PAD, W, H);

  const values = keys.map((k) => dims[k].sum);
  const maxVal = niceCeil(Math.max(...values));

  drawYAxis(ctx, left, top, right, bottom, maxVal);

  // 柱子参数
  const n = keys.length;
  const slot = (right - left) / n;
  const barW = Math.min(slot * 0.6, 60);

  keys.forEach((k, i) => {
    const v = dims[k].sum;
    const h = (v / maxVal) * (bottom - top);
    const x = left + i * slot + (slot - barW) / 2;
    const y = bottom - h;

    // 柱体（渐变强调色）
    const grad = ctx.createLinearGradient(0, y, 0, bottom);
    grad.addColorStop(0, "#818cf8");
    grad.addColorStop(1, "#38bdf8");
    ctx.fillStyle = grad;
    ctx.fillRect(x, y, barW, h);

    // 柱顶数值标签
    ctx.fillStyle = "#e2e8f0";
    ctx.font = "11px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(formatNumber(v), x + barW / 2, y - 8);

    // X 轴分类名（截断过长文本）
    const label = k.length > 10 ? k.slice(0, 9) + "…" : k;
    ctx.fillStyle = "#94a3b8";
    ctx.textBaseline = "top";
    ctx.fillText(label, x + barW / 2, bottom + 10);
  });

  // X 轴主线
  ctx.beginPath();
  ctx.moveTo(left, bottom);
  ctx.lineTo(right, bottom);
  ctx.strokeStyle = "#475569";
  ctx.stroke();
}

/**
 * 根据 padding 计算绘图内区矩形。
 * @param {object} pad 四边留白
 * @param {number} w canvas 宽
 * @param {number} h canvas 高
 * @returns {{left:number, top:number, right:number, bottom:number}}
 */
function rectOf(pad, w, h) {
  return {
    left: pad.left,
    top: pad.top,
    right: w - pad.right,
    bottom: h - pad.bottom,
  };
}

/**
 * 核心拉取与渲染入口。
 * @param {string} dimension 当前选中的维度
 */
async function loadAndRender(dimension) {
  // 进入加载态：卡片先置为占位文本
  const dim = dimension || dimSelect.value || "category";
  try {
    const res = await fetch(`/api/stats?dimension=${encodeURIComponent(dim)}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (!data.ok) throw new Error(data.message || "接口返回异常");
    const stats = data.stats;

    // 汇总卡片
    renderCards(stats.totals);
    // 趋势折线
    renderTrend(stats);
    // 维度柱状
    renderDim(stats);

    // 动态补充维度选项（保持默认选中第一个，去重）
    const keys = Object.keys(stats.byDimension || {});
    const existing = new Set(
      Array.from(dimSelect.options).map((o) => o.value)
    );
    keys.forEach((k) => {
      if (!existing.has(k)) {
        const opt = document.createElement("option");
        opt.value = k;
        opt.textContent = `${k}（${k === "category" ? "类别" : "维度"}）`;
        dimSelect.appendChild(opt);
        existing.add(k);
      }
    });
    // 若当前无选中值，回退到第一个
    if (!dimSelect.value) {
      dimSelect.selectedIndex = 0;
    }
  } catch (err) {
    // 拉取失败：在卡片区给出可读错误提示
    console.error("[app] 加载失败:", err);
    countEl.textContent = "加载失败";
    sumEl.textContent = "加载失败";
    avgEl.textContent = "加载失败";
    rangeEl.textContent = "加载失败";
    trendCanvas.hidden = true;
    dimCanvas.hidden = true;
    trendEmpty.hidden = true;
    dimEmpty.hidden = true;
  }
}

// ---------- 事件绑定 ----------
refreshBtn.addEventListener("click", () => {
  loadAndRender(dimSelect.value);
});
dimSelect.addEventListener("change", () => {
  loadAndRender(dimSelect.value);
});

// ---------- 初始化 ----------
loadAndRender("category");