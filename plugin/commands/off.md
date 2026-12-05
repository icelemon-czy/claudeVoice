---
description: "Hang up the voice call attached to this session"
disable-model-invocation: true
allowed-tools: Bash(uv run --project /Users/zhiyongchen/Projects/claudeVoice claudevoice stop), Bash(uv run --project /Users/zhiyongchen/Projects/claudeVoice claudevoice status)
---

Hang up the voice call attached to this session. The repo root is: !`echo "${CLAUDE_PLUGIN_ROOT}/.."`

Run `uv run --project <root> claudevoice stop` once (it hands the daemon a stop request), then
`uv run --project <root> claudevoice status` once. Report `ended`/`exiting` as hung up (a falling
tone confirms it), or `absent` as no call running. If it still says `running`, say the stop was
requested but not yet confirmed. Run nothing else.