"""The persona prompt and the relay tool schema (Aliyun's NESTED function shape).

The prompt is markdown so it can be tuned without touching code. Rules adapted from
bettercallgpt (MIT License, StoryArcade) — voice/prompts/core.md, providers/relay_tool.md,
backends/terminal.md — rewritten in Chinese, not copied.
"""
from pathlib import Path

PERSONA = (Path(__file__).resolve().parent / "prompts" / "persona.md").read_text(encoding="utf-8")

RELAY_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "relay",
            "description": "把操作者这句话交给后台的 Claude Code(会写代码、跑命令、改文件、停任务的那个 agent)。凡是要动手的事都交给他。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "他要后台做的事，用他自己的话说；不扩写，不补他没提的要求。",
                    },
                    "interrupt": {
                        "type": "boolean",
                        "description": "true=打断后台正在做的事(纠正、停止、改要求)；false=排在后面。",
                    },
                },
                "required": ["text", "interrupt"],
            },
        },
    },
]