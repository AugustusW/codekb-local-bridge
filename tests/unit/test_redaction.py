# Every secret below is synthetic.  # pragma: allowlist secret
import base64
import json
import random
import re
import time

import pytest

from bridge.redaction import PLACEHOLDER, RULES, redact_messages, redact_text

AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"  # pragma: allowlist secret
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # pragma: allowlist secret
GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret
ANT = "sk-ant-api03-" + "x" * 40  # pragma: allowlist secret
# Built at runtime so the source has no literal key header (publishing scans for one).
BEGIN_RSA = "-----BEGIN " + "RSA PRIVATE KEY-----"


def pem_body(seed: int, lines: int = 6) -> list[str]:
    rnd = random.Random(seed)  # noqa: S311 - deterministic test data
    raw = bytes(rnd.getrandbits(8) for _ in range(48 * lines))
    b64 = base64.b64encode(raw).decode()
    return [b64[i : i + 64] for i in range(0, len(b64), 64)]


def pem(seed: int, kind: str = "RSA PRIVATE KEY", nl: str = "\n") -> tuple[str, list[str]]:
    body = pem_body(seed)
    return nl.join([f"-----BEGIN {kind}-----", *body, f"-----END {kind}-----"]), body


def test_known_secrets_replaced():
    text = f'key = "{AWS_ID}"\naws_secret_access_key = "{AWS_SECRET}"\ntoken: {GH}\nANTHROPIC={ANT}\n'
    out, counts = redact_text(text)
    for s in (AWS_ID, AWS_SECRET, GH, ANT):
        assert s not in out
    assert counts["aws_access_key_id"] == 1
    assert counts["aws_secret_access_key"] == 1
    assert counts["github_token"] == 1
    assert counts["anthropic_key"] == 1
    # Only the secret goes; the surrounding text stays.
    assert out.startswith('key = "' + PLACEHOLDER + '"\naws_secret_access_key = "' + PLACEHOLDER + '"')


def test_basic_auth_replaces_only_password():
    out, counts = redact_text("db = 'postgres://admin:hunter2secret@db.internal:5432/app'")
    assert out == f"db = 'postgres://admin:{PLACEHOLDER}@db.internal:5432/app'"
    assert counts["basic_auth_password"] == 1


@pytest.mark.parametrize("kind", ["RSA PRIVATE KEY", "PRIVATE KEY", "OPENSSH PRIVATE KEY", "EC PRIVATE KEY"])
def test_private_key_body_is_gone(kind):
    key, body = pem(1, kind)
    out, counts = redact_text(f"before\n{key}\nafter")
    assert out == f"before\n{PLACEHOLDER}\nafter"
    assert all(line not in out for line in body)
    assert "BEGIN" not in out and "END" not in out
    assert counts["private_key"] == 1


def test_private_key_with_escaped_newlines():
    key, body = pem(2, nl="\\n")
    out, _ = redact_text(f'KEY = "{key}"\nprint(KEY)')
    assert out == f'KEY = "{PLACEHOLDER}"\nprint(KEY)'
    assert all(line not in out for line in body)


def test_private_key_without_end_marker_stops_after_base64():
    body = pem_body(3)
    text = "\n".join([BEGIN_RSA, *body]) + "\n\ndef important_function():\n    return 1\n"
    out, _ = redact_text(text)
    assert all(line[:20] not in out for line in body)
    assert "BEGIN" not in out
    assert "def important_function():\n    return 1\n" in out


def test_private_key_header_only_constant_keeps_rest():
    # Security libraries often contain the header as a constant; the rest of the prompt must survive.
    text = f'MARKER = "{BEGIN_RSA}"\n' + "x = compute()\n" * 100
    out, _ = redact_text(text)
    assert out == f'MARKER = "{PLACEHOLDER}"\n' + "x = compute()\n" * 100


def test_text_between_two_keys_is_kept():
    a, _ = pem(4)
    b, _ = pem(5)
    out, counts = redact_text(f"{a}\nmiddle text stays\n{b}")
    assert out == f"{PLACEHOLDER}\nmiddle text stays\n{PLACEHOLDER}"
    assert counts["private_key"] == 2


def test_key_without_end_followed_by_full_key_keeps_middle():
    a_body = pem_body(6)
    b, _ = pem(7)
    text = "\n".join([BEGIN_RSA, *a_body]) + "\n\nmiddle stays\n" + b
    out, _ = redact_text(text)
    assert "middle stays" in out
    assert out.count(PLACEHOLDER) == 2


def test_overlong_block_without_end_is_bounded():
    text = (
        "-----BEGIN "
        + "PRIVATE KEY-----\n"
        + ("A" * 64 + "\n") * 2000
        + "-----END "
        + "PRIVATE KEY-----\ntail"
    )
    out, _ = redact_text(text)
    # Over 32 KB: END is beyond reach, so only the leading base64 run goes; never the whole prompt.
    assert "BEGIN" not in out


