"""Redaction must hold in the prompt shape CodeKB actually sends: source code inside JSON
string literals (`summarization_packer` json.dumps), where quotes become \\" and line
breaks become the two characters backslash-n. Every secret below is synthetic."""

# pragma: allowlist secret
import json

import pytest

from bridge.redaction import PLACEHOLDER, RULES, _redact_string, redact_messages

A = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"  # 32 lowercase hex
SAMPLES = {  # pragma: allowlist secret
    "aws_access_key_id": "AKIA" + "IOSFODNN7EXAMPLE",
    "aws_secret_access_key": 'aws_secret_access_key = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"',
    "aws_secret_access_key_assigned": "AWS_SECRET_ACCESS_KEY=" + "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "artifactory_token": "AKCp8kq1234567890abcdefXYZ",
    "artifactory_password": "AP6xYz123456789abcd",
    "azure_storage_key": "AccountKey=" + "Ab1+" * 21 + "Ab==",
    "basic_auth_password": "https://deploy:s3cretPassw0rd@example.com/repo",
    "discord_bot_token": "MTIzNDU2Nzg5MDEyMzQ1Njc4.GaBcDe.abcdefghijklmnopqrstuvwxyz0",
    "github_token": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "github_fine_grained_token": "github_" + "pat_11ABCDEFG0123456789_abcdefghijklmnop",
    "gitlab_token": "glpat-" + "x1Y2z3A4b5C6d7E8f9G0",
    "gitlab_runner_token": "GR1348941" + "abcdefghij0123456789",
    "gitlab_ci_token": "glcbt-" + "abcdefghij0123456789",
    "gitlab_incoming_mail_token": "glimt-" + "abcdefghij0123456789abcde",
    "gitlab_trigger_token": "glptt-" + "a" * 40,
    "gitlab_agent_token": "glagent-" + "b" * 50,
    "gitlab_oauth_secret": "gloas-" + "c" * 64,
    "mailchimp_key": A + "-us12",
    "npm_token": "//registry.npmjs.org/:_authToken=npm_" + "Z" * 36,
    "openai_key": "sk-" + "a" * 20 + "T3BlbkFJ" + "b" * 20,
    "openai_project_key": "sk-proj-" + "Q" * 40,
    "anthropic_key": "sk-ant-api03-" + "x" * 40,
    "google_api_key": "AIza" + "S" * 35,
    "huggingface_token": "hf_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123",
    "pypi_token": "pypi-AgEIcHlwaS5vcmc" + "A" * 70,
    "pypi_test_token": "pypi-AgENdGVzdC5weXBpLm9yZw" + "B" * 70,
    "sendgrid_key": "SG." + "a" * 22 + "." + "b" * 43,
    "slack_token": "xoxb-123456789012-abcdefghijkl",
    "slack_webhook": "https://hooks.slack.com/services/T0001/B0002/abcdefXYZ",
    "square_oauth_secret": "sq0csp-" + "C" * 43,
    "stripe_key": "sk_live_" + "D" * 24,
    "telegram_bot_token": "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ",
    "twilio_account_sid": "AC" + A,
    "twilio_api_key": "SK" + A,
    "private_key": "-----BEGIN "
    + "RSA PRIVATE KEY-----\n"
    + "MIIEpAIBAAKCAQEA" * 4
    + "\n-----END "
    + "RSA PRIVATE KEY-----",
}
SECRET_PART = {
    "aws_secret_access_key_assigned": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # pragma: allowlist secret
    "basic_auth_password": "s3cretPassw0rd",
    "azure_storage_key": "Ab1+Ab1+Ab1+",
}


def codekb_prompt(code: str) -> str:
    # Same structure as CodeKB's summarization packer: a tag line, then json.dumps of sections.
    return "<data>\n" + json.dumps([{"functions": [{"id": "m.f", "source": code}]}])


def test_every_rule_has_a_sample():
    assert {r.name for r in RULES} | {"private_key"} == set(SAMPLES)


@pytest.mark.parametrize("name", sorted(SAMPLES))
@pytest.mark.parametrize(
    "layout",
    [
        "line_start",  # secret at the start of a source line
        "double_quoted",  # secret inside a double-quoted literal
    ],
)
def test_rule_holds_inside_codekb_json(name, layout):
    sample = SAMPLES[name]
    if layout == "line_start":
        code = f"def f():\n    pass\n{sample}\nx = 1\n"
    elif name == "aws_secret_access_key":
        code = f"def f():\n    {sample}\n"  # the sample already carries its double quotes
    else:
        code = f'def f():\n    token = "{sample}"\n'
    prompt = codekb_prompt(code)
    out, counts = _redact_string(prompt)
    assert counts[name] >= 1, (name, layout, counts)
    secret = SECRET_PART.get(name, sample.split('"')[1] if name == "aws_secret_access_key" else sample)
    assert secret not in out and json.dumps(secret)[1:-1] not in out
    assert PLACEHOLDER in out
    # The JSON part still parses and the surrounding code survives.
    body = json.loads(out.split("\n", 1)[1])
    assert body[0]["functions"][0]["id"] == "m.f"
    assert "def f():" in body[0]["functions"][0]["source"]


def test_message_level_codekb_shape_is_redacted():
    sample = SAMPLES["aws_secret_access_key"]
    msgs = [
        {"role": "user", "content": [{"type": "text", "text": codekb_prompt(f"def f():\n    {sample}\n")}]}
    ]
    new, counts = redact_messages({"messages": msgs, "max_tokens": 10})
    assert counts["aws_secret_access_key"] == 1
    assert "wJalrXUtnFEMI" not in json.dumps(new)


def test_clean_codekb_prompt_is_unchanged():
    prompt = codekb_prompt('def f(a):\n    """Escape "a" safely."""\n    return a.replace("\\\\", "/")\n')
    out, counts = _redact_string(prompt)
    assert out == prompt and not counts


def test_unterminated_quote_with_escaped_quotes_is_linear():
    """A stray quote followed by many \\" must not make the literal scan quadratic."""
    import time

    for text in ('"' + '\\"' * 100_000, 'x = "' + "a" * 200_000, '"' * 100_000):
        start = time.perf_counter()
        _redact_string(text)
        assert time.perf_counter() - start < 1.0


def test_literal_after_an_unterminated_line_is_still_found():
    sample = SAMPLES["aws_secret_access_key"]
    text = 'broken "line without end\n' + json.dumps({"s": f"def f():\n    {sample}\n"})
    out, counts = _redact_string(text)
    assert counts["aws_secret_access_key"] == 1
    assert "wJalrXUtnFEMI" not in out


def test_reencoded_literal_stays_ascii_safe():
    """A lone surrogate escape next to a secret must not become a raw surrogate (unencodable)."""
    sample = SAMPLES["anthropic_key"]
    text = json.dumps({"s": "\ud83d " + sample})
    out, counts = _redact_string(text)
    assert counts["anthropic_key"] == 1
    out.encode("utf-8")  # raises on a raw lone surrogate
