# Changelog

## 0.4.4 (2026-12-20)

- New: `BRIDGE_BEDROCK_CONVERSE_CACHE=on` adds prompt caching to chat and overviews with the `bedrock` backend.
  CodeKB sets none there, so every step paid for the whole conversation again. Off by default.
- Fixed: after a clone under a strict umask (077) the bridge did not start (`PermissionError`), and neither did
  a CodeKB image built by `scripts/fetch_codekb.sh`.
- Documented: Bedrock guardrails do not check tool results, so code that chat and overviews read reaches the model
  unmasked. `docs/security.md` has the details.
- **Upgrading:** run `docker compose up -d --build bridge` with the compose files you use. No setting has to change.

## 0.4.3 (2026-12-20)

- New: `BRIDGE_BEDROCK_REQUESTS_PER_MINUTE` spaces out requests to Amazon Bedrock, for accounts with a low
  quota. Without it CodeKB runs into 429 answers there and the analysis ends as `FAILED`. Off by default.
- The `bedrock` backend has now been run against real AWS, including a full analysis. The documentation said
  it was not; `docs/testing.md` lists what was run and what was not (guardrails, for one).
- **Upgrading:** run `docker compose up -d --build bridge` with the compose files you use. No setting has to change.

## 0.4.2 (2026-12-19)

- Security: AWS secret access keys are now redacted where configuration files hold them: `.env`,
  `~/.aws/credentials`, YAML, Dockerfiles, the AWS CLI's JSON output, and Kubernetes or ECS name/value
  pairs. Before, only a key in quotes on the same line as a name containing `aws` was, so the others were
  sent to the Claude API. If you analysed code that contains such a key, replace the key.
- Security: Stripe live keys are redacted to their end. Before, everything after the first 24 characters
  following `sk_live_` or `rk_live_` was sent.
- Security: a request body over 32 MB is refused with a 413 before it is read. The signature check needs the
  whole body, so anything that could reach the port could fill the memory. New counter `body_too_large`.
- Fixed: for analysis calls, an error the Claude API reports inside the stream is passed on as what it is
  (a rate limit as 429, an invalid request as 400) instead of always as 503. The token reservation is
  released for a refusal, unless the answer had already begun.
- The README is down to what the bridge is and how to start it. Adding private code moved to
  `docs/sources.md`, testing to `docs/testing.md`, and choosing the model to `docs/configuration.md`.
- **Upgrading:** run `docker compose up -d --build bridge` with the compose files you use. No setting changes.

## 0.4.1 (2026-12-19)

- Fixed: `compat/codekb.json` gave the ID of an x86_64 CodeKB image as the arm64 one. It now has both
  (`local_image_id_amd64`, `local_image_id_arm64`). Nothing reads these fields; they are a record.
- **Upgrading:** nothing is required. On a Mac with Apple silicon, a CodeKB image built before 0.3.0 is an
  x86_64 one and runs emulated. `docker image inspect codekb:v1.2.1 --format '{{.Architecture}}'` says
  `amd64` then. To replace it, run `scripts/fetch_codekb.sh` and recreate the CodeKB container; its data is
  in the storage and stays.

## 0.4.0 (2026-12-19)

- Agent chat and overviews work: the bridge serves Bedrock's `Converse` and `ConverseStream`.
  Requests are translated to the Claude Messages API with the same redaction and token limits,
  and forwarded unchanged with the `bedrock` backend (not tested against real AWS). With the
  `batch` backend they use the Claude API directly, at full price.
- New settings `BRIDGE_CONVERSE_CONCURRENCY` (4) and `BRIDGE_CONVERSE_CACHE` (`on`), and
  `bedrock.converse.*` counters in `/_bridge/stats`.
- `examples/codekb.env.example` switches both features on.
- Zip upload on CodeKB's web page works. The storage has a second name, `storage.localhost`, that the
  browser can reach, and `examples/codekb.env.example` sets `CODEKB_SECURITY_CSP` to allow it.
  `scripts/preflight.sh` says whether it is on.
- Private GitHub repositories by URL: `compose.kms.yaml` lets the bridge stand in for AWS KMS, which
  CodeKB uses to encrypt saved Git tokens. Off by default. New settings `BRIDGE_KMS_KEY_FILE` and
  `BRIDGE_KMS_KEY_ARN`, counters `kms.*`, a preflight check, and the library `cryptography`.
- Repositories on your own Gitea by URL: `compose.gitea.yaml` adds an nginx that takes the place of GitHub,
  GitLab or Bitbucket for CodeKB, read only. Off by default. New settings `GITEA_URL` and `GITEA_CA_FILE`, a
  preflight check, and a certificate that `scripts/init_storage.sh` creates (for everybody; without
  `compose.gitea.yaml` nothing uses it).
- The example files use Claude Sonnet 5.5, named the same on both sides. Before, CodeKB was told
  Opus 4.6 while Haiku 5.5 answered, so CodeKB recorded the wrong model. The bridge now logs a
  warning at startup when `BRIDGE_MODEL_MAP` does that. README: "Choosing the model".
- `scripts/preflight.sh` also checks models set for one feature (`CODEKB_CHAT_MODEL_ID` and the like).
- New `scripts/backup.sh` and `scripts/restore.sh` for all three volumes. The old instructions left
  out `storage_data`, so spaces, overviews and hyperspaces could not be restored.
- Fixed: an analysis answer cut off by the Claude API was returned as complete; it is now an error,
  which CodeKB can retry.