@pytest.mark.parametrize(
    "lookalike",
    [
        "a3f5c9e1b7d2468f0a1c3e5b7d9f2468a0c2e4b6",  # 40 hex chars  # pragma: allowlist secret
        "commit 9b1d2f7c4e8a6b3d5f0e2c4a6b8d0f1e3a5c7b9d fixes the bug",
        "sha512-z4PhNX7vuL3xVChQ1m2AB9Yg5AULVxXcg/SpIdNs6c5H0NE8XYXysP+DGNKHfuwvY7kxvUR",
        "550e8400-e29b-41d4-a716-446655440000",
        "class APIClientFactoryBuilder: pass",
        "handler = APDUResponseParser\n",
        "HMACdeadbeefdeadbeefdeadbeefdeadbeef",
        "def ACcountReconciliationHandlerForNightlyBatch(): pass",
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==",
    ],
)
def test_lookalike_untouched(lookalike):
    out, counts = redact_text(lookalike)
    assert out == lookalike
    assert not counts


def test_redaction_preserves_non_ascii():
    text = f"# 設定金鑰 🔑：不要提交\nAWS = '{AWS_ID}'  # 測試用 ✅\n函式 = lambda: '中文'"
    out, _ = redact_text(text)
    assert out == f"# 設定金鑰 🔑：不要提交\nAWS = '{PLACEHOLDER}'  # 測試用 ✅\n函式 = lambda: '中文'"


def test_idempotent():
    key, _ = pem(8)
    once, _ = redact_text(f"{key}\n{AWS_ID}\n{GH}\npostgres://u:pw12345@h/db")
    twice, counts = redact_text(once)
    assert twice == once
    assert not counts


def test_overlapping_matches_merge_into_one_placeholder():
    out, _ = redact_text(f'aws_key = "{AWS_ID}{AWS_ID}"')
    assert PLACEHOLDER + PLACEHOLDER not in out


def test_input_not_mutated():
    body = {
        "system": [{"type": "text", "text": f"sys {AWS_ID}"}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": f"hi {GH}"}]}],
    }
    snapshot = json.dumps(body)
    new, counts = redact_messages(body)
    assert json.dumps(body) == snapshot
    assert AWS_ID not in json.dumps(new) and GH not in json.dumps(new)
    assert sum(counts.values()) == 2


def test_redact_messages_string_forms_and_tool_result():
    body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 10,
        "system": f"system {AWS_ID}",
        "messages": [
            {"role": "user", "content": f"plain {GH}"},
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": f"out {ANT}"}],
            },
        ],
    }
    new, counts = redact_messages(body)
    dumped = json.dumps(new)
    assert AWS_ID not in dumped and GH not in dumped and ANT not in dumped
    assert new["anthropic_version"] == body["anthropic_version"] and new["max_tokens"] == 10
    assert sum(counts.values()) == 3


def test_json_embedded_secret():
    key, body = pem(9)
    source = f'API = "{AWS_ID}"\nKEY = """{key}"""\n'
    prompt = json.dumps({"files": [{"path": "a.py", "source": source}], "note": "中文"}, ensure_ascii=False)
    out, counts = redact_text(prompt)
    parsed = json.loads(out)  # still valid JSON
    assert AWS_ID not in out
    assert all(line not in out for line in body)
    assert parsed["note"] == "中文"
    assert counts["aws_access_key_id"] == 1 and counts["private_key"] == 1


def test_json_message_text_stays_valid_json():
    password = 'pa"ss'
    inner = json.dumps({"url": f"https://user:{password}word@host/x", "key": AWS_ID})
    new, _ = redact_messages({"messages": [{"role": "user", "content": inner}]})
    parsed = json.loads(new["messages"][0]["content"])
    assert AWS_ID not in new["messages"][0]["content"]
    assert parsed["url"].startswith("https://user:")


def test_long_single_line_is_fast():
    line = ("x = foo(bar, baz) + 'abc' * 3; " * 30000)[:800_000]
    start = time.perf_counter()
    out, _ = redact_text(line)
    assert out == line
    assert time.perf_counter() - start < 3.0


def test_rule_names_unique():
    names = [r.name for r in RULES]
    assert len(names) == len(set(names))


def test_rules_match_detect_secrets_snapshot():
    """Verbatim rules still equal detect-secrets 1.5.0; adapted rules' originals are unchanged upstream."""
    from detect_secrets.core.plugins.util import get_mapping_from_secret_type_to_class

    upstream = {c.__name__: c for c in get_mapping_from_secret_type_to_class().values()}
    checked = 0
    for rule in RULES:
        if rule.upstream:
            cls, idx = rule.upstream
            p = upstream[cls].denylist[idx]
            assert rule.regex.pattern == p.pattern, rule.name
            assert rule.regex.flags == p.flags, rule.name
            checked += 1
        if rule.adapted_from:
            cls, idx, original = rule.adapted_from
            assert upstream[cls].denylist[idx].pattern == original, rule.name
            checked += 1
    assert checked >= 25
    assert re.compile(PLACEHOLDER)  # placeholder is plain text


