# Changelog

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
