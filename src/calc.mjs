const CODE = "INVALID_ARGUMENT_TYPE";

/** 校验入参为有限数值，否则抛带错误码的 TypeError */
function assertNumber(value, fnName, position) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TypeError(
      `${CODE}: ${fnName} expects finite number for ${position}, got ${JSON.stringify(value)}`
    );
  }
}

export function add(a, b) {
  assertNumber(a, "add", "a");
  assertNumber(b, "add", "b");
  return a + b;
}

export function sub(a, b) {
  assertNumber(a, "sub", "a");
  assertNumber(b, "sub", "b");
  return a - b;
}

export function mul(a, b) {
  assertNumber(a, "mul", "a");
  assertNumber(b, "mul", "b");
  return a * b;
}

export function div(a, b) {
  assertNumber(a, "div", "a");
  assertNumber(b, "div", "b");
  if (b === 0) {
    throw new TypeError(
      "INVALID_ARGUMENT_VALUE: div divisor must not be zero"
    );
  }
  return a / b;
}