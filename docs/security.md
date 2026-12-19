# Security

This page covers what the bridge protects, what each safeguard stops, the risks that remain,
and where your data goes. It describes this release as configured by
`compose.yaml` and the example env files.

## What is being protected

- **Your Claude API key, and the money behind it.** Anyone who can make the bridge call Claude
  spends your credit.
- **Your source code.** CodeKB sends code to the model for summarising.
- **The vectors and files CodeKB stores** (derived from your code).

## Data flow

```
your machine                                                   leaves the machine
───────────────────────────────────────────────────────────    ──────────────────────
CodeKB container
  ├─ model calls ────→ bridge ─ redact known secret formats ─→ Anthropic Claude API
  ├─ embeddings ─────→ bridge ──────────────────────────────→ Ollama (the URL you set:
  │                                                             this machine or your LAN)
  ├─ vectors ────────→ bridge ──→ pgvector container
  └─ files ──────────→ SeaweedFS container (not through the bridge)

CodeKB itself clones the Git URL you give it (from CODEKB_ALLOWED_GIT_HOSTS). If you saved a GitHub
token, CodeKB sends it to GitHub; it does not go through the bridge.

With compose.gitea.yaml:  CodeKB ─→ gitea-proxy (nginx) ─→ your Gitea (GITEA_URL)
```

- **With the `bedrock` backend** model calls go to Amazon Bedrock
  instead, re-signed with your AWS credentials and **not redacted**: your code leaves exactly as
  CodeKB sent it. Use CodeKB's Bedrock guardrail (`CODEKB_BEDROCK_GUARDRAIL_ENABLED=true` with
  its ID and version) for secret and personal-data filtering. The example `codekb.env` turns the
  guardrail off; with the `bedrock` backend and that setting there is **no filtering at all**.
  `bedrock.invoke.forward_no_guardrail` in `/_bridge/stats` counts requests sent without a
  guardrail.
- **The guardrail does not look at code that chat and overviews read.** They fetch source through
  tools, and Bedrock guardrails skip tool results. With CodeKB's own guardrail rules, made-up AWS keys,
  a GitHub token, an email address and a phone number were masked in the prompts of an analysis, but in a
  tool result the model received them as they were; only its answer was masked. So a secret in your code
  reaches the model once someone asks about that code.
- **With the `batch` backend** prompts are redacted the same way and sent as a Message Batch.
  Anthropic stores each batch's prompts and results until the batch is deleted, at most 29
  days. Chat and overviews are not batched. The bridge deletes each batch once it has read the results
  (`BRIDGE_BATCH_DELETE_AFTER_READ=true`, the default); with `false` they stay for 29 days. A
  batch the bridge gave up on, or lost to a restart, is not deleted: delete it in the Claude
  Console. **Batches are not covered by zero data retention**, even on an account that has it.
- **Sent to Anthropic:** the prompts CodeKB builds, which contain source code, file paths and
  CodeKB's own instructions, after redaction. Anthropic's data retention terms for your account
  apply.
  With chat and overviews that includes your questions, the conversation so far and the code the
  agent looks up. They are redacted in the same way; personal data you type is **not** filtered.
- **Sent to your Ollama endpoints:** the text to embed (summaries and search queries). If an
  endpoint is another machine, that text crosses your network unencrypted (plain HTTP).
- **Stays in Docker volumes on this machine:** vectors and their metadata (`pgvector_data`),
  CodeKB's files (`storage_data`), the usage ledger (`bridge_state`).
- **Not sent anywhere by the bridge:** request bodies are not logged. Logs hold the operation,
  status, duration, token counts and the access key ID.

## Safeguards and what each one stops

