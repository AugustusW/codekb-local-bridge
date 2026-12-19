"""Secret redaction before prompts leave the machine (anthropic and batch backends).

Rules marked `upstream=` are copied verbatim from detect-secrets 1.5.0 plugin denylists
(by Yelp, Inc., Apache-2.0; see NOTICE). Rules marked `adapted_from=` were
rewritten for the reasons noted next to them; the upstream text is kept so a snapshot
test notices when detect-secrets changes it. detect-secrets itself is not a runtime
dependency: its `secret_value` is not always the whole secret and it reports no positions.

Scope: high-confidence secret shapes only (cloud keys, private key blocks, common service
tokens). No entropy rules (they flag hashes and identifiers and would corrupt source
code), no JWT, no personal data. This is not a replacement for the AWS guardrail.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from dataclasses import dataclass

PLACEHOLDER = "[REDACTED-SECRET]"
PEM_MAX_BYTES = 32 * 1024


@dataclass(frozen=True)
class Rule:
    name: str
    regex: re.Pattern
    group: int = 0
    upstream: tuple[str, int] | None = None  # copied verbatim from (detector, denylist index)
    adapted_from: tuple[str, int, str] | None = None  # (detector, index, upstream pattern text)


def _r(name, pattern, flags=0, group=0, upstream=None, adapted_from=None) -> Rule:
    return Rule(name, re.compile(pattern, flags), group, upstream, adapted_from)


_I = re.IGNORECASE

RULES: tuple[Rule, ...] = (
    _r(
        "aws_access_key_id",
        r"(?:A3T[A-Z0-9]|ABIA|ACCA|AKIA|ASIA)[0-9A-Z]{16}",
        upstream=("AWSKeyDetector", 0),
    ),
    # Only group 1 (the key itself); note the upstream rule needs "aws" within 20 chars before it.
    _r(
        "aws_secret_access_key",
        r"aws.{0,20}?(?:key|pwd|pw|password|pass|token).{0,20}?[\'\"]([0-9a-zA-Z/+]{40})[\'\"]",
        _I,
        group=1,
        upstream=("AWSKeyDetector", 1),
    ),
    # The same key as configuration writes it: .env, ~/.aws/credentials, YAML, Dockerfile, the AWS
    # CLI's JSON, and the name/value pairs of Kubernetes and ECS. Quotes may be missing, so it must
    # follow the name directly and be exactly 40 characters. 40 hex digits are a git commit, not a key.
    _r(
        "aws_secret_access_key_assigned",
        r"(?:aws.{0,20}?(?:key|pwd|pw|password|pass|token)[\w-]{0,20}|secret_?access_?key)"
        r"[\"']?(?:[ \t]*[=:][ \t]*|[ \t]+|,?\s{0,80}[\"']?value[\"']?[ \t]*[=:][ \t]*)[\"']?"
        r"(?![0-9a-f]{40}(?![0-9a-z/+]))([0-9a-z/+]{40})(?![0-9a-z/+=])",
        _I,
        group=1,
    ),
    # Upstream consumes the leading/trailing separator; lookarounds keep the context intact.
    _r(
        "artifactory_token",
        r"(?<![^\s=:\"])AKC[a-zA-Z0-9]{10,}(?![^\s\"])",
        adapted_from=("ArtifactoryDetector", 0, r'(?:\s|=|:|"|^)AKC[a-zA-Z0-9]{10,}(?:\s|"|$)'),
    ),
    # Upstream `AP[\dABCDEF]` matches CamelCase identifiers (APIClient...); real ones start AP6.
    _r(
        "artifactory_password",
        r"(?<![^\s=:\"])AP6[a-zA-Z0-9]{8,}(?![^\s\"])",
        adapted_from=("ArtifactoryDetector", 1, r'(?:\s|=|:|"|^)AP[\dABCDEF][a-zA-Z0-9]{8,}(?:\s|"|$)'),
    ),
    # Keep the "AccountKey=" label, replace only the key.
    _r(
        "azure_storage_key",
        r"(?<=AccountKey=)[a-zA-Z0-9+\/=]{88}",
        adapted_from=("AzureStorageKeyDetector", 0, r"AccountKey=[a-zA-Z0-9+\/=]{88}"),
    ),
    # Only the password part of user:password@ in a URL.
    _r(
        "basic_auth_password",
        r"://[^:/\?\#\[\]@!\$\&'\(\)\*\+,;=\s]+:([^:/\?\#\[\]@!\$\&'\(\)\*\+,;=\s]+)@",
        group=1,
        upstream=("BasicAuthDetector", 0),
    ),
    _r(
        "discord_bot_token",
        r"[MNO][a-zA-Z\d_-]{23,25}\.[a-zA-Z\d_-]{6}\.[a-zA-Z\d_-]{27}",
        upstream=("DiscordBotTokenDetector", 0),
    ),
    _r("github_token", r"(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{36}", upstream=("GitHubTokenDetector", 0)),
    _r("github_fine_grained_token", r"github_pat_[A-Za-z0-9_]{22,255}"),
    _r(
        "gitlab_token",
        r"(glpat|gldt|glft|glsoat|glrt)-[A-Za-z0-9_\-]{20,50}(?!\w)",
        upstream=("GitLabTokenDetector", 0),
    ),
    _r("gitlab_runner_token", r"GR1348941[A-Za-z0-9_\-]{20,50}(?!\w)", upstream=("GitLabTokenDetector", 1)),
    _r(
        "gitlab_ci_token",
        r"glcbt-([0-9a-fA-F]{2}_)?[A-Za-z0-9_\-]{20,50}(?!\w)",
        upstream=("GitLabTokenDetector", 2),
    ),
    _r("gitlab_incoming_mail_token", r"glimt-[A-Za-z0-9_\-]{25}(?!\w)", upstream=("GitLabTokenDetector", 3)),
    _r("gitlab_trigger_token", r"glptt-[A-Za-z0-9_\-]{40}(?!\w)", upstream=("GitLabTokenDetector", 4)),
    _r("gitlab_agent_token", r"glagent-[A-Za-z0-9_\-]{50,1024}(?!\w)", upstream=("GitLabTokenDetector", 5)),
    _r("gitlab_oauth_secret", r"gloas-[A-Za-z0-9_\-]{64}(?!\w)", upstream=("GitLabTokenDetector", 6)),
    _r("mailchimp_key", r"[0-9a-z]{32}-us[0-9]{1,2}", upstream=("MailchimpDetector", 0)),
    # Upstream `//.+/` and trailing `.*` run to the end of the line (slow on long single lines).
    _r(
        "npm_token",
        r"/:_authToken=\s*(npm_[A-Za-z0-9_]{20,}|[A-Fa-f0-9-]{36})",
        group=1,
        adapted_from=("NpmDetector", 0, r"\/\/.+\/:_authToken=\s*((npm_.+)|([A-Fa-f0-9-]{36})).*"),
    ),
    _r(
        "openai_key",
        r"sk-[A-Za-z0-9-_]*[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}",
        upstream=("OpenAIDetector", 0),
    ),
    _r("openai_project_key", r"sk-proj-[A-Za-z0-9_-]{20,}"),
    _r("anthropic_key", r"sk-ant-[A-Za-z0-9_-]{20,}"),
    _r("google_api_key", r"AIza[0-9A-Za-z_-]{35}"),
    _r("huggingface_token", r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}"),
    _r("pypi_token", r"pypi-AgEIcHlwaS5vcmc[A-Za-z0-9-_]{70,}", upstream=("PypiTokenDetector", 0)),
    _r(
        "pypi_test_token", r"pypi-AgENdGVzdC5weXBpLm9yZw[A-Za-z0-9-_]{70,}", upstream=("PypiTokenDetector", 1)
    ),
    _r("sendgrid_key", r"SG\.[a-zA-Z0-9_-]{22}\.[a-zA-Z0-9_-]{43}", upstream=("SendGridDetector", 0)),
    _r("slack_token", r"xox(?:a|b|p|o|s|r)-(?:\d+-)+[a-z0-9]+", _I, upstream=("SlackDetector", 0)),
    _r(
        "slack_webhook",
        r"https://hooks\.slack\.com/services/T[a-zA-Z0-9_]+/B[a-zA-Z0-9_]+/[a-zA-Z0-9_]+",
        _I | re.VERBOSE,
        upstream=("SlackDetector", 1),
    ),
    _r("square_oauth_secret", r"sq0csp-[0-9A-Za-z\\\-_]{43}", upstream=("SquareOAuthDetector", 0)),
    # Upstream stops after 24 characters; newer keys are longer, and their rest would stay.
    _r(
        "stripe_key",
        r"(?:r|s)k_live_[0-9a-zA-Z]{24,}",
        adapted_from=("StripeDetector", 0, r"(?:r|s)k_live_[0-9a-zA-Z]{24}"),
    ),
    # Upstream has no boundaries, so it also matches inside longer digit/word runs.
    _r(
        "telegram_bot_token",
        r"(?<![\w:])\d{8,10}:[0-9A-Za-z_-]{35}(?![\w-])",
        adapted_from=("TelegramBotTokenDetector", 0, r"\d{8,10}:[0-9A-Za-z_-]{35}"),
    ),
    # Upstream matches "AC"/"SK" anywhere, e.g. inside HMAC0123... or MASK... identifiers.
    _r(
        "twilio_account_sid",
        r"(?<![A-Za-z0-9])AC[a-z0-9]{32}(?![A-Za-z0-9])",
        adapted_from=("TwilioKeyDetector", 0, r"AC[a-z0-9]{32}"),
    ),
    _r(
        "twilio_api_key",
        r"(?<![A-Za-z0-9])SK[a-z0-9]{32}(?![A-Za-z0-9])",
        adapted_from=("TwilioKeyDetector", 1, r"SK[a-z0-9]{32}"),
    ),
)

# Private key blocks: our own rule (detect-secrets only flags the BEGIN line).
# Line breaks may be real or the two characters backslash-n (a key inside a string literal).
_NL = r"(?:\r?\n|\\r\\n|\\n)"
_PEM_BEGIN = re.compile(
    r"-----BEGIN ("
    r"(?:RSA |DSA |EC |OPENSSH |ENCRYPTED |SSH2 ENCRYPTED )?PRIVATE KEY"
    r"|PGP PRIVATE KEY BLOCK"
    r")-----"
)
# Without a matching END, take only the header plus the base64 lines right after it
# (lines of 16+ base64 characters), never the rest of the prompt.
_PEM_BODY_LINES = re.compile(
    rf"(?:{_NL}[A-Za-z0-9+/]{{16,}}={{0,2}})*(?:{_NL}[A-Za-z0-9+/]{{1,15}}={{0,2}}(?={_NL}|$))?"
)
_PUTTY = re.compile(r"PuTTY-User-Key-File-[23]:")
_PUTTY_END = re.compile(r"Private-MAC: [0-9a-fA-F]+")


def _pem_spans(text: str) -> list[tuple[int, int, str]]:
    spans = []
    begins = list(_PEM_BEGIN.finditer(text))
    for i, m in enumerate(begins):
        limit = min(m.end() + PEM_MAX_BYTES, begins[i + 1].start() if i + 1 < len(begins) else len(text))
        end_marker = f"-----END {m.group(1)}-----"
        end = text.find(end_marker, m.end(), limit)
        if end != -1:
            spans.append((m.start(), end + len(end_marker), "private_key"))
        else:
            body = _PEM_BODY_LINES.match(text, m.end(), limit)
            spans.append((m.start(), body.end() if body else m.end(), "private_key"))
    for m in _PUTTY.finditer(text):
        end = _PUTTY_END.search(text, m.end(), min(len(text), m.end() + PEM_MAX_BYTES))
        spans.append((m.start(), end.end() if end else m.end(), "private_key"))
    return spans


def redact_text(text: str) -> tuple[str, Counter]:
    counts: Counter = Counter()
    spans = _pem_spans(text)
    for rule in RULES:
        for m in rule.regex.finditer(text):
            start, end = m.span(rule.group)
            if start < end:
                spans.append((start, end, rule.name))
    if not spans:
        return text, counts
    for _, _, name in spans:
        counts[name] += 1
    spans.sort()
    out, pos, cur_start, cur_end = [], 0, None, None
    for start, end, _ in spans:
        if cur_end is not None and start <= cur_end:
            cur_end = max(cur_end, end)
            continue
        if cur_end is not None:
            out.append(text[pos:cur_start])
            out.append(PLACEHOLDER)
            pos = cur_end
        cur_start, cur_end = start, end
    out.append(text[pos:cur_start])
    out.append(PLACEHOLDER)
    out.append(text[cur_end:])
    return "".join(out), counts


# A JSON string literal: CodeKB puts source code inside these (json.dumps), where quotes
# become \" and line breaks the two characters backslash-n, so rules that look at quotes or
# line starts never see the source as written.
# The body of a JSON string literal after its opening quote. Possessive, and the scan below
# resumes after a failed literal instead of at the next quote, so the whole pass is linear
# (a stray quote followed by many \" used to make it quadratic).
_JSON_STRING_BODY = re.compile(r'(?:[^"\\\n]++|\\.)*+')


def _redact_json_literals(text: str) -> tuple[str, Counter]:
    """Redact the decoded value of each escaped JSON string literal; re-encode if it changed."""
    counts: Counter = Counter()
    out: list[str] = []
    pos = 0
    i = text.find('"')
    while i != -1:
        body = _JSON_STRING_BODY.match(text, i + 1)
        end = body.end()
        if end >= len(text) or text[end] != '"':
            i = text.find('"', end)  # not closed on this line: resume after it, not at i + 1
            continue
        literal = text[i : end + 1]
        if "\\" in literal:
            replacement = _redact_literal(literal, counts)
            if replacement is not None:
                out.append(text[pos:i])
                out.append(replacement)
                pos = end + 1
        i = text.find('"', end + 1)
    out.append(text[pos:])
    return "".join(out), counts


def _redact_literal(literal: str, counts: Counter) -> str | None:
    try:
        value = json.loads(literal)
    except ValueError:
        return None
    new, c = redact_text(value)
    if not c:
        return None
    counts.update(c)
    # ASCII-only re-encoding: a lone surrogate escape stays an escape, never a raw surrogate.
    return json.dumps(new)


def _redact_string(text: str) -> tuple[str, Counter]:
    decoded_pass, literal_counts = _redact_json_literals(text)
    redacted, counts = _redact_raw(decoded_pass)
    return redacted, literal_counts + counts


def _redact_raw(text: str) -> tuple[str, Counter]:
    redacted, counts = redact_text(text)
    if not counts:
        return text, counts
    # CodeKB wraps source code in JSON inside the prompt. A replacement that cuts through an
    # escape sequence would leave invalid JSON; then redact the parsed values instead.
    stripped = text.lstrip()
    if stripped[:1] in "{[":
        try:
            parsed = json.loads(text)
        except ValueError:
            return redacted, counts
        try:
            json.loads(redacted)
            return redacted, counts
        except ValueError:
            new, counts = _redact_value(parsed)
            return json.dumps(new, ensure_ascii=False), counts
    return redacted, counts


def _redact_value(value) -> tuple[object, Counter]:
    counts: Counter = Counter()
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, list):
        out = []
        for v in value:
            nv, c = _redact_value(v)
            out.append(nv)
            counts += c
        return out, counts
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            nv, c = _redact_value(v)
            out[k] = nv
            counts += c
        return out, counts
    return value, counts


def _redact_content(content) -> tuple[object, Counter]:
    """A system prompt or message content: a string, or a list of content blocks."""
    if isinstance(content, str):
        return _redact_string(content)
    counts: Counter = Counter()
    if not isinstance(content, list):
        return content, counts
    for block in content:
        if not isinstance(block, dict):
            continue
        if isinstance(block.get("text"), str):
            block["text"], c = _redact_string(block["text"])
            counts += c
        if block.get("type") == "tool_result" and "content" in block:
            block["content"], c = _redact_content(block["content"])
            counts += c
    return content, counts


def redact_messages(body: dict) -> tuple[dict, Counter]:
    new = copy.deepcopy(body)
    counts: Counter = Counter()
    if "system" in new:
        new["system"], c = _redact_content(new["system"])
        counts += c
    for message in new.get("messages") or []:
        if isinstance(message, dict) and "content" in message:
            message["content"], c = _redact_content(message["content"])
            counts += c
    return new, counts
