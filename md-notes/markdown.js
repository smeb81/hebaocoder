/**
 * markdown.js
 * 手写迷你 Markdown 解析器（不依赖任何库）。
 * 支持：一~三级标题、**粗体**、*斜体*、`行内代码`、``` 代码块、- 无序列表、> 引用
 */
(function (global) {
  "use strict";

  /**
   * 转义 HTML 特殊字符，防止 XSS / 显示错乱。
   */
  function escapeHtml(text) {
    return text
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  /**
   * 行内解析：粗体 **x**、斜体 *x*、行内代码 `x`
   * 先做代码（占位保留原始内容），再做粗体、斜体。
   */
  function parseInline(text) {
    // 1) 行内代码 `code`
    text = text.replace(/`([^`]+)`/g, function (_, code) {
      return "<code>" + escapeHtml(code) + "</code>";
    });

    // 2) 粗体 **text**
    text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");

    // 3) 斜体 *text*（用边界避免误伤粗体残留片段）
    text = text.replace(/(^|[^*])\*([^*]+)\*/g, "$1<em>$2</em>");

    return text;
  }

  /**
   * 主入口：把一整段 Markdown 文本解析为 HTML。
   */
  function render(markdown) {
    if (typeof markdown !== "string") {
      markdown = "";
    }

    // 统一换行符，并切成行
    var lines = markdown.replace(/\r\n?/g, "\n").split("\n");

    var html = "";
    var i = 0;
    var inCodeBlock = false;
    var inList = false;
    var inQuote = false;

    function closeList() {
      if (inList) {
        html += "</ul>\n";
        inList = false;
      }
    }

    function closeQuote() {
      if (inQuote) {
        html += "</blockquote>\n";
        inQuote = false;
      }
    }

    while (i < lines.length) {
      var line = lines[i];

      // ---- 代码块 ----
      if (/^```/.test(line)) {
        closeList();
        closeQuote();
        if (inCodeBlock) {
          html += "</pre>\n";
          inCodeBlock = false;
        } else {
          // 保留语言标注作注释，不输出
          html += "<pre><code>";
          inCodeBlock = true;
        }
        i++;
        continue;
      }

      if (inCodeBlock) {
        html += escapeHtml(line) + "\n";
        i++;
        continue;
      }

      // ---- 空行 ----
      if (/^\s*$/.test(line)) {
        closeList();
        closeQuote();
        i++;
        continue;
      }

      // ---- 一~三级标题 # ## ### ----
      var heading = /^(#{1,3})\s+(.*)$/.exec(line);
      if (heading) {
        closeList();
        closeQuote();
        var level = heading[1].length;
        html += "<h" + level + ">" + parseInline(heading[2]) + "</h" + level + ">\n";
        i++;
        continue;
      }

      // ---- 无序列表 - 条目 ----
      // 支持连续的和空行分隔的列表行合并为一个 <ul>
      if (/^\s*-\s+/.test(line) || /^\s*-\s*$/.test(line)) {
        if (!inList) {
          html += "<ul>\n";
          inList = true;
        }
        var text = line.replace(/^\s*-\s+/, "");
        html += "<li>" + parseInline(text) + "</li>\n";
        i++;
        continue;
      }

      // ---- 引用 > ----
      // > 可延续多行（连续 > 开头视为同一引用），并在引用内解析其他块级语法
      if (/^\s*>\s?/.test(line)) {
        closeList();
        var quoteLines = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) {
          quoteLines.push(lines[i].replace(/^\s*>\s?/, ""));
          i++;
        }
        html += "<blockquote>\n" + render(quoteLines.join("\n")) + "</blockquote>\n";
        continue;
      }

      // ---- 普通段落 ----
      closeList();
      closeQuote();
      // 用它收集到下一个空行/块级结构为止
      var paraLines = [line];
      var j = i + 1;
      while (
        j < lines.length &&
        !/^\s*$/.test(lines[j]) &&
        !/^```/.test(lines[j]) &&
        !/^#{1,3}\s+/.test(lines[j]) &&
        !/^\s*-\s+/.test(lines[j]) &&
        !/^\s*>/.test(lines[j])
      ) {
        paraLines.push(lines[j]);
        j++;
      }
      html += "<p>" + parseInline(paraLines.join("<br>\n")) + "</p>\n";
      i = j;
    }

    closeList();
    closeQuote();

    return html;
  }

  // 导出
  global.Markdown = { render: render };
})(typeof window !== "undefined" ? window : globalThis);