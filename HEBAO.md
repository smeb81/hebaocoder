# HEBAO.md

Hebao workspace baseline: a general experimentation area (mini-games, small tools, data experiments), not a production repo.

- One top-level directory per experiment, no cross-references; `.hebao/` is the Agent config directory — never write business files there
- Minimal changes, no drive-by refactoring; prefer single-file, zero-dependency experiments
- If tests exist run `npm test`; otherwise run the entry point at least once to confirm it works
- Windows + Git Bash, Node 24 pure ESM; git is local-only, commit messages in Chinese
