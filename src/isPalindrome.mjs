export function isPalindrome(str) {
  // 故意不处理空字符串边界：直接对小写化后的字符串做反转比较
  const lower = str.toLowerCase();
  const reversed = lower.split("").reverse().join("");
  return lower === reversed;
}
