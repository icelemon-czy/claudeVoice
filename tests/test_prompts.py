"""Prompt contract: the persona loads and carries the load-bearing rules; the tool schema
is Aliyun's nested shape with the required fields."""
from claudevoice import prompts


def test_persona_loads_with_key_rules():
    text = prompts.PERSONA
    assert len(text) > 500
    for rule in ("relay", "interrupt", "[后台]", "不要再调用", "终端", "语言", "打断"):
        assert rule in text, f"persona missing rule marker: {rule}"


def test_persona_never_approves_by_voice():
    assert "不能替对方答应" in prompts.PERSONA


def test_tools_nested_shape():
    tool = prompts.RELAY_TOOLS[0]
    assert tool["type"] == "function"
    fn = tool["function"]                       # nested, NOT flat
    assert "name" not in tool                   # no flat OpenAI-Realtime shape
    assert fn["name"] == "relay"
    params = fn["parameters"]
    assert params["type"] == "object"
    assert set(params["required"]) == {"text", "interrupt"}
    assert params["properties"]["text"]["type"] == "string"
    assert params["properties"]["interrupt"]["type"] == "boolean"