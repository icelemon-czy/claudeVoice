# claudeVoice — Chat 标签版（MCPB 桌面扩展）

让 Claude 桌面版的**普通聊天**也能语音对话：复用 Code 版同一套语音内核（阿里云 Qwen 实时语音），
通过 MCP 工具循环驱动。你说 → Claude 干活 → 语音播报。

## 工具循环

| 工具 | 作用 |
|---|---|
| `voice_start` | 开始通话（开麦、连 Qwen） |
| `voice_listen(timeout_seconds)` | 长轮询取下一条语音派活请求 |
| `voice_say(text)` | 把结果语音播报给你 |
| `voice_status` | 一行状态 |
| `voice_end` | 挂断 |

Claude 聊天端的流程：`voice_start` →（你说话）→ `voice_listen` 取请求 → 用聊天工具干活 → `voice_say` 播报 → 再 `voice_listen` ……你说"挂断"→ `voice_end`。

## 配置

复用 `~/.config/claudevoice/.env`（与 Code 版相同）。也可在安装时通过扩展的 user_config 填 key/端点/设备（留空则用 .env）。

⚠️ **麦克风**：MacBook 合盖会硬件禁用内置麦——用 AirPods/外接麦（`CLAUDEVOICE_INPUT_DEVICE=AirPods`）或开盖。

## 安装方式

### 方式一：直接注册 MCP 服务器（最简单，个人使用推荐）

编辑 `~/Library/Application Support/Claude/claude_desktop_config.json`，加入：

```json
{
  "mcpServers": {
    "claudevoice": {
      "command": "uv",
      "args": ["run", "--project", "/Users/zhiyongchen/Projects/claudeVoice",
               "--extra", "mcp", "python", "-m", "claudevoice.mcp_server"]
    }
  }
}
```

重启 Claude 桌面版，聊天里即可用语音工具。

### 方式二：MCPB 扩展包

```bash
npx @anthropic-ai/mcpb pack /Users/zhiyongchen/Projects/claudeVoice/mcpb
# 生成 claudevoice.mcpb → 桌面版 设置 → 扩展 → 安装
```

> 本 bundle 的 `pyproject.toml` 用绝对路径依赖本地仓库（个人使用）。要分享给他人，把 `claudevoice` 包源码拷进 `mcpb/` 改为自包含。

## 与 Code 版的区别

- Code 版：语音请求经消息 socket 注入编程会话，Stop hook 回读结果（守护进程 + 插件）。
- Chat 版：语音请求进队列，Claude 聊天端用 `voice_listen`/`voice_say` 工具循环（MCP 服务器，无 socket/hook/插件）。
- 两者共享 `audio`/`qwen`/`strategy`/`prompts` 内核。