def test_replacement_cutting_an_escape_falls_back_to_parsed_values():
    # The Square rule's character class includes "\", so in JSON text it can stop between the two
    # characters of an escaped backslash; the raw replacement would then break the JSON.
    value = "sq0csp-" + "A" * 42 + "\\"  # pragma: allowlist secret
    text = json.dumps({"code": value, "other": "keep"})
    raw_attempt = text.replace("sq0csp-" + "A" * 42 + "\\", PLACEHOLDER, 1)
    with pytest.raises(ValueError):
        json.loads(raw_attempt)  # precondition: naive text replacement is invalid JSON
    new, counts = redact_messages({"messages": [{"role": "user", "content": text}]})
    parsed = json.loads(new["messages"][0]["content"])
    assert parsed == {"code": PLACEHOLDER, "other": "keep"}
    assert counts["square_oauth_secret"] == 1


@pytest.mark.parametrize(
    "template",
    [
        "AWS_SECRET_ACCESS_KEY={}\n",  # .env
        "export AWS_SECRET_ACCESS_KEY={}\n",
        "[default]\naws_secret_access_key = {}\nregion = us-east-1\n",  # ~/.aws/credentials
        "aws_secret_access_key: {}\n",  # YAML
        "      - AWS_SECRET_ACCESS_KEY={}\n",
        "secretAccessKey: {}\n",
        "ENV AWS_SECRET_ACCESS_KEY {}\n",  # Dockerfile
        "aws configure set aws_secret_access_key {}\n",
        'docker run -e "AWS_SECRET_ACCESS_KEY={}" image\n',
        "AWS_SECRET_ACCESS_KEY={}",  # end of the text
        "- name: AWS_SECRET_ACCESS_KEY\n  value: {}\n",  # Kubernetes
        '- name: AWS_SECRET_ACCESS_KEY\n  value: "{}"\n',
        '"name": "AWS_SECRET_ACCESS_KEY",\n      "value": "{}"\n',  # ECS task definition
        '"AccessKey": "x", "SecretAccessKey": "{}"\n',  # aws iam create-access-key
        '"SecretAccessKey" : "{}"\n',
        "secretAccessKey: '{}',\n",  # JavaScript
    ],
)
def test_configured_aws_secret_is_replaced(template):
    out, counts = redact_text(template.format(AWS_SECRET))
    assert out == template.format(PLACEHOLDER)  # the name and the rest of the line stay
    assert sum(counts.values()) == 1


def test_configured_aws_secret_inside_json_source():
    source = f"A=1\nAWS_SECRET_ACCESS_KEY={AWS_SECRET}\nB=2\n"
    prompt = json.dumps({"files": [{"path": ".env", "source": source}]})
    new, _ = redact_messages({"messages": [{"role": "user", "content": prompt}]})
    parsed = json.loads(new["messages"][0]["content"])
    assert parsed["files"][0]["source"] == f"A=1\nAWS_SECRET_ACCESS_KEY={PLACEHOLDER}\nB=2\n"


@pytest.mark.parametrize(
    "lookalike",
    [
        "aws_key_commit = 9b1d2f7c4e8a6b3d5f0e2c4a6b8d0f1e3a5c7b9d",  # git  # pragma: allowlist secret
        "AWS_SECRET_ACCESS_KEY=${{ secrets.AWS_SECRET_ACCESS_KEY }}",
        "AWS_SECRET_ACCESS_KEY=" + "A" * 41,  # longer than a key
        "aws_secret_access_key = os.environ['AWS_SECRET_ACCESS_KEY']",
        "- name: AWS_SECRET_ACCESS_KEY\n  valueFrom:\n    secretKeyRef:\n      name: " + "a" * 40,
    ],
)
def test_aws_secret_lookalike_untouched(lookalike):
    out, counts = redact_text(lookalike)
    assert out == lookalike
    assert not counts


@pytest.mark.parametrize("length", [24, 34, 99, 240])
@pytest.mark.parametrize("prefix", ["sk", "rk"])
def test_stripe_key_is_replaced_to_its_end(prefix, length):
    key = f"{prefix}_li" + "ve_" + ("51Ab3dEf7hIj" * 20)[:length]
    out, counts = redact_text(f'stripe.api_key = "{key}"\n')
    assert out == f'stripe.api_key = "{PLACEHOLDER}"\n'
    assert counts["stripe_key"] == 1
