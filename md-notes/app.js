/**
 * app.js 入口脚本：状态管理 + 事件绑定 + 渲染
 * 不引任何 npm 包，浏览器直接打开 index.html 即可使用。
 */
(function () {
  "use strict";

  // ---------- 示例笔记：覆盖解析器全部语法 ----------
  var SAMPLE_NOTE = [
    "# 欢迎使用 Markdown 笔记本",
    "",
    "这是一篇示例笔记，帮你快速了解全部支持的语法。",
    "",
    "## 标题",
    "使用 # 到 ### 可创建一到三级标题：",
    "",
    "### 三级标题",
    "",
    "## 文本样式",
    "支持 **粗体**、*斜体* 以及 `行内代码`。",
    "",
    "## 代码块",
    "用三个反引号包裹：",
    "",
    "```",
    "function hello() {",
    '  console.log("Hello, markdown!");',
    "}",
    "```",
    "",
    "## 列表",
    "- 苹果",
    "- 香蕉",
    "- 樱桃",
    "",
    "## 引用",
    "> 知识就是力量，而努力实践它的人，终会走得更远。",
  ].join("\n");

  // ---------- 状态 ----------
  var state = {
    notes: [],        // 全部笔记
    currentId: null,  // 当前选中的笔记 id
    searchQuery: "",  // 搜索关键字
  };

  // ---------- DOM 引用 ----------
  var els = {
    noteList: document.getElementById("note-list"),
    searchInput: document.getElementById("search-input"),
    newNoteBtn: document.getElementById("new-note-btn"),
    editor: document.getElementById("editor"),
    preview: document.getElementById("preview"),
  };

  // ---------- 工具：标题提取 ----------
  // 标题 = 首行非空文本的前 20 字；为空则回退到"无标题"
  function extractTitle(content) {
    var text = content || "";
    var firstLine = text.split(/\r?\n/).find(function (l) {
      return l.trim().length > 0;
    });
    var t = firstLine ? firstLine.trim() : "";
    t = t.replace(/^#{1,3}\s+/, ""); // 去掉标题语法标记
    return t ? t.slice(0, 20) : "无标题";
  }

  // ---------- 工具：ID 生成 ----------
  function makeId() {
    return "n_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 8);
  }

  // ---------- 防抖 ----------
  function debounce(fn, wait) {
    var timer = null;
    return function () {
      var args = arguments;
      var ctx = this;
      clearTimeout(timer);
      timer = setTimeout(function () {
        fn.apply(ctx, args);
      }, wait);
    };
  }

  // ---------- 持久化 ----------
  function persist() {
    NotesStorage.saveNotes(state.notes);
  }

  // ---------- 存储操作 ----------
  function initNotes() {
    state.notes = NotesStorage.loadNotes();
    if (state.notes.length === 0) {
      // 首次打开无数据：自动建一篇示例笔记
      var welcome = {
        id: makeId(),
        title: "欢迎使用",
        content: SAMPLE_NOTE,
        updatedAt: Date.now(),
      };
      state.notes = [welcome];
      persist();
    }
    // 默认选中第一篇
    state.currentId = state.notes[0].id;
  }

  function createNote() {
    var note = {
      id: makeId(),
      title: "新笔记",
      content: "",
      updatedAt: Date.now(),
    };
    state.notes.unshift(note);
    state.currentId = note.id;
    state.searchQuery = ""; // 新建时清空搜索，确保新笔记可见
    els.searchInput.value = "";
    persist();
    render();
    els.editor.focus();
  }

  function deleteNote(id) {
    // 找不到则不处理
    var note = state.notes.find(function (n) {
      return n.id === id;
    });
    if (!note) return;
    var confirmed = confirm('确定要删除笔记「' + (note.title || "无标题") + '」吗？此操作不可恢复。');
    if (!confirmed) return;

    state.notes = state.notes.filter(function (n) {
      return n.id !== id;
    });

    if (state.currentId === id) {
      // 若删除的是当前笔记，退回到列表第一条
      state.currentId = state.notes.length > 0 ? state.notes[0].id : null;
    }
    persist();
    render();
  }

  function switchNote(id) {
    if (state.currentId === id) return;
    state.currentId = id;
    render();
  }

  function updateCurrentContent(content) {
    if (!state.currentId) return;
    var note = state.notes.find(function (n) {
      return n.id === state.currentId;
    });
    if (!note) return;
    note.content = content;
    note.title = extractTitle(content);
    note.updatedAt = Date.now();
    persist();
    render(true); // 保留光标位置，不重置 textarea 值
  }

  // ---------- 渲染 ----------
  function getFilteredNotes() {
    var q = state.searchQuery.trim().toLowerCase();
    if (!q) return state.notes;
    return state.notes.filter(function (n) {
      return (n.content || "").toLowerCase().indexOf(q) !== -1;
    });
  }

  function formatTime(ts) {
    if (!ts) return "";
    var d = new Date(ts);
    var pad = function (n) {
      return String(n).padStart(2, "0");
    };
    return (
      d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
      " " + pad(d.getHours()) + ":" + pad(d.getMinutes())
    );
  }

  function render(keepEditorValue) {
    // 1) 渲染笔记列表
    var filtered = getFilteredNotes();
    if (filtered.length === 0) {
      els.noteList.innerHTML =
        '<div class="empty-tip">没有匹配的笔记</div>';
    } else {
      els.noteList.innerHTML = filtered
        .map(function (n) {
          var active = n.id === state.currentId ? " active" : "";
          var title = n.title || "无标题";
          var time = formatTime(n.updatedAt);
          return (
            '<div class="note-item' + active + '" data-id="' + n.id + '">' +
              '<span class="note-title" title="' + title + '"></span>' +
              '<span class="note-meta">' + time + "</span>" +
              '<button class="delete-note-btn" data-id="' + n.id + '" title="删除">×</button>' +
            "</div>"
          );
        })
        .join("");
      // 单独写入标题文本，避免注入 HTML
      var items = els.noteList.querySelectorAll(".note-item");
      items.forEach(function (itemEl) {
        var titleEl = itemEl.querySelector(".note-title");
        var note = state.notes.find(function (n) {
          return n.id === itemEl.getAttribute("data-id");
        });
        titleEl.textContent = note ? note.title : "无标题";
      });
    }

    // 2) 渲染编辑器与预览
    var current = state.notes.find(function (n) {
      return n.id === state.currentId;
    });

    if (current) {
      if (!keepEditorValue && els.editor.value !== current.content) {
        els.editor.value = current.content;
      }
      els.editor.disabled = false;
      els.preview.innerHTML = Markdown.render(current.content) || "<p></p>";
    } else {
      els.editor.value = "";
      els.editor.disabled = true;
      els.preview.innerHTML = "";
    }
  }

  // ---------- 事件绑定 ----------
  function bindEvents() {
    // 编辑器输入：防抖 300ms 保存 + 实时预览
    var debouncedUpdate = debounce(function () {
      updateCurrentContent(els.editor.value);
    }, 300);

    // 实时预览跟随输入（不延迟），同时做防抖保存与标题/时间刷新
    els.editor.addEventListener("input", function () {
      var previewHtml =
        state.currentId && els.editor.value != null
          ? Markdown.render(els.editor.value)
          : "";
      els.preview.innerHTML = previewHtml || "";
      debouncedUpdate();
    });

    els.newNoteBtn.addEventListener("click", createNote);

    // 事件委托：列表点击切换、删除按钮
    els.noteList.addEventListener("click", function (e) {
      var delBtn = e.target.closest(".delete-note-btn");
      if (delBtn) {
        e.stopPropagation();
        deleteNote(delBtn.getAttribute("data-id"));
        return;
      }
      var item = e.target.closest(".note-item");
      if (item) {
        switchNote(item.getAttribute("data-id"));
      }
    });

    // 搜索框
    els.searchInput.addEventListener("input", function () {
      state.searchQuery = els.searchInput.value;
      render();
    });
  }

  // ---------- 启动 ----------
  function init() {
    initNotes();
    bindEvents();
    render();
  }

  // 等待 DOM 就绪
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();