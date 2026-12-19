# Security Policy

## Supported versions

Security fixes go into the latest release and the default branch.

| Version                  | Supported |
|--------------------------|-----------|
| 0.4.x (latest release)   | ✅         |
| default branch, latest   | ✅         |
| anything older           | ❌         |

## Reporting a vulnerability

Please report security issues **privately**. Do **not** open a public issue.

- Preferred: this repository's **Security** tab → **Report a vulnerability** (a private GitHub
  security advisory).
- We aim to acknowledge within a few days. Coordinated disclosure is appreciated, and we're happy
  to credit you unless you'd prefer otherwise.

## Security model: please read before reporting

The bridge lets an unmodified CodeKB run on your machine by standing in for the AWS services it
calls. It is built for one person on one machine. [docs/security.md](docs/security.md) has the
data flow and the safeguards; the points below are by design, not defects.

- **CodeKB has no login in this setup.** CodeKB's login supports only Amazon Cognito, so it is
  switched off, and anyone who can reach CodeKB's port can use it as any user. The compose file
  and the README publish every port on `127.0.0.1` only.
- **This machine is the trust boundary.** A program running as your user can read the bridge's
  secret file, `codekb.env` and the Claude API key file, and can then spend through the bridge.
  The signature check stops web pages and programs that do not have the secret, not ones that do.
- **Your code is sent to Anthropic.** Summarising is the point. The prompts CodeKB builds contain
  source code and file paths; Anthropic's terms for your account apply.
- **With the `batch` backend your code is stored at Anthropic until the batch is deleted.** The
  bridge deletes each batch after reading it by default; a batch it gave up on or lost to a
  restart stays up to 29 days. Batches are not covered by zero data retention.
- **With the `bedrock` backend your code is sent to Amazon Bedrock without redaction.** The bridge
  forwards your code as it is and relies on CodeKB's Bedrock guardrail, which the example
  `codekb.env` turns off. Even when it is on, the guardrail does not see code that chat and overviews read: see
  [docs/security.md](docs/security.md).
- **Redaction covers known formats only.** The bridge replaces the token formats listed in
  `bridge/redaction.py` and private key blocks before a prompt leaves the machine. A secret in a
  format it does not list, a password in a plain variable, or personal data is not caught.
- **Embedding text goes to the Ollama URLs you configure**, usually over plain HTTP (Ollama's
  default). The bridge does not require TLS.
- **The token limits cap spending; they do not prevent it.** Requests within the limits go
  through.
- **`/healthz` needs no signature.** It reports whether the database, the ledger and the embedding
  endpoints are reachable, and nothing else. Unknown paths also need none: they get a 501 that
  names the path. The signature and `Host` checks apply to the Bedrock, S3 Vectors and
  `/_bridge/stats` operations.
- **The `127.0.0.1` binding is on the host side.** Inside Docker the bridge listens on all
  interfaces of its container, so another container you attach to the compose network can reach
  it and the file store directly. It still needs the secret to spend.

### Upstream

Defects in CodeKB itself belong to [awslabs/codekb](https://github.com/awslabs/codekb); defects
in Ollama, SeaweedFS, pgvector or the Anthropic SDK belong to those projects. If the bridge's
*use* of one of them is what makes it exploitable, that is ours and we want to hear about it.

## What we DO treat as vulnerabilities

- **Spending without the secret**: any request that reaches Claude or Ollama without a valid
  SigV4 signature from the configured key pair, including a way around the signature, date or
  `Host` checks on the signed operations.
- **Getting past a limit**: a model outside `BRIDGE_MODEL_MAP`, `max_tokens` above the cap, or
  more tokens than the daily or total limit allows (for example a race in the reservation).
- **Key leakage**: the Claude API key, the AWS credential of the `bedrock` backend or the bridge
  secret appearing in logs, error messages,
  responses, `docker inspect` output or the repository.
- **Request content in logs**: prompt or response text written to the bridge's logs.
- **Redaction failures** for a format the bridge lists: a listed token format or a private key
  block that reaches Anthropic unredacted.
- **Unintended exposure**: the default compose file publishing a port beyond `127.0.0.1`, or the
  bridge accepting browser cross-origin requests.
- **Injection** into pgvector queries through bucket or index names, vector keys, metadata or
  filters.

Thanks for helping keep the bridge's users safe.
