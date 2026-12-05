---
description: "Hang up the voice call attached to this session"
disable-model-invocation: true
allowed-tools: Bash(uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.0 claudevoice stop), Bash(uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.0 claudevoice status)
---

Hang up the voice call attached to this session.

Run `uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.0 claudevoice stop` once
(it hands the daemon a stop request), then
`uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.0 claudevoice status` once.
Report `ended`/`exiting` as hung up (a falling tone confirms it), or `absent` as no call running.
If it still says `running`, say the stop was requested but not yet confirmed. Run nothing else.