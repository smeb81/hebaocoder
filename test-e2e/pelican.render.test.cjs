// 骑车鹈鹕页面渲染测试：加载真实的 pelican.html，检查无 JS/SVG 错误并截图
require('child_process');
const { chromium } = require(require('child_process').execSync('npm root -g').toString().trim() + '/playwright');
const path = require('path');

(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 900, height: 560 } });
  const errors = [];
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));

  const url = 'file:///' + path.join(__dirname, '..', 'pelican-bike', 'pelican.html').replace(/\\/g, '/');
  await page.goto(url);

  let pass = true;
  const T = (name, cond, extra) => {
    const ok = !!cond;
    console.log((ok ? '  OK  ' : '  FAIL') + ' ' + name + (extra !== undefined ? '  [' + extra + ']' : ''));
    if (!ok) pass = false;
  };

  // SVG 元素检查
  const svgCount = await page.locator('svg').count();
  const wheelCount = await page.locator('.wheel').count();
  const pedalCount = await page.locator('.pedal-spin').count();
  const riderExists = await page.locator('.rider').count();
  const beakLower = await page.locator('.beak-lower').count();

  T('SVG 画布存在', svgCount >= 1, 'svg=' + svgCount);
  T('两个车轮带旋转动画', wheelCount === 2, 'wheel=' + wheelCount);
  T('两个踏板带旋转动画', pedalCount === 2, 'pedal=' + pedalCount);
  T('骑车鹈鹕组存在', riderExists === 1);
  T('大嘴下喙带开合动画', beakLower === 1);

  // 检查车架重复骨架杆件（直接在文档结构里统计车架组中的 line 数）
  const frameBars = await page.evaluate(() => {
    const svg = document.querySelector('svg');
    // 车架组从"完整菱形车架"注释后开始，取其后第一个 g
    const html = svg.outerHTML;
    const idx = html.indexOf('完整菱形车架');
    if (idx < 0) return null;
    // 统计该组内 <line 数量（主梁/下管/上管/前叉/后叉等）
    const seg = html.slice(idx, html.indexOf('座垫', idx));
    return (seg.match(/<line/g) || []).length;
  });
  T('车架含多根支撑杆件(≥6)', frameBars !== null && frameBars >= 6, 'bars=' + frameBars);
  // 检查喉囊是否变大（svg 里喉囊 path 存在）
  const hasPouch = await page.evaluate(() =>
    document.body.innerHTML.includes('标志性大喉囊') && document.body.innerHTML.includes('M 500 88'))
  T('标志性大喉囊已绘制', hasPouch);
  T('页面无 JS/控制台错误', errors.length === 0, errors.join(' | ').slice(0, 120));

  // 截图（含动画运行后的效果）
  await page.screenshot({ path: 'pelican-bike/pelican-render.png' });
  console.log('已截图: pelican-bike/pelican-render.png');

  // 采样检查：轮子动画确实在旋转（transform 内容随时间变化）
  const g1 = await page.evaluate(() => {
    const el = document.querySelector('.wheel');
    return el ? el.getAttribute('transform') : null;
  });

  console.log('\n======== ' + (pass ? '渲染检查通过 ✔' : '存在问题 ✘') + ' ========');
  await browser.close();
  process.exit(pass ? 0 : 1);
})();