- Fixed: request fields named like Python SDK arguments (`extra_body`, `timeout`) acted as such,
  so a client could get past `BRIDGE_MAX_TOKENS_CAP`. They are sent as ordinary fields.
- Stopping the bridge cuts running requests after 3 seconds and settles chat answers in the
  ledger. Before, Docker killed it after 10 seconds.
- **Upgrading:**
  - A `codekb.env` of your own keeps chat and overviews off until you copy those two lines.
  - For zip upload on the web page, copy the `AWS_ENDPOINT_URL_S3` and
    `CODEKB_SECURITY_CSP` lines. Your old `AWS_ENDPOINT_URL_S3` keeps working for everything else.
  - For private GitHub repositories, follow README, "Private GitHub repositories": a new key file,
    `COMPOSE_FILE` in `.env`, and two lines in your `codekb.env`.
  - For your own Gitea, follow README, "Repositories on your own Gitea": run `scripts/init_storage.sh`
    before you add `compose.gitea.yaml` to `COMPOSE_FILE`.
  - Your own files keep their model; a `BRIDGE_MODEL_MAP` copied from the old example now logs the
    warning at every start. `scripts/analyze_zip.sh` and `scripts/e2e.sh` take the model
    from `examples/codekb.env.example`, so add
    `"us.anthropic.claude-sonnet-5-5":"claude-sonnet-5-5"` to `BRIDGE_MODEL_MAP` before using them.
    Sonnet 5.5 costs 20 times as much per token as Haiku 5.5 (4 times for prompts over 100,000
    tokens): check your limits first.

## 0.3.0 (2026-12-19)

- Linux hosts (x86_64 and arm64):
  - The bridge starts as root, copies the compose secrets into a tmpfs readable by its own user,
    then drops to uid 10001 with no capabilities; the storage does the same for its
    credentials file. Secret files on the host stay 0600.
  - Containers reach each other by service name on the compose network. CodeKB is an optional
    compose service (`--profile codekb`), and an Ollama container is optional
    (`--profile ollama`). `examples/compose.with-codekb.yaml` is removed.
  - `scripts/fetch_codekb.sh` builds CodeKB for the host's CPU (`CODEKB_PLATFORM` overrides) and
    uses `sha256sum` where `shasum` is missing. `compat/codekb.json`: `local_image_id` is now
    `local_image_id_arm64` (image IDs differ by architecture).
  - `scripts/preflight.sh`, `analyze_zip.sh` and `e2e.sh` start CodeKB on the compose network
    (found by its compose labels; `BRIDGE_NETWORK` overrides). `e2e.sh` no longer uses BSD-only
    `sed -i ''`.
  - GitHub Actions: tests and ruff, plus `scripts/ci_stack_check.sh` on `ubuntu-24.04` and
    `ubuntu-24.04-arm`.
- **Upgrading:**
  - Run `docker compose up -d --build`; the bridge service now sets `pull_policy: build`, so a
    plain `up -d` rebuilds it too. Requires Compose v2.24 or later.
  - Add `bridge:8787` to `BRIDGE_ALLOWED_HOSTS` in `.env.bridge`, then `docker compose up -d`.
    `scripts/analyze_zip.sh` and `scripts/e2e.sh` now generate CodeKB's env from
    `examples/codekb.env.example`, which uses the service names; without it they stop before
    CodeKB starts and say so. A `codekb.env` of your own using `host.docker.internal` keeps
    working on Docker Desktop.
  - `docker compose exec bridge` now runs as root without write access to the ledger; the
    commands in `docs/operations.md` now use `-u bridge`.

## 0.2.0 (2026-12-18)

- `batch` model backend: collects the Claude requests that arrive together into one Message
  Batch (half price), with the same redaction and limits. Identical requests share one request
  and one reservation; each reservation is settled when its result arrives, whether or not
  CodeKB is still waiting. `/_bridge/stats` adds `batch_inflight` and `usage.reserved`.
  Tested end to end once against the Batches API with CodeKB v1.2.1 (markupsafe, five batches,
  about two minutes each).
- `scripts/e2e.sh`: `E2E_CODEKB_SET` replaces CodeKB settings for a run.

## 0.1.0 (2026-12-18)

First working version, tested against CodeKB v1.2.1 on macOS with Docker Desktop.

- bedrock-runtime `InvokeModel`: Claude through the Claude API (always streamed), embeddings
  through Ollama with an optional fallback endpoint.
- The seven S3 Vectors operations CodeKB uses, on a bundled pgvector (exact search).
- Bundled SeaweedFS for CodeKB's files, with working `IfMatch` conditional writes.
- AWS SigV4 verification, `Host` allowlist, model allowlist, `max_tokens` cap.
- Daily and total token limits with a reservation before each request, kept in a SQLite ledger.
- Secret redaction before prompts leave the machine (33 token patterns plus private key blocks).
- `scripts/preflight.sh`: checks CodeKB's endpoints and model ID before a space is created, without Claude calls.
- End-to-end script with three negative controls (`scripts/e2e.sh`).
- `scripts/analyze_zip.sh`: analyse a zip (private code) through CodeKB's upload API.
- `bedrock` model backend: forwards CodeKB's `InvokeModel` to Amazon Bedrock unchanged,
  re-signed with your AWS credentials (IAM key pair or Bedrock API key), with the same limits.
  `compose.bedrock.yaml` override. **Not tested against real AWS.**
