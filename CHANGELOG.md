# Changelog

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
