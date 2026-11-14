/**
 * storage.js
 * localStorage 读写封装。
 * key = "md-notes"
 * 数据结构：notes 数组，每项 { id, title, content, updatedAt }
 */
(function (global) {
  "use strict";

  var STORAGE_KEY = "md-notes";

  /**
   * 读取全部笔记，返回数组。解析失败或数据不合法时返回 []。
   */
  function loadNotes() {
    try {
      var raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return [];
      var data = JSON.parse(raw);
      if (!Array.isArray(data)) return [];
      // 过滤掉明显损坏的条目
      return data.filter(function (n) {
        return n && typeof n === "object" && typeof n.id === "string";
      });
    } catch (e) {
      console.error("[md-notes] 读取失败：", e);
      return [];
    }
  }

  /**
   * 保存全部笔记。成功返回 true，失败返回 false。
   */
  function saveNotes(notes) {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(notes));
      return true;
    } catch (e) {
      console.error("[md-notes] 保存失败：", e);
      return false;
    }
  }

  // 导出
  global.NotesStorage = {
    LOAD_KEY: STORAGE_KEY,
    loadNotes: loadNotes,
    saveNotes: saveNotes,
  };
})(typeof window !== "undefined" ? window : globalThis);