| Safeguard | Stops | Does not stop |
|---|---|---|
| Ports bound to `127.0.0.1` only (bridge 8787, storage 8333); pgvector publishes no port and sits on an internal network | Other machines on your network reaching the bridge, storage or database | Anything running on this machine |
| SigV4 signature check with a key pair shared only by the bridge and CodeKB | Web pages in your browser and local programs without the key from spending your Claude credit through the bridge (binding to localhost alone does not stop a browser) | A program that can read the secret file or `codekb.env` |
| On the bridge: `Host` header allowlist, no CORS headers, JSON-only `Content-Type` | DNS-rebinding and browser cross-origin tricks | Same as above |
| Request bodies over 32 MB refused before the signature check, which needs the whole body | A web page or program without the key filling the bridge's memory with one huge request | Many requests at once, each below the limit |
| Signature check on the storage (SeaweedFS), with the same key pair | Reading or writing CodeKB's files without the key. The storage answers CORS requests from any web page, which zip upload needs, so the signature is the only check | A page or program that has a signed URL, until the URL expires (1 hour for uploads) |
| Model allowlist (`BRIDGE_MODEL_MAP`) and `max_tokens` cap | Calls to models you did not choose; unbounded single requests | Many requests within the limits |
| Daily and total token limits, with reservation before sending | Runaway spending past the limits | Spending up to the limits |
| Secret redaction: 34 token patterns (28 copied or adapted from detect-secrets 1.5.0, 6 of the bridge's own) plus private key blocks | Common credentials in your code reaching the model | Secrets in formats it does not know; personal data |
| Claude API key read from a 0600 file mounted as a compose secret; `ANTHROPIC_API_KEY` refused | The key showing in `docker inspect`, process listings or the repository | Anyone with read access to the file |
| `bedrock` backend: AWS credential read from a 0600 file; `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` and `AWS_BEARER_TOKEN_BEDROCK` refused; https only (plain http only to 127.0.0.1, localhost or ::1); no redirects, no proxy settings from the environment | The credential showing in `docker inspect`, travelling in clear text, or following a redirect to another host | Anyone with read access to the file; what the credential is allowed to do in AWS |
| Saved GitHub tokens are sealed by CodeKB (AES-256-GCM) with data keys wrapped by `bridge_kms_key`, a 0600 file outside the storage (`compose.kms.yaml` only) | Reading a token from a copy of the storage volume or a backup | A program that can read your home directory: it gets the key and the sealed token. This is not AWS KMS: no key rotation, no audit log, no hardware protection |
| Gitea proxy (`compose.gitea.yaml` only): a list of allowed requests (two API reads, `git fetch`), no host port, its own key in a 0600 file; https to your Gitea is verified; the logs hold no token | CodeKB, or something that takes it over, using the proxy to push or to reach the rest of Gitea's API | A token used against your Gitea directly, without the proxy. What a token may do is decided in Gitea |

## Risks that remain

- **CodeKB has no login here.** Its login supports only Amazon Cognito, so it is turned off:
  anyone who can reach CodeKB's port can use it as any user. Publish CodeKB's port on
  `127.0.0.1` only, on a machine only you use. With a saved GitHub token they can also analyse and read
  every private repository the token reaches, so give the token as few repositories as possible.
- **A Gitea token with `read:repository` reads everything its account can see.** Use an account of its own
  that sees only the repositories you want to analyse.
- **Between CodeKB and the Gitea proxy, the token check is plain HTTP** inside the compose network; Git itself
  uses https. With an `http://` `GITEA_URL` on another machine, the token crosses your network unencrypted.
- **`CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES=true` applies to every allowed Git host**, not only to Gitea:
  CodeKB no longer refuses one of them when its name points into your network.
- **Redaction knows only the formats it was given.** A custom token format, a password in a
  plain variable, or a secret split across lines may reach the model.
- **Personal data is not filtered.** CodeKB's Bedrock Guardrails filtering does not exist outside
  AWS, and the bridge does not replace it. Do not analyse repositories that contain personal data.
- **The limits are the only spending brake.** On a personal Anthropic Console account all API
  keys share one credit balance and Console spending caps cannot be set per key, so the
  bridge's limits are the only cap on what CodeKB can spend. A dedicated key still helps: its
  usage is separate and it can be revoked alone.
- **Embedding traffic to another machine is plain HTTP.**
- **Batch prompts and results are stored at Anthropic** until deleted (at most 29 days), and
  batches are not covered by zero data retention.
- **AWS permissions for the `bedrock` backend are yours to limit.** Give the credential only
  `bedrock:InvokeModel` (and `bedrock:InvokeModelWithResponseStream` for chat and overviews), on the inference profiles in `BRIDGE_MODEL_MAP` and the foundation
  models behind them (a cross-region profile needs both, in every region it routes to). This
  advice was tested against real AWS with one model, for analysis, chat and overviews. A guardrail also needs
  `bedrock:ApplyGuardrail` on it.
- **Secret files and container users.** Compose file secrets keep the host file's owner and
  mode (0600, owned by you), which other users inside the containers cannot read on Linux.
  - The bridge starts as root only to copy them into a tmpfs (`/run/bridge-secrets`, files 0400
    owned by the bridge user), then drops to uid 10001 for good (`setpriv`). It runs with
    `cap_drop: ALL` plus the five capabilities the copy and the drop need, and
    `no-new-privileges`; after the drop it holds none (the bounding set keeps those five, which
    `no-new-privileges` stops an unprivileged process from regaining).
  - The storage copies its credentials file the same way before its own entrypoint drops to the
    `seaweed` user. pgvector reads its password file as root before dropping, so it needs no copy.
  - The copies live in memory only and disappear with the container. `docker compose exec` now
    runs as root by default, without the right to write the bridge user's files; use
    `docker compose exec -u bridge bridge ...` (see [operations](operations.md)).
  - Rootless Docker, user-namespace remapping and SELinux hosts are not tested.

## Reporting a problem

Report security issues privately, as described in [SECURITY.md](../SECURITY.md).
