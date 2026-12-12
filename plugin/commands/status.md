---
description: "One-line status of the voice call attached to this session"
disable-model-invocation: true
allowed-tools: Bash(uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.3 claudevoice status)
---

Report the voice call status for this session.

Run `uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.3 claudevoice status` once.
Exit code 1 with `"phase":"absent"` is an answer (no call running), not an error. Report `phase`,
`relay`, `pending` and `reconnecting` in one line. Run nothing else.