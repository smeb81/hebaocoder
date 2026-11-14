# md-notes 代码评审报告

审查对象：`md-notes/` 目录下 `app.js`、`markdown.js`、`storage.js`、`styles.css`、`index.html`（原生 JS 前端小项目，零依赖）。

评审依据：code-review 技能工作流。所有问题均经 Node 实际执行 `markdown.js` 验证确证，非猜测。

## 问题清单

### 🔴 阻断级

**1. XSS 注入漏洞（markdown.js — parseInline / render 多个触点，未对内容转义）**
- 定位：`markdown.js` `parseInline()` 粗体/斜体分支（约 40-50 行）、`render()` 标题/列表/段落输出处。
- 描述：`escapeHtml` 只应用于行内代码。粗体 `\*\*([^*]+)\*\*`、斜体、`<hN>` 标题、`<li>` 列表项、普通段落等所有其他文本均未转义，用户笔记中的 `<img onerror>`、`<script>` 等标签被原样注入 DOM。实际执行验证：
  - `**<img src=x onerror=alert(1)>**` → `<strong><img src=x onerror=alert(1)></strong>`（触发执行）
  - `# header <img src=x onerror=alert(1)>` → `<h1>header <img ...></h1>`
  - `- <img src=x onerror=alert(1)>` → `<li><img ...></li>`
- 建议：对标题/列表项/段落/粗体/斜体的**内容部分**统一先 `escapeHtml` 再插入；同时避免在已输出 HTML 上二次替换。

**2. 代码块关闭时缺少 `</code>` 结束标签（markdown.js — render 代码块分支）**
- 定位：`markdown.js` `render()` 中 `if (inCodeBlock) html += "</pre>\n";`（约 100 行）。
- 描述：关闭代码块的 `</pre>` 前漏写 `</code>`，导致 `<code>` 永不闭合。实际验证输出 `"<pre><code>alert(1)\n</pre>"`，虽 `<code>` 缺闭标签浏览器容错不崩，但后续预览内容会全部落入未闭合的 `<code>` 作用域，样式（monospace 字体、底色）错乱，且语言标注 ` ```js ` 被丢。示例笔记本身即含代码块，默认首屏即触发。
- 建议：关闭分支输出 `"</code></pre>\n"`。

### 🟠 重要级

**3. 普通文本中的孤立/行首星号被误判为斜体（markdown.js — parseInline 斜体正则）**
- 定位：`markdown.js` `parseInline()` 斜体替换 `/(^|[^*])\*([^*]+)\*/g`（约 46 行）。
- 描述：粗体替换早于斜体，且斜体正则无成对语义的边界校验，含独立 `*` 的普通文本会被错误加粗/斜体。实际验证：
  - `* 需要*` → `<em> 需要</em>`（行首 `* ` 本应是列表中断后的普通段落，却被当斜体）
- 建议：为斜体补充一致性边界（如要求 `*` 前后字符不能都是字母/数字，或限 Word 边界），或在 `render` 层对非列表语境下的行首 `*` 做保护。

### 🟡 建议级

**4. 未选中笔记时编辑器不可交互，但删除当前笔记后 `currentId=null` 期间样式/状态不一致（app.js）**
- 定位：`app.js` `deleteNote()` / `render()`。
- 描述：删除最后一篇笔记后 `currentId=null`，编辑器 `disabled`，逻辑上正确；但在列表搜索过滤下，若当前打开笔记不在过滤结果中，`note-list` 无高亮项而 `preview/editor` 仍显示该未列出的笔记，界面无对应高亮指向（逻辑自洽性一般）。
- 建议：确认期望行为（过滤时隐藏笔记仍可编辑，或强制切换）并在 UI 明示。

**5. 编辑器防抖保存存在数据丢失窗口（app.js — bindEvents）**
- 定位：`app.js` 编辑器 `input` 事件 `debounce(..., 300)`。
- 描述：保存仅由 300ms 防抖触发，未绑定 `blur`/`beforeunload`。用户在 300ms 内关闭标签页或切走会丢失最后一次输入。
- 建议：增加 `blur` 时强制 flush；可选 `beforeunload` 拦截。

**6. `storage.js` 暴露 `LOAD_KEY` 但未用于读取；功能冗余（storage.js）**
- 定位：`storage.js` 导出对象 `{ LOAD_KEY: STORAGE_KEY, ... }`。
- 描述：`loadNotes` 内部直接引用私有 `STORAGE_KEY`，导出的 `LOAD_KEY` 无消费方，属死代码。
- 建议：移除 `LOAD_KEY` 导出（非阻塞）。

## 结论

存在**2 个阻断级缺陷**（XSS 注入、代码块 `</code>` 未闭合），均已在本地执行验证确证，属于必须修复项；1 个重要级解析错误与若干建议项。**当前不可交付**，修复阻断项后再上线。