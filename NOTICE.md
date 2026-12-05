# Notices

claudeVoice is an independent, from-scratch implementation. Several of its mechanisms are
adapted from **bettercallgpt** (https://github.com/insta-fusion/bettercallgpt), MIT licensed,
Copyright (c) 2026 StoryArcade. Adapted files carry a header comment naming their source.
The patterns adapted include:

- the messaging-socket relay transport (peer-pid proof before auth, write-started-never-replayed)
  — from `voice/backend/claude_code/relay.py`
- the playback sink's two-lock design, poison-set interruption and abort-then-restart
  — from `voice/audio/io.py`
- the function-strategy join (dispatch only after the input transcript; refusals, not guesses)
  — from `voice/live/strategy_function.py`
- the config snapshot / redaction contract — from `voice/config.py`
- the daemon's status/control state-directory lifecycle — from `voice/app/daemon.py`
- the persona prompt's rules (rewritten in Chinese, not copied) — from `voice/prompts/`
- the plugin command pattern (one background Bash call; tag semantics) — from `plugin/commands/on.md`

bettercallgpt's MIT license text:

```
MIT License

Copyright (c) 2026 StoryArcade

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```