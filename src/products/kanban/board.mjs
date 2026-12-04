/**
 * Markdown 看板操作模块
 *
 * 提供对解析后看板对象（由 parser.mjs 生成）的增删改查操作，
 * 以及序列化回 Markdown 文本的能力。
 *
 * 所有操作均为纯函数风格：不修改传入的 board，返回新的 board。
 *
 * @module board
 */

import { parseBoard } from './parser.mjs';

/**
 * 在指定列末尾追加一个新任务。
 * @param {object} board   看板对象（由 parseBoard 生成）
 * @param {string} column  目标列名
 * @param {string} text    任务文本
 * @returns {object} 追加任务后的新看板对象
 * @throws 列不存在或任务文本为空时抛错
 */
function addTask(board, column, text) {
  const trimmed = text.trim();
  if (trimmed.length === 0) {
    throw new Error('addTask: 任务文本不能为空');
  }
  const target = board.columns.find((col) => col.name === column);
  if (!target) {
    throw new Error(`addTask: 列 "${column}" 不存在`);
  }
  // 深拷贝所有列，避免修改原始对象
  const newColumns = board.columns.map((col) => ({
    name: col.name,
    tasks: col.tasks.map((t) => ({ ...t })),
  }));
  const newTarget = newColumns.find((col) => col.name === column);
  newTarget.tasks.push({ text: trimmed, done: false, line: 0 });
  const result = { columns: newColumns };
  // 透传原始 frontmatter（若存在），供序列化原样回写
  if (board.frontmatter !== undefined) {
    result.frontmatter = board.frontmatter;
  }
  return result;
}

/**
 * 将第一个匹配 text 的任务移动到目标列。
 * @param {object} board     看板对象
 * @param {string} text      要移动的任务文本（精确匹配）
 * @param {string} toColumn  目标列名
 * @returns {object} 移动后的新看板对象
 * @throws 任务不存在或目标列不存在时抛错
 */
function moveTask(board, text, toColumn) {
  const source = board.columns.find((col) => col.tasks.some((t) => t.text === text));
  if (!source) {
    throw new Error(`moveTask: 找不到任务 "${text}"`);
  }
  const dest = board.columns.find((col) => col.name === toColumn);
  if (!dest) {
    throw new Error(`moveTask: 目标列 "${toColumn}" 不存在`);
  }
  if (source.name === toColumn) {
    return board; // 无需移动
  }
  const task = source.tasks.find((t) => t.text === text);
  const newColumns = board.columns.map((col) => ({
    name: col.name,
    tasks: col.tasks.filter((t) => t.text !== text).map((t) => ({ ...t })),
  }));
  const newDest = newColumns.find((col) => col.name === toColumn);
  newDest.tasks.push({ ...task });
  const result = { columns: newColumns };
  // 透传原始 frontmatter（若存在），供序列化原样回写
  if (board.frontmatter !== undefined) {
    result.frontmatter = board.frontmatter;
  }
  return result;
}

/**
 * 切换第一个匹配 text 的任务的完成状态。
 * @param {object} board  看板对象
 * @param {string} text   要切换的任务文本（精确匹配）
 * @returns {object} 切换后的新看板对象
 * @throws 任务不存在时抛错
 */
function toggleTask(board, text) {
  const target = board.columns.find((col) => col.tasks.some((t) => t.text === text));
  if (!target) {
    throw new Error(`toggleTask: 找不到任务 "${text}"`);
  }
  const newColumns = board.columns.map((col) => ({
    name: col.name,
    tasks: col.tasks.map((t) => (t.text === text ? { ...t, done: !t.done } : { ...t })),
  }));
  const result = { columns: newColumns };
  // 透传原始 frontmatter（若存在），供序列化原样回写
  if (board.frontmatter !== undefined) {
    result.frontmatter = board.frontmatter;
  }
  return result;
}

/**
 * 将看板对象序列化回 Markdown 文本。
 * 保持列的原始顺序，空列也输出标题。
 * @param {object} board 看板对象
 * @returns {string} Markdown 文本
 */
function renderBoard(board) {
  const parts = [];
  // 若 board 携带原始 frontmatter，原样回写置于文档顶部，再接空行分隔
  if (board.frontmatter !== undefined && board.frontmatter !== '') {
    parts.push(board.frontmatter);
    parts.push('');
  }
  for (const col of board.columns) {
    parts.push(`## ${col.name}`);
    parts.push('');
    for (const task of col.tasks) {
      const checkbox = task.done ? '[x]' : '[ ]';
      parts.push(`- ${checkbox} ${task.text}`);
    }
    parts.push(''); // 列之间空一行
  }
  return parts.join('\n');
}

/**
 * 便捷函数：从 Markdown 文本直接生成操作后的新 Markdown。
 * @param {string}   md      原始 Markdown
 * @param {Function} operate 接收 board 并返回新 board 的函数
 * @returns {string} 新的 Markdown
 */
function withBoard(md, operate) {
  const board = parseBoard(md);
  const next = operate(board);
  return renderBoard(next);
}

export { addTask, moveTask, toggleTask, renderBoard, withBoard };
export default { addTask, moveTask, toggleTask, renderBoard, withBoard };
