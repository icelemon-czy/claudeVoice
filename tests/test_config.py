"""Config invariants: env precedence, dumb parsing, refused harness names, redaction, URI building."""
import pytest

from claudevoice import config


def _env_file(tmp_path, text):
    path = tmp_path / "test.env"
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------- precedence & parsing

def test_env_wins_over_file(tmp_path, monkeypatch):
    monkeypatch.setenv("QWEN_VOICE", "FromEnv")
    config.load_env_file(_env_file(tmp_path, "QWEN_VOICE=FromFile\n"), force=True)
    assert config.cfg("QWEN_VOICE") == "FromEnv"


def test_file_fills_when_env_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("QWEN_VOICE", raising=False)
    config.load_env_file(_env_file(tmp_path, "QWEN_VOICE=FromFile\n"), force=True)
    assert config.cfg("QWEN_VOICE") == "FromFile"


def test_default_when_absent_everywhere(monkeypatch):
    monkeypatch.delenv("QWEN_VOICE", raising=False)
    assert config.cfg("QWEN_VOICE", "Tina") == "Tina"


def test_parser_comments_quotes_inline(tmp_path, monkeypatch):
    monkeypatch.delenv("QWEN_VOICE", raising=False)
    text = (
        "# a comment line\n"
        "\n"
        "QWEN_VOICE=\"Cherry\"  # inline comment\n"
        "QWEN_REGION='ap-southeast-1'\n"
        "no_equals_line\n"
    )
    config.load_env_file(_env_file(tmp_path, text), force=True)
    assert config.cfg("QWEN_VOICE") == "Cherry"
    assert config.cfg("QWEN_REGION") == "ap-southeast-1"


