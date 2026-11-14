import fs from 'fs';
import path from 'path';
const base = process.cwd();
const html = fs.readFileSync(path.join(base,'snake-game','index.html'),'utf8');
const m = html.match(/<script>([\s\S]*?)<\/script>/);
let code = m[1];
code = code.replace(/document\.getElementById\('game'\)\.getContext/,"({ getContext: () => ctxLike })");
code = code.replace(/document\.getElementById\('[^']+'\)/g,"({ textContent:null, classList:{remove(){},add(){}}, addEventListener(){}, dataset:{} })");
code = code.replace(/document\.querySelectorAll\([^)]*\)/g,"{ forEach(){ } }");
code = code.replace(/window\.addEventListener/g,"(()=>{})");
code = code.replace(/localStorage\./g,"_ls.");
const head = [
  "const ctxLike = { clearRect(){}, fillRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, arc(){}, arcTo(){}, closePath(){}, fill(){}, stroke(){}, set fillStyle(v){}, set strokeStyle(v){}, set lineWidth(v){} };",
  "const _ls = { getItem:()=>null, setItem:()=>{} };",
  code,
  "const s = window.__snake__;",
  "s.reset(); console.log('初始长度:', s.state.snake.length, 'dir:', JSON.stringify(s.state.dir));",
  "s.setDir({x:1,y:0}); s.setNextDir({x:-1,y:0}); s.stepOnce(); console.log('掉头后dir(应仍1,0):', JSON.stringify(s.state.dir));",
  "s.setFood({x:8,y:10}); s.stepOnce(); s.stepOnce(); console.log('吃食后 分数(应1):', s.state.score, '蛇长(应4):', s.state.snake.length);",
  "s.setSnake([{x:19,y:5},{x:18,y:5}]); s.setDir({x:1,y:0}); s.setNextDir({x:1,y:0}); s.stepOnce(); console.log('撞墙后 gameOver(应true):', s.state.gameOver);",
].join("\n");
fs.writeFileSync(path.join(base,'.hebao_tmp','logictest.cjs'), head, 'utf8');
console.log('OK 已生成 logictest.cjs');
