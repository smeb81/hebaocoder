# -*- coding: utf-8 -*-
"""最小 agent loop：理解 -> 调 LLM -> 执行工具 -> 结果回喂 -> 直到 finish。

零依赖、单文件。LLMClient 是抽象接口，demo 用 MockLLM 跑通；
接真实模型时实现一个 OpenAI/Anthropic 版 LLMClient 即可。

用法:
    python agent_loop.py                     # 用 MockLLM 演示
    python agent_loop.py --task "你的任务"    # 同上，自定义任务
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable


# ---------- 数据结构（消息协议） ----------

@dataclass
class Message:
    role: str            # "user" | "assistant" | "tool"
    content: str


@dataclass
class ToolCall:
    name: str
    args: dict


@dataclass
class LLMResponse:
    """LLM 的一次输出：要么说话，要么发工具调用（简化版一次一个）。"""
    text: str | None
    tool_call: ToolCall | None


# ---------- 工具注册 ----------

TOOLS: dict[str, Callable] = {
    # 演示用：真实场景换成 SQL 查询/HTTP/文件读写等，注意沙箱与权限
    "get_current_time": lambda args: f"当前时间: 2026-12-04 17:09",
    "calc": lambda args: str(eval(args["expression"])),  # demo only，勿用于生产
}

TOOLS_SPEC = [
    {"name": "get_current_time", "args": {}, "desc": "获取当前时间"},
    {"name": "calc", "args": {"expression": "str"}, "desc": "算术表达式求值"},
]


def run_tool(call: ToolCall) -> str:
    fn = TOOLS.get(call.name)
    if fn is None:
        return f"错误: 未知工具 {call.name}"
    try:
        return fn(call.args)
    except Exception as e:  # 工具失败不炸循环，作为观察结果回喂
        return f"工具执行失败: {e}"


# ---------- LLM 客户端 ----------

class LLMClient:
    """接真实模型时实现这个接口。"""

    def chat(self, messages: list[Message]) -> LLMResponse:
        raise NotImplementedError


class MockLLM(LLMClient):
    """确定性 mock：演示"调工具 -> 观察 -> 收尾"两轮循环。"""

    def chat(self, messages: list[Message]) -> LLMResponse:
        n_tool_results = sum(1 for m in messages if m.role == "tool")
        if n_tool_results == 0:
            return LLMResponse(None, ToolCall("get_current_time", {}))
        if n_tool_results == 1:
            return LLMResponse(None, ToolCall("calc", {"expression": "40+2"}))
        time = messages[-3].content
        return LLMResponse(f"{time}，答案是 42。任务完成。", None)


# ---------- 核心：agent loop ----------

MAX_TURNS = 10


def agent_loop(task: str, llm: LLMClient, verbose: bool = True) -> str:
    messages: list[Message] = [Message("user", task)]

    for turn in range(1, MAX_TURNS + 1):
        resp = llm.chat(messages)          # 1. 问 LLM
        if resp.tool_call:                 # 2a. 要调工具
            print(f"[turn {turn}] 工具调用: {resp.tool_call.name}({resp.tool_call.args})")
            result = run_tool(resp.tool_call)          # 3. 执行工具
            print(f"[turn {turn}] 工具结果: {result}")
            messages.append(Message("assistant", json.dumps({"tool": resp.tool_call.name})))
            messages.append(Message("tool", result))   # 4. 结果回喂
        elif resp.text:                    # 2b. 给出最终回答 -> 结束
            if verbose:
                print(f"[turn {turn}] 最终回答: {resp.text}")
            return resp.text
        else:                              # 协议错误，防呆
            return "[异常] LLM 返回了空响应"

    return "[达到最大轮数，强制停止]"       # 安全阀：防无限循环


if __name__ == "__main__":
    import sys
    task = " ".join(sys.argv[1:]) or "现在几点，再加上 42 是多少？"
    print(f"任务: {task}\n{'-' * 40}")
    answer = agent_loop(task, MockLLM())
    print("-" * 40)
    print(answer)
