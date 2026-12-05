---
description: "One-line status of the voice call attached to this session"
disable-model-invocation: true
allowed-tools: Bash(uv run --project /Users/zhiyongchen/Projects/claudeVoice claudevoice status)
---

Report the voice call status for this session. The repo root is: !`echo "${CLAUDE_PLUGIN_ROOT}/.."`

Run `uv run --project <root> claudevoice status` once. Exit code 1 with `"phase":"absent"` is an
answer (no call running), not an error. Report `phase`, `relay`, `pending` and `reconnecting` in
one line. Run nothing else.