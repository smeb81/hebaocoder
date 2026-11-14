/**
 * Markdown 看板解析器
 *
 * 将 Markdown 格式的任务看板文本解析为结构化的看板对象。
 *
 * 语法约定：
 *   ## 列名          → 列标题（h2 级别）
 *   - [ ] 任务文本   → 未完成任务
 *   - [x] 任务文本   → 已完成任务
 *
 * 解析规则与边界处理：
 *   - 列按出现顺序排列；空列（有标题无任务）保留为空数组；
 *   - 连续空行、行尾空格、Tab、标题前导空格会被规范化忽略；
 *   - 任务行前的空白不影响解析；
 *   - 文件开头（首个 ## 之前）的游离文本会被忽略；
 *   - 「幽灵列」：只有空行、没有任何 ## 标题的段落不会被当作列。
 *
 * @module parser
 */

/**
 * 去掉行尾空格/Tab，避免 trailing whitespace 干扰匹配。
 * @param {string} line 原始行
 * @returns {string} 清理后的行
 */
function cleanLine(line) {
  return line.replace(/[ \t]+$/, '');
}

/**
 * 匹配 ## 列标题。允许前导空白，但不允许 ### 及以上级别。
 * @param {string} line 清理后的行
 * @returns {string|null} 列名（不含 ##），不匹配返回 null
 */
function matchColumnHeading(line) {
  const match = line.match(/^ {0,3}##(?!#)\s+(.+?)\s*$/);
  return match ? match[1].trim() : null;
}

/**
 * 匹配任务行：`- [ ] text` 或 `- [x] text`。
 * @param {string} line 清理后的行
 * @returns {{done: boolean, text: string}|null} 任务对象，不匹配返回 null
 */
function matchTaskLine(line) {
  const match = line.match(/^\s*-\s+\[([ xX])\]\s+(.*)$/);
  if (!match) {
    return null;
  }
  const done = match[1] === 'x' || match[1] === 'X';
  const text = match[2].trim();
  if (text.length === 0) {
    return null; // 空任务行视为格式错误，忽略
  }
  return { done, text };
}

/**
 * 将 Markdown 看板文本解析为看板对象。
 *
 * @param {string} text Markdown 文本
 * @returns {{columns: Array<{name: string, tasks: Array<{text: string, done: boolean, line: number}>}>}}
 *   看板对象，columns 按出现顺序排列
 */
function parseBoard(text) {
  if (typeof text !== 'string') {
    throw new Error('parseBoard: 输入必须是字符串');
  }

  const lines = text.split(/\r?\n/);
  const columns = [];
  /** @type {{name: string, tasks: Array<{text: string, done: boolean, line: number}>}|null} */
  let current = null;

  for (let i = 0; i < lines.length; i += 1) {
    const raw = lines[i];
    const line = cleanLine(raw);

    // 跳过空行（含连续空行）
    if (line.trim() === '') {
      continue;
    }

    // 尝试匹配列标题
    const columnName = matchColumnHeading(line);
    if (columnName !== null) {
      current = { name: columnName, tasks: [] };
      columns.push(current);
      continue;
    }

    // 尝试匹配任务行
    const task = matchTaskLine(line);
    if (task) {
      if (current === null) {
        // 游离任务（不属于任何列）——忽略，不属于任何列
        continue;
      }
      current.tasks.push({
        text: task.text,
        done: task.done,
        line: i + 1, // 1-based 行号
      });
      continue;
    }

    // 其他行（普通段落、列表项等）——忽略，不报错
  }

  return { columns };
}

export { parseBoard };
export default parseBoard;
