# claudeVoice

给 Claude Code 会话打语音电话 —— 语音服务用**阿里云百炼 Qwen-Omni-Realtime**。
你说，它干活，结果读给你听。口头说"同意"批准不了任何操作：权限确认只在键盘上回答。

参考 [bettercallgpt](https://github.com/insta-fusion/bettercallgpt)（MIT）的机制，从零实现的简化版。
macOS · Claude Code CLI / Claude 桌面版 Code 标签页 · Python ≥3.12 + [uv](https://docs.astral.sh/uv/)。

> 状态：开发中（Phase 1）。完整文档在实现步骤 9 补全。

## 快速开始（开发）

```bash
uv sync
mkdir -p ~/.config/claudevoice && cp .env.example ~/.config/claudevoice/.env
chmod 600 ~/.config/claudevoice/.env   # 然后把百炼 API Key 和业务空间 ID 填进去
uv run claudevoice doctor
```

插件安装（仓库原位加载）：

```
/plugin marketplace add /Users/zhiyongchen/Projects/claudeVoice
/plugin install claudevoice@claudevoice-local
```

然后 `/claudevoice:on` 开始通话，`/claudevoice:off` 挂断。建议戴耳机（WebSocket 路径无服务端回声消除）。

## 许可

MIT，见 [LICENSE](LICENSE)。机制移植自 bettercallgpt（MIT，StoryArcade），见 [NOTICE.md](NOTICE.md)。