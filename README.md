# claudeVoice

给 Claude Code 会话打语音电话 —— 语音服务用**阿里云百炼 Qwen 实时语音**。
你说，它干活，结果读给你听。**口头说"同意"批准不了任何操作**：权限确认只在键盘上回答。

参考 [bettercallgpt](https://github.com/insta-fusion/bettercallgpt)（MIT）的机制，从零实现的简化版。
macOS · Claude Code CLI / Claude 桌面版 Code 标签页 · Python ≥3.12 + [uv](https://docs.astral.sh/uv/)。

## 工作原理

```
麦克风 ─► Qwen 实时语音（闲聊就地答；要动手的 → relay 工具调用）
            ▼
       claudevoice 守护进程（本会话启动，继承会话凭证）
            │ 你的原话 + ⟨v#…⟩ 标记 → 会话消息 socket
            ▼
       Claude Code 干活（权限只能键盘批准）
            │ Stop hook 取最后回复 → inbox
            ▼
       守护进程 → 注入语音会话 → 扬声器播报
```

## 安装

```bash
# 1. 克隆并装依赖
git clone https://github.com/icelemon-czy/claudeVoice
cd claudeVoice
uv sync

# 2. 配置凭证（二选一，见下）
mkdir -p ~/.config/claudevoice
cp .env.example ~/.config/claudevoice/.env
chmod 600 ~/.config/claudevoice/.env
# 编辑该文件填入 key —— 不要贴进聊天

# 3. 装插件（从 GitHub marketplace）
claude plugin marketplace add icelemon-czy/claudeVoice
claude plugin install claudevoice@claudevoice-local
claude plugin enable claudevoice@claudevoice-local

# 4. 自检
uv run claudevoice doctor
```

> 插件命令通过 `uvx --from git+https://github.com/icelemon-czy/claudeVoice@v0.1.3` 运行守护进程，
> 装好即用，无需本地仓库路径。开发时也可 `uv run claudevoice start` 直接跑。

## 配置：两条路线

**路线 A — 订阅 key（`sk-sp-` 开头，Token Plan / Coding Plan）** ✅ 已验证
```
DASHSCOPE_API_KEY=sk-sp-...
QWEN_ENDPOINT=wss://token-plan.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime
QWEN_REALTIME_MODEL=qwen-audio-3.0-realtime-plus
QWEN_VOICE=longanqian
QWEN_VAD=server_vad
```
key 在百炼控制台「我的订阅」页获取。订阅 key 对通用 dashscope 端点会 401，必须用套餐专用端点。

**路线 B — 通用按量付费 key（`sk-` + 32 位十六进制）**
```
DASHSCOPE_API_KEY=sk-...
QWEN_WORKSPACE_ID=llm-...        # 百炼业务空间 ID
QWEN_REALTIME_MODEL=qwen3.8-omni-flash-realtime
QWEN_VOICE=Tina
QWEN_VAD=semantic_vad
```

## 🎧 音频设备：跟随 Mac 当前配置

通话不绑定设备：用 Mac 此刻的输入/输出——**连着 AirPods 就是 AirPods，没连就是内置麦克风/扬声器**；通话中系统默认设备变了（AirPods 连上/断开、合盖），也会自动切过去。

- 想固定某个设备：`CLAUDEVOICE_INPUT_DEVICE=AirPods`（子串匹配设备名）。固定了却没连接，通话不会开始，并说明是哪个设备。
- **MacBook 合盖时内置麦克风被硬件禁用**（所有 App 收到静音，与权限无关）。合盖外接显示器时：连上 AirPods / 外接麦克风，或开盖。
- `claudevoice doctor` 会列出解析到的输入/输出设备。

## 使用

| 命令 | 作用 |
|---|---|
| `/claudevoice:on` | 在当前会话开始通话（会请求一次启动批准） |
| `/claudevoice:status` | 一行状态 |
| `/claudevoice:off` | 挂断 |
| `voice-monitor` | 打开 🎙 监控面板（状态/模型/音色/统计 + 开始/挂断按钮） |

或直接说"挂断吧"。安静 10 分钟自动挂断。建议戴耳机（WebSocket 无服务端回声消除）。

输入框上方还有一条快捷带：🎙 语音通话 / ⏹ 挂断 / 📊 监控面板（显示模型、音色、relay、已听句数、派活次数、待办）。命令面板里可用 `voice-monitor` 命令打开监控面板。

### 默认自动开始通话

在 `~/.config/claudevoice/.env` 中设置：

```
CLAUDEVOICE_AUTO_START=1
```

此后**每个新的 Claude Code 会话**都会自动开始语音通话，无需手动按按钮或输入 `/claudevoice:on`。
如果已有通话在运行（例如上一个会话留下的守护进程仍存活），则不会重复开始。
也可以把该变量放进真实环境变量中，但真实环境变量的优先级**低于** `.env` 文件（与 `config.py` 一致：文件里的值覆盖环境变量）。

## 安全设计

- **语音永不批准权限**：守护进程没有按键面，权限确认只能你在键盘上回答。
- **启动默认需你批准**：`on` 命令不在白名单，开麦+付费连接前会弹确认。若显式设置 `CLAUDEVOICE_AUTO_START=1`，新会话会自动开始通话，无需批准。
- **什么离开你的电脑**：麦克风音频 + 语音聊天所需内容（你的提示、Claude 的进度/结果）发给你配置的阿里云语音服务。通话状态留在本地（`0700`），不含文本预览/token。
- **只接入启动它的会话**：peer-pid 校验先于鉴权；写开始即不重发。
- 密钥不进 argv/日志/状态文件。

## 架构与开发

模块见 [claudevoice/](claudevoice/)：`config`（凭证/脱敏/URI）、`relay`（消息 socket）、`state`（状态/inbox）、`qwen`（协议适配，omni/audio 双家族）、`audio`（双锁播放槽/打断）、`strategy`（claim-join 派发）、`daemon`（生命周期）、`cli`。

```bash
uv run pytest          # 153 个单元测试
uv run claudevoice doctor
```

机制移植自 bettercallgpt（MIT，StoryArcade），见 [NOTICE.md](NOTICE.md)。许可 MIT，见 [LICENSE](LICENSE)。

## Phase 2（聊天版）

`mcpb/` 提供 Claude 桌面版**聊天标签**的桌面扩展（MCPB），复用同一语音核心，通过 MCP 工具循环对话。见 [mcpb/README.md](mcpb/README.md)。