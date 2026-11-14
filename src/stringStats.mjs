/** 将文本按空白分词；全空白/空串返回空数组 */
function tokenize(text) {
  const t = text.trim();
  if (t === "") return [];
  return t.split(/\s+/);
}

export function countWords(text) {
  return tokenize(text).length;
}

export function longestWord(text) {
  const words = tokenize(text);
  if (words.length === 0) return "";
  let longest = words[0];
  for (const word of words) {
    if (word.length > longest.length) longest = word;
  }
  return longest;
}