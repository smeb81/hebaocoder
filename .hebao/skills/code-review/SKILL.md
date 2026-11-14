---
name: code-review
description: "Perform high-signal code review on local diffs, specific files, or the most recently changed code in a workspace. Trigger whenever the user asks to review, inspect, audit, or critique code — phrases like „review my code", „check this diff", „审一下代码", „代码审视", „看看新写的代码", „review recent changes", or asks you to find bugs/regressions before shipping. Also use it after generating or editing code to self-check the work before declaring it done. Only flag problems you can verify are real; never invent issues."
license: Complete terms in LICENSE.txt
triggers: 代码审视, 审代码, review, 审查, 检视, code review, inspect, audit, 找bug, 找问题, 自查
---

# High-signal code review

Adapted from the Claude Code online code-review plugin for the local-diff scenario (the official version targets GitHub PRs).

## When to use

Use this whenever the user wants code scrutinized: a change you just made, a commit, a range of files, or „the most recent changes" in the workspace. It keeps the review trustworthy — you only report things that are verifiably true, so the review never wastes the user's time on noise.

## Process

1. **Fix the review target.** A diff, a named file, or a set of recent changes. Establish the actual current content before judging (read files; for „recent changes" use `git diff`/`git log` or the user's latest edits). Review only code the change introduces — do not review pre-existing code it touches incidentally.

2. **Collect applicable conventions.** Project policy files (CLAUDE.md / HEBAO.md / README conventions) apply by path scope — when judging a file, only consider policy files in the same directory or an ancestor. The README documents this workspace's structure and zero-dependency principle; skim it if reviewing src/. Read any applicable policy before filtering findings against them.

3. **High-signal scan.** Only mark these three classes:
   - Won't compile / parse: syntax errors, type errors, missing imports, unresolved references
   - Produces a wrong result regardless of input: definite logic errors
   - Unambiguous policy violation: you can quote the exact rule text that is broken

4. **Verify before reporting.** Each finding must be confirmed true before you report it (e.g. an "undefined variable" must be pinned down in the code; a policy violation must be confirmed that policy applies to that path). If you can't be sure it's real, don't report it — false positives erode trust and waste the reviewer's time. When in doubt, run the code or the tests rather than guessing.

5. **Output.** One line each: `file:line` — what's wrong + why. If nothing is found, say „无发现" plainly — don't fabricate issues.

## Report structure

Use this exact template:

```
## 审查对象
<target — diff reference / file list / scope>

## 发现
- [严重] file:line — 问题简述（依据：…）
- [提示] file:line — 说明（非阻塞）

## 结论
一句话收尾：是否有阻塞性缺陷 / 是否可交付。
```

Severity labels: **[严重]** = the three high-signal classes above (must fix). **[提示]** = note-only observations that do not block (e.g. dead variables, naming), clearly marked non-blocking.

## False-positive list (never report these)

- Problems that existed before the change
- Code that looks like a bug but is actually correct
- Pedantry a senior engineer wouldn't care about
- Anything a linter catches (don't run a linter just to report it)
- Generic quality concerns ("missing tests", "could be a security issue") unless a policy explicitly requires it
- Rules the code explicitly waives (e.g. a lint-ignore comment)
- Behavior that an existing test pins down as intended contract — unless the user explicitly asks to change that contract