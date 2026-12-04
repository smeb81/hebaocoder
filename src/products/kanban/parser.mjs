/**
 * Markdown 看板解析器
 *
 * 将 Markdown 格式的任务看板文本解析为结构化的看板对象。
 *
 * 语法约定：
 *   ---
 *   columns:
 *     - 列名一
 *     - 列名二
 *   ---            → 文档顶部 frontmatter，定义列名与顺序；未提供/缺 columns 回落默认列
 *   ## 列名         → 列标题（h2 级别），须匹配列定义中的列名
 *   - [ ] 任务文本  → 未完成任务
 *   - [x] 任务文本  → 已完成任务
 *
 * 解析规则与边界处理：
 *   - 列按列定义顺序排列（frontmatter 的 columns，或回落默认 Todo/Doing/Done）；
 *   - 空列（有标题无任务）保留为空数组；
 *   - 连续空行、行尾空格、Tab、标题前导空格会被规范化忽略；
 *   - 任务行前的空白不影响解析；
 *   - frontmatter 仅识别文档顶部首个 --- 段；缺失/不完整/无 columns 时回落默认列；
 *   - 不在列定义内的 ## 标题不会被认作列（该节内容按游离文本处理）；
 *   - 文件开头（首个 ## 之前）的游离文本会被忽略；
 *   - 「幽灵列」：只有空行、没有任何 ## 标题的段落不会被当作列。
 *
 * @module parser
 */

/** 无 frontmatter 时的默认列定义 */
const DEFAULT_COLUMNS = ['Todo', 'Doing', 'Done'];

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
 * 从文档顶部解析 frontmatter 块。
 * frontmatter 块须位于文档最前、以 --- 起止；读取 columns 键下的列表项（支持行内与缩进列表）。
 * @param {string} text Markdown 文本
 * @returns {{columns: string[], frontmatter?: string}}
 *   列名数组（无 frontmatter / 缺 columns / 解析失败时返回默认列）；
 *   frontmatter 为完整的原始块文本（含首尾 --- 定界行），仅在有效 frontmatter 存在时提供
 */
function parseColumnDef(text) {
  const lines = text.split(/\r?\n/);
  let inFm = false;
  let fmClosed = false;
  let foundColumnsKey = false;
  const cols = [];
  let fmStartLine = -1; // frontmatter 开启定界行（---）的行号
  let fmEndLine = -1; // frontmatter 关闭定界行（---）的行号
  for (let i = 0; i < lines.length; i += 1) {
    const line = cleanLine(lines[i]);
    const trimmed = line.trim();
    if (!inFm) {
      // 文档最前的 --- 开启 frontmatter；首个非空非 --- 行则视为无 frontmatter
      if (trimmed === '---') {
        inFm = true;
        fmStartLine = i;
      } else if (trimmed !== '') {
        break;
      }
      continue;
    }
    // frontmatter 内
    if (trimmed === '---') {
      fmClosed = true;
      fmEndLine = i;
      break;
    }
    if (!foundColumnsKey) {
      const keyMatch = line.match(/^ {0,3}columns\s*:/);
      if (keyMatch) {
        foundColumnsKey = true;
        // 支持行内列表：columns: - 列名
        const inline = line.slice(line.indexOf(':') + 1).trim();
        if (inline.startsWith('-') || inline.startsWith('*')) {
          const item = inline.replace(/^[-*]\s+/, '').replace(/^['"]|['"]$/g, '').trim();
          if (item.length > 0) cols.push(item);
        }
      }
      continue;
    }
    // columns 键之后：收集缩进列表项；遇其它非空非列表行结束收集
    if (/^ {0,3}[-*]\s+/.test(line)) {
      const item = line.replace(/^ {0,3}[-*]\s+/, '').replace(/^['"]|['"]$/g, '').trim();
      if (item.length > 0) cols.push(item);
    } else if (trimmed !== '') {
      break;
    }
  }
  if (!inFm || !fmClosed || cols.length === 0) {
    return { columns: [...DEFAULT_COLUMNS] };
  }
  // 保留完整原始 frontmatter 块（含首尾 --- 定界），供序列化原样回写
  const frontmatter = lines.slice(fmStartLine, fmEndLine + 1).join('\n');
  return { columns: cols, frontmatter };
}

/**
 * 将 Markdown 看板文本解析为看板对象。
 *
 * @param {string} text Markdown 文本
 * @returns {{columns: Array<{name: string, tasks: Array<{text: string, done: boolean, line: number}>}>, frontmatter?: string}}
 *   看板对象，columns 按列定义顺序排列；frontmatter 为原始 frontmatter 块文本（含定界行），无 frontmatter 时无该字段
 */
function parseBoard(text) {
  if (typeof text !== 'string') {
    throw new Error('parseBoard: 输入必须是字符串');
  }

  const lines = text.split(/\r?\n/);
  // 先读列定义（frontmatter 的 columns，或回落默认列），再解析卡片
  const { columns: columnNames, frontmatter } = parseColumnDef(text);
  const columns = columnNames.map((name) => ({ name, tasks: [] }));

  /** @type {{name: string, tasks: Array<{text: string, done: boolean, line: number}>}|null} */
  let current = null;

  for (let i = 0; i < lines.length; i += 1) {
    const raw = lines[i];
    const line = cleanLine(raw);

    // 跳过空行（含连续空行）
    if (line.trim() === '') {
      continue;
    }

    // 尝试匹配列标题；列名必须存在于列定义内才作为有效列
    const columnName = matchColumnHeading(line);
    if (columnName !== null) {
      const known = columns.find((c) => c.name === columnName);
      current = known || null; // 不在列定义内的标题不作为列，进入游离处理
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

  const result = { columns };
  // 透传原始 frontmatter（若存在），供序列化原样回写；无 frontmatter 时无该字段
  if (frontmatter !== undefined) {
    result.frontmatter = frontmatter;
  }
  return result;
}

export { parseBoard };
export default parseBoard;
