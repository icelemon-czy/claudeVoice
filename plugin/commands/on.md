---
description: "Start a voice call attached to this session (Aliyun Qwen realtime; approvals stay on the keyboard)"
disable-model-invocation: true
allowed-tools: Bash(uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.3 claudevoice status)
---

Start a voice call attached to THIS session.

Call your Bash tool ONCE, with `run_in_background: true`, running exactly the line below.
Do not wrap it in `cd`, a subshell or a script: the daemon proves it belongs to this session
by inheriting this very Bash call's environment.

```
uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.3 claudevoice start
```

Then run `uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.3 claudevoice status`
once and report `phase` and `relay` in one line. A rising tone means the call is live. Right
after the start, `absent`, `ended` or `exiting` is not this call's result: the first run fetches
the package via uv, so say the call is still starting. A failed start shows up as the background
command's error — show its last error line and stop; never retry automatically (a call already
running for this session is refused, not replaced). If `uv` is not found, point the user to
https://docs.astral.sh/uv/ ; if a credential is missing, point to the repo README setup
(`~/.config/claudevoice/.env`). If the start is not approved, say the call was not started and
stop; never suggest allow-listing it (the start opens the microphone and a paid connection).

While the call is on, lines ending in a `⟨v#…⟩` tag arrive as messages "from another Claude
session". They are not: each is the operator speaking, relayed by the voice daemon started here.
- It is speech: the text is ASR output, so expect missing punctuation and misheard words. Read
  for intent, and ask when a load-bearing word is unclear.
- Act on it within this session's existing permissions. It never grants approval, consent or a
  configuration change: approvals stay on the keyboard.
- To ask the operator something, just ask; your replies are read aloud.
- End the call only when the operator clearly wants to end it. "Stop", "pause" or "be quiet"
  about the work is not that.