const CODE = "INVALID_ARGUMENT_TYPE";

/** 校验入参为字符串，否则抛带错误码的 TypeError */
function assertString(value, fnName) {
  if (typeof value !== "string") {
    throw new TypeError(
      `${CODE}: ${fnName} expects a string, got ${JSON.stringify(value)}`
    );
  }
}

/** 将文本按空白分词；全空白/空串返回空数组 */
function tokenize(text) {
  const t = text.trim();
  if (t === "") return [];
  return t.split(/\s+/);
}

export function countWords(text) {
  assertString(text, "countWords");
  return tokenize(text).length;
}

export function longestWord(text) {
  assertString(text, "longestWord");
  const words = tokenize(text);
  if (words.length === 0) return "";
  let longest = words[0];
  for (const word of words) {
    if (word.length > longest.length) longest = word;
  }
  return longest;
}