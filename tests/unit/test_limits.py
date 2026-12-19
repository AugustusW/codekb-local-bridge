import json
from pathlib import Path

import pytest

from bridge.app import create_app
from bridge.config import load_settings
from bridge.errors import AwsError
from bridge.limits import check_max_tokens, estimate_tokens, renamed_models, resolve_model, utc_day

ARN = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-opus-4-6-v1"


@pytest.fixture
def settings(base_env):
    return load_settings(
        {
            **base_env,
            "BRIDGE_MODEL_MAP": json.dumps(
                {"us.anthropic.claude-opus-4-6-v1": "claude-haiku-5-5", ARN: "claude-haiku-5-5"}
            ),
            "BRIDGE_MAX_TOKENS_CAP": "1000",
        }
    )


def test_utc_day_boundary():
    assert utc_day(1766188799) == "2025-12-19"
    assert utc_day(1766188800) == "2025-12-20"


def test_resolve_embed_model(settings):
    assert resolve_model("amazon.titan-embed-text-v2:0", settings) == ("embed", settings.embed_model)


def test_resolve_claude_model(settings):
    assert resolve_model("us.anthropic.claude-opus-4-6-v1", settings) == ("claude", "claude-haiku-5-5")


def test_resolve_arn_key(settings):
    assert resolve_model(ARN, settings) == ("claude", "claude-haiku-5-5")


def test_unknown_model_rejected(settings):
    with pytest.raises(AwsError) as e:
        resolve_model("us.anthropic.claude-something-else", settings)
    assert e.value.code == "ValidationException" and e.value.status == 400
    assert "Model not allowed: us.anthropic.claude-something-else" in e.value.message


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"max_tokens": 0},
        {"max_tokens": -1},
        {"max_tokens": 1001},
        {"max_tokens": "10"},
        {"max_tokens": True},
        {"max_tokens": 1.5},
    ],
)
def test_bad_max_tokens_rejected(settings, body):
    with pytest.raises(AwsError) as e:
        check_max_tokens(body, settings)
    assert e.value.code == "ValidationException"
    assert "max_tokens" in e.value.message


def test_max_tokens_at_cap_allowed(settings):
    check_max_tokens({"max_tokens": 1000}, settings)
    check_max_tokens({"max_tokens": 1}, settings)


def test_estimate_tokens():
    assert estimate_tokens(3000, 500) == 1500
    assert estimate_tokens(0, 1) == 1


@pytest.mark.parametrize(
    "asked,used,renamed",
    [
        ("us.anthropic.claude-sonnet-5-5", "claude-sonnet-5-5", False),
        ("us.anthropic.claude-opus-4-6-v1", "claude-opus-4-6", False),
        ("anthropic.claude-haiku-4-5-20251001-v1:0", "claude-haiku-4-5", False),
        ("us.anthropic.claude-sonnet-5-5", "global.anthropic.claude-sonnet-5-5", False),
        (ARN, "claude-opus-4-6", False),
        (
            ARN.rsplit("/", 1)[0] + "/abc123",
            "claude-opus-5-5",
            False,
        ),
        ("us.anthropic.claude-sonnet-5-5:0", "claude-sonnet-5-5", False),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5-latest", False),
        ("us.anthropic.claude-opus-4-6-v1", ARN.rsplit("/", 1)[0] + "/abc123", False),
        ("eu.anthropic.claude-sonnet-5-5", "claude-sonnet-5-5", False),
        ("us-gov.anthropic.claude-sonnet-5-5", "claude-haiku-5-5", True),
        ("us.anthropic.claude-opus-4-6-v1", "claude-haiku-5-5", True),
        ("us.anthropic.claude-sonnet-5", "claude-sonnet-5-5", True),
        (ARN, "claude-haiku-5-5", True),
    ],
)
def test_renamed_models(asked, used, renamed):
    assert renamed_models({asked: used}) == ([(asked, used)] if renamed else [])


def test_renamed_models_names_only_the_swapped_entry():
    swapped = ("us.anthropic.claude-opus-5-5", "claude-haiku-5-5")
    assert renamed_models({"us.anthropic.claude-sonnet-5-5": "claude-sonnet-5-5", **dict([swapped])}) == [
        swapped
    ]


def test_example_settings_name_one_model(base_env, caplog):
    """The two example files agree, and CodeKB records the model that really answers."""

    def value(path, name):
        lines = (Path(__file__).resolve().parents[2] / "examples" / path).read_text().splitlines()
        return next(line.split("=", 1)[1] for line in lines if line.startswith(f"{name}="))

    raw = value("bridge.env.example", "BRIDGE_MODEL_MAP")
    asked = value("codekb.env.example", "CODEKB_BEDROCK_MODEL_ID")
    assert json.loads(raw)[asked] == "claude-sonnet-5-5"
    create_app(load_settings({**base_env, "BRIDGE_MODEL_MAP": raw}))
    assert "BRIDGE_MODEL_MAP" not in caplog.text
    create_app(load_settings({**base_env, "BRIDGE_MODEL_MAP": json.dumps({asked: "claude-haiku-5-5"})}))
    assert "claude-haiku-5-5" in caplog.text
