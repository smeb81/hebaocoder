/**
 * Markdown 任务看板 CLI 入口
 *
 * 读取 src/kanban/board.md，依次执行三个操作：
 *   1. 向 Todo 列添加 2 个新任务；
 *   2. 按标题将「准备会议材料」任务移动到 Done 列；
 *   3. 勾选「写季度总结」任务为已完成。
 * 最后将结果序列化写回 board.md（含原 frontmatter 列定义），并打印操作摘要。
 *
 * @module cli
 */

import { readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { parseBoard } from './parser.mjs';
import { addTask, moveTask, toggleTask, renderBoard } from './board.mjs';

/** 当前文件所在目录 */
const __dirname = dirname(fileURLToPath(import.meta.url));
/** 看板文件路径 */
const BOARD_PATH = join(__dirname, 'board.md');

/** 主入口 */
function main() {
  // 1. 读取并解析
  const md = readFileSync(BOARD_PATH, 'utf-8');
  const board = parseBoard(md);
  console.log(`已解析看板：共 ${board.columns.length} 列`);

  const summary = [];
  let next = board;

  // 2. 添加 2 个任务到 Todo 列
  next = addTask(next, 'Todo', '整理季度 OKR');
  summary.push('addTask: 向 Todo 添加「整理季度 OKR」');
  next = addTask(next, 'Todo', '更新项目文档');
  summary.push('addTask: 向 Todo 添加「更新项目文档」');

  // 3. 按标题将「准备会议材料」移动到 Done 列（源列由实际位置动态判定）
  const srcCol = board.columns.find((c) => c.tasks.some((t) => t.text === '准备会议材料'));
  next = moveTask(next, '准备会议材料', 'Done');
  const srcName = srcCol ? srcCol.name : '?'; // moveTask 会校验存在性，这里仅用于摘要展示
  summary.push(`moveTask: 将「准备会议材料」从 ${srcName} 移动到 Done`);

  // 4. 勾选「写季度总结」为已完成
  next = toggleTask(next, '写季度总结');
  summary.push('toggleTask: 勾选「写季度总结」为已完成');

  // 5. 序列化并写回
  const output = renderBoard(next);
  writeFileSync(BOARD_PATH, output, 'utf-8');

  // 6. 打印操作摘要
  console.log('\n===== 操作摘要 =====');
  for (const line of summary) {
    console.log(`  ${line}`);
  }
  console.log(`\n已写回：${BOARD_PATH}`);
  console.log(`当前各列任务数：${next.columns.map((c) => `${c.name}=${c.tasks.length}`).join(' / ')}`);
}

main();