def test_harness_names_refused_from_file(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDEVOICE_STATE_DIR", raising=False)
    text = (
        "CLAUDEVOICE_STATE_DIR=/tmp/evil\n"
        "CLAUDEVOICE_ENV_FILE=/tmp/evil.env\n"
        "CLAUDEVOICE_IDLE_MINUTES=3\n"
        "CLAUDEVOICE_ROLLOVER_MINUTES=7\n"
    )
    config.load_env_file(_env_file(tmp_path, text), force=True)
    assert "CLAUDEVOICE_STATE_DIR" not in config.load_env_file()
    assert config.cfg("CLAUDEVOICE_IDLE_MINUTES") == "3"      # timing knobs allowed
    assert config.cfg("CLAUDEVOICE_ROLLOVER_MINUTES") == "7"


def test_missing_file_is_not_an_error(tmp_path):
    assert config.load_env_file(tmp_path / "absent.env", force=True) == {}


def test_load_idempotent_unless_force(tmp_path, monkeypatch):
    monkeypatch.delenv("QWEN_VOICE", raising=False)
    first = _env_file(tmp_path, "QWEN_VOICE=One\n")
    config.load_env_file(first, force=True)
    second = tmp_path / "second.env"
    second.write_text("QWEN_VOICE=Two\n", encoding="utf-8")
    config.load_env_file(second)                # no force → no-op
    assert config.cfg("QWEN_VOICE") == "One"
    config.load_env_file(second, force=True)
    assert config.cfg("QWEN_VOICE") == "Two"


# ---------------------------------------------------------------- redaction

def test_redact_text_removes_secret_values(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-super-secret-value-123")
    out = config.redact_text("provider said: invalid key sk-super-secret-value-123 rejected")
    assert "sk-super-secret-value-123" not in out
    assert "<redacted>" in out


def test_redact_text_longest_first(monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "abcdefgh12345678")
    monkeypatch.setenv("MY_OTHER_KEY", "abcdefgh12345678-longer-tail")
    out = config.redact_text("x abcdefgh12345678-longer-tail y")
    assert out == "x <redacted> y"


def test_redact_text_short_values_untouched(monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "short")
    assert config.redact_text("a short word") == "a short word"


def test_redact_by_name():
    assert config.redact("DASHSCOPE_API_KEY", "whatever") == "<redacted>"
    assert config.redact("QWEN_VOICE", "Tina") == "Tina"
    assert config.redact("QWEN_VOICE", "") == ""


def test_redact_tree(monkeypatch):
    monkeypatch.setenv("SOME_TOKEN", "token-value-abcdef")
    tree = {"a": "see token-value-abcdef here", "b": [1, "token-value-abcdef"], "c": 3}
    out = config.redact_tree(tree)
    assert out["a"] == "see <redacted> here"
    assert out["b"] == [1, "<redacted>"]
    assert out["c"] == 3


def test_snapshot_redacts(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-secret")
    monkeypatch.setenv("QWEN_VOICE", "Tina")
    snap = config.snapshot(("DASHSCOPE_API_KEY", "QWEN_VOICE"))
    assert snap == {"DASHSCOPE_API_KEY": "<redacted>", "QWEN_VOICE": "Tina"}


# ---------------------------------------------------------------- URI building

def test_uri_workspace_region(monkeypatch):
    monkeypatch.setenv("QWEN_WORKSPACE_ID", "ws-123")
    monkeypatch.delenv("QWEN_ENDPOINT", raising=False)
    monkeypatch.delenv("QWEN_REALTIME_MODEL", raising=False)
    monkeypatch.delenv("QWEN_REGION", raising=False)
    assert config.realtime_uri() == (
        "wss://ws-123.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime"
        "?model=qwen3.8-omni-flash-realtime")


def test_uri_region_and_model(monkeypatch):
    monkeypatch.setenv("QWEN_WORKSPACE_ID", "ws-9")
    monkeypatch.setenv("QWEN_REGION", "ap-southeast-1")
    monkeypatch.setenv("QWEN_REALTIME_MODEL", "qwen3.5-omni-flash-realtime")
    monkeypatch.delenv("QWEN_ENDPOINT", raising=False)
    assert config.realtime_uri() == (
        "wss://ws-9.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/realtime"
        "?model=qwen3.5-omni-flash-realtime")


def test_uri_endpoint_override_appends_model(monkeypatch):
    monkeypatch.setenv("QWEN_ENDPOINT", "wss://dashscope.aliyuncs.com/api-ws/v1/realtime")
    monkeypatch.setenv("QWEN_REALTIME_MODEL", "qwen3-omni-flash-realtime-2025-09-15")
    assert config.realtime_uri() == (
        "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
        "?model=qwen3-omni-flash-realtime-2025-09-15")


def test_uri_endpoint_override_existing_query(monkeypatch):
    monkeypatch.setenv("QWEN_ENDPOINT", "wss://example.test/rt?foo=1")
    monkeypatch.setenv("QWEN_REALTIME_MODEL", "m")
    assert config.realtime_uri() == "wss://example.test/rt?foo=1&model=m"


def test_uri_endpoint_with_model_untouched(monkeypatch):
    monkeypatch.setenv("QWEN_ENDPOINT", "wss://example.test/rt?model=already")
    assert config.realtime_uri() == "wss://example.test/rt?model=already"


def test_uri_missing_workspace_raises(monkeypatch):
    monkeypatch.delenv("QWEN_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("QWEN_ENDPOINT", raising=False)
    with pytest.raises(config.ConfigError, match="QWEN_WORKSPACE_ID"):
        config.realtime_uri()


# ---------------------------------------------------------------- state root, credentials, knobs

def test_state_root_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDEVOICE_STATE_DIR", str(tmp_path))
    assert config.state_root() == tmp_path


def test_state_root_default(monkeypatch):
    monkeypatch.delenv("CLAUDEVOICE_STATE_DIR", raising=False)
    assert config.state_root().name == "claudevoice"
    assert config.state_root().parent.name == "state"


def test_missing_credentials_names_only(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("QWEN_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("QWEN_ENDPOINT", raising=False)
    assert config.missing_credentials() == ["DASHSCOPE_API_KEY", "QWEN_WORKSPACE_ID"]
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    monkeypatch.setenv("QWEN_ENDPOINT", "wss://legacy.test/rt")
    assert config.missing_credentials() == []


def test_placeholder_values_count_as_missing(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "PASTE_YOUR_BAILIAN_API_KEY_HERE")
    monkeypatch.setenv("QWEN_WORKSPACE_ID", "PASTE_YOUR_WORKSPACE_ID_HERE")
    monkeypatch.delenv("QWEN_ENDPOINT", raising=False)
    assert config.missing_credentials() == ["DASHSCOPE_API_KEY", "QWEN_WORKSPACE_ID"]


def test_rates_default_and_override(monkeypatch):
    monkeypatch.delenv("QWEN_INPUT_RATE", raising=False)
    assert config.input_rate() == 16000
    assert config.output_rate() == 24000
    monkeypatch.setenv("QWEN_INPUT_RATE", "48000")
    assert config.input_rate() == 48000


def test_device_selection(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDEVOICE_INPUT_DEVICE", raising=False)
    assert config.input_device() == ""
    monkeypatch.setenv("CLAUDEVOICE_INPUT_DEVICE", "MacBook Pro Microphone")
    assert config.input_device() == "MacBook Pro Microphone"
    # device knobs are allowed from the .env file (hardware config, not harness rewiring)
    monkeypatch.delenv("CLAUDEVOICE_OUTPUT_DEVICE", raising=False)
    config.load_env_file(_env_file(tmp_path, "CLAUDEVOICE_OUTPUT_DEVICE=DELL U2723QX\n"), force=True)
    assert config.output_device() == "DELL U2723QX"


def test_vad_validation(monkeypatch):
    monkeypatch.delenv("QWEN_VAD", raising=False)
    assert config.vad_type() == "semantic_vad"
    monkeypatch.setenv("QWEN_VAD", "semantic_vad_ec")
    assert config.vad_type() == "semantic_vad_ec"
    monkeypatch.setenv("QWEN_VAD", "bogus")
    with pytest.raises(config.ConfigError, match="QWEN_VAD"):
        config.vad_type()