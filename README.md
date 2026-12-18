# codekb-local-bridge

Run [awslabs/codekb](https://github.com/awslabs/codekb) unmodified without an AWS account.
The bridge answers the AWS calls CodeKB makes and routes them to services you run or choose:
Claude through the Claude API, embeddings through Ollama, vectors in a local pgvector, files in
a local S3-compatible store. CodeKB is configured only through environment variables; no CodeKB
code is changed.

Not affiliated with or endorsed by Amazon Web Services or Anthropic.

```
CodeKB container (unmodified)
  ├─ AWS_ENDPOINT_URL_BEDROCK_RUNTIME → bridge → Claude API (model calls)
  │                                            → Ollama, primary then fallback (embeddings)
  ├─ AWS_ENDPOINT_URL_S3VECTORS ──────→ bridge → pgvector (container)
  └─ AWS_ENDPOINT_URL_S3 ─────────────→ SeaweedFS (container, not through the bridge)
```

## What works in this release

Against CodeKB **v1.2.1**:

- Creating a space from a **public Git URL**, analysis and summarisation, until the space is Ready.
- Creating a space from a **zip** with `scripts/analyze_zip.sh`, which calls CodeKB's upload API
  directly. Use this for private code: no Git URL or Git credentials are involved.
- Search over the analysed space.

What does **not** work:

- Agent chat and overviews (they use `Converse`, not served; switched off in `codekb.env`).
- Uploading a zip from CodeKB's web page: the browser uploads straight to the presigned URL, and
  CodeKB's Content-Security-Policy only allows the bucket's `amazonaws.com` origin
  (`api/app.py`). Private repositories by Git URL do not work either. Use
  `scripts/analyze_zip.sh` for both.
- CodeKB user login (it supports only Amazon Cognito; it is switched off, see [Security](#security)).

Model backends:

| Backend | Where Claude requests go | Status |
|---|---|---|
| `anthropic` (default) | The Claude API, after secret redaction | Tested end to end with CodeKB v1.2.1 |
| `bedrock` | Amazon Bedrock, re-signed with your AWS credentials, body unchanged | **Not tested against real AWS.** Tested only against a local fake Bedrock, with signatures compared to the boto3 client's. See [Bedrock backend](docs/configuration.md#bedrock-backend) |
| `batch` | Claude Message Batches (half price), after secret redaction | Tested end to end with CodeKB v1.2.1 against the Batches API, once, on a small repository. See [Batch backend](docs/configuration.md#batch-backend) |

To use the `bedrock` backend, put the AWS credential in a 0600 file, set the region, access key
ID (for an IAM key pair) and a model map of Bedrock inference profile IDs in `.env.bridge`, and
start the stack with the override:

```sh
docker compose -f compose.yaml -f compose.bedrock.yaml up -d
```

The `batch` backend is slow. CodeKB summarises one call-graph depth at a time and waits for the
whole depth before starting the next, so each depth waits for one batch: an analysis can take
tens of minutes to hours, and a batch can take up to 24 hours. It needs three changes in
`codekb.env`; see [Batch backend](docs/configuration.md#batch-backend).

## Requirements

- Docker with Compose v2.24 or later (`docker compose version`), either:
  - macOS with Docker Desktop (Apple silicon), where full analyses were run by hand; or
  - Linux, x86_64 or arm64, Docker Engine. CI brings the whole stack up on both
    (`ubuntu-24.04` and `ubuntu-24.04-arm`) as an ordinary user with 0600 secret files, and runs
    `scripts/preflight.sh`; no analysis is run there. Rootless Docker, user-namespace remapping
    and SELinux hosts are not tested.
- [Ollama](https://ollama.com) with `bge-m3`: on the host (`ollama pull bge-m3`; on a Mac it uses
  the GPU), or the bundled container (`--profile ollama`, see
  [Embeddings](docs/configuration.md#embeddings-ollama)). On Linux a host Ollama listening on
  127.0.0.1 is not reachable from containers; use the container or see that section.
- A Claude API key in a file. Put it at `~/.config/codekb-bridge/anthropic_api_key` (mode 0600),
  or point `BRIDGE_ANTHROPIC_KEY_PATH` in `.env` at your file. Do not export
  `ANTHROPIC_API_KEY`: the bridge refuses to start if it is set.

## Quick start

```sh
cp examples/bridge.env.example .env.bridge        # adjust the model map and limits
bash scripts/init_storage.sh                       # secrets in ~/.config/codekb-bridge, storage bucket
docker compose up -d --build                       # bridge, pgvector, SeaweedFS
curl -s 127.0.0.1:8787/healthz                     # 200 when database, ledger and Ollama are reachable

scripts/fetch_codekb.sh                            # clone and build CodeKB v1.2.1 as codekb:v1.2.1
cp examples/codekb.env.example codekb.env
# set AWS_SECRET_ACCESS_KEY in codekb.env to the contents of
# ~/.config/codekb-bridge/bridge_secret_access_key

scripts/preflight.sh codekb.env                    # run before creating a space
docker compose --profile codekb up -d              # CodeKB on the same network, 127.0.0.1:8000
```

CodeKB reaches the bridge and the storage by service name (`http://bridge:8787`,
`http://storage:8333`). Upgrading from 0.2.0: run `docker compose up -d --build` (the bridge image
must match `compose.yaml`) and add `bridge:8787` to `BRIDGE_ALLOWED_HOSTS` in `.env.bridge`
(`scripts/analyze_zip.sh` uses the service names and stops with a message without it). An
existing `codekb.env` using `host.docker.internal` keeps working on Docker Desktop. See the
[CHANGELOG](CHANGELOG.md).

Open http://127.0.0.1:8000 and create a space from a public Git URL on a host listed in
`CODEKB_ALLOWED_GIT_HOSTS`.

**Run `scripts/preflight.sh` before creating a space.** It runs inside the CodeKB image with the
same env file and checks, without any Claude call: that embeddings come back through the bridge,
that `CODEKB_BEDROCK_MODEL_ID` is in `BRIDGE_MODEL_MAP`, that the vector index exists with the
embeddings' dimension, and that the file store accepts a write and refuses a wrong `IfMatch`
with 412. It does not check that your Claude API key is valid or has credit. CodeKB writes vectors only after it has summarised
every component, so a broken vector endpoint otherwise shows up after the model tokens are spent.

### Analysing private code from a zip

```sh
git -C /path/to/project archive --format=zip -o /tmp/project.zip HEAD -- . ':(exclude)docs'
CODEKB_SUMMARIZATION_CONCURRENCY=8 scripts/analyze_zip.sh /tmp/project.zip my-project
```

The script starts the stack, runs preflight, starts CodeKB as the container `codekb-bridge` on
127.0.0.1:8000, then `scripts/zip_upload.py` asks CodeKB for an upload URL, uploads the zip to
the bundled file store and starts the analysis. It refuses to run while a `codekb-bridge`
container exists, since that container may still be analysing; remove it with
`docker rm -f codekb-bridge`. It also refuses while anything else listens on 127.0.0.1:8000, such as a CodeKB
container started by hand as above. With `--no-start` it stops after the upload and prints the
`zip_upload.py start` command that starts the analysis later. A failed upload leaves an empty
space in `PENDING_UPLOAD`; the error names it. The generated CodeKB env file (mode 0600) and the
run log go under `~/.local/state/codekb-local-bridge/runs/`.

Calls above `BRIDGE_MAX_CONCURRENCY` wait in the bridge rather than fail, so set
`CODEKB_SUMMARIZATION_CONCURRENCY` no higher, or queued calls can run into CodeKB's read
timeout. Each call in flight holds a reservation of its input size plus CodeKB's `max_tokens`
(128,000) until it settles, so `BRIDGE_DAILY_TOKEN_LIMIT` must cover what was already used that
day, plus the analysis, plus about 130,000 per concurrent call. Check it before a large run.

CodeKB v1.2.1 skips files in languages it does not support, without an error, among them Swift,
Vue, SQL, Groovy and shell (the full list is `analysis.unsupported_languages` in CodeKB's
`backend/src/core/default.yaml`). The space's statistics list them under `skipped_files`.

CodeKB addresses S3 buckets in the host name (`codekb-files.storage`). The storage service has
that name as a network alias; if you change `CODEKB_S3_BUCKET`, rename the alias in
`compose.yaml`. The scripts also pass `--add-host codekb-files.host.docker.internal:host-gateway`,
so an env file using `host.docker.internal` works on Docker Desktop.

## Configuration

All settings, defaults and the reason for each CodeKB setting: [docs/configuration.md](docs/configuration.md).
The ones you are most likely to change, in `.env.bridge`:

| Variable | Default | |
|---|---|---|
| `BRIDGE_MODEL_MAP` | none | CodeKB model ID → Claude model |
| `BRIDGE_DAILY_TOKEN_LIMIT` | `2000000` | Tokens per UTC day |
| `BRIDGE_TOTAL_TOKEN_LIMIT` | `0` (none) | Tokens over the ledger's lifetime |
| `BRIDGE_MAX_CONCURRENCY` | `8` | Model requests in flight |
| `BRIDGE_EMBED_PRIMARY_URL` / `BRIDGE_EMBED_FALLBACK_URL` | none | Ollama endpoints |

After editing `.env.bridge`, run `docker compose up -d bridge` (a restart does not re-read it).

**How tokens are counted.** Before each model request the bridge reserves an estimate (request
bytes ÷ 3 + `max_tokens`, about 130k with CodeKB's defaults) and refuses the request with
`ThrottlingException` if that would pass a limit. On success the reservation becomes the
usage the API reports. It is released when the request was refused unprocessed (invalid, bad key,
the API's 429), and kept at the estimate when the outcome is unknown (timeout, API 5xx). The
ledger counts tokens, not money. Details: [Spending limits](docs/configuration.md#spending-limits).

## Lifecycle and data

- The stack **runs only while started**. Nothing starts automatically (`restart: "no"`), so start
  it to analyse or search and stop it afterwards.
- The **only running cost is model API tokens**. An idle stack makes no Claude calls. The
  bridge's health check (every 30 s while running) does one small embedding on each Ollama
  endpoint.
- Data lives in **three Docker volumes** inside Docker Desktop's disk on this machine: vectors
  (`pgvector_data`), CodeKB's files (`storage_data`) and the usage ledger (`bridge_state`).
- **`docker compose down -v`**, removing a volume, or resetting or uninstalling Docker Desktop
  **deletes that data**. `docker compose down` and `stop` keep it.
- **There is no backup.** Vectors can be rebuilt by re-analysing, which pays the model again.
  If the ledger is lost, the limits start from 0. Manual backup commands:
  [docs/operations.md](docs/operations.md).

Emergency stop: `docker compose stop bridge`.

## Security

What is protected, what each safeguard stops, what remains, and where your code goes:
[docs/security.md](docs/security.md). In short:

- Source code goes to the Claude API after redaction of known secret formats (33 token patterns plus private key blocks). **Personal data
  is not filtered.** With the `batch` backend Anthropic also stores each batch's prompts and
  results until the batch is deleted (the bridge deletes it after reading by default; at most
  29 days); batches are not covered by zero data retention. With the `bedrock` backend it goes to Amazon Bedrock **unchanged**: the
  bridge does not redact; turn on CodeKB's Bedrock guardrail instead.
- CodeKB runs **without login**: publish its port on 127.0.0.1, on a machine only you use.
- The bridge and storage listen on 127.0.0.1 only, and the bridge verifies AWS SigV4
  signatures, so other local programs and web pages cannot spend your credit through it
  without the shared key.
- On a personal Anthropic account all API keys share one balance, so the bridge's limits are
  the only cap on what CodeKB can spend.

## Testing

Automated, run in CI on every pull request (fake model and embedding backends, a real pgvector):

- unit tests, and contract tests that drive the bridge with real boto3 clients.

Run by hand, not in CI:

- `scripts/run_codekb_contract.sh`: CodeKB v1.2.1's own vector client and summariser against the
  bridge, with fake backends (no tokens).
- `scripts/e2e.sh`: a full CodeKB v1.2.1 analysis of `pallets/markupsafe` at 3.0.2 through the
  bridge, plus three negative controls that each remove one endpoint override and must fail.
  Last run on 2026-12-18 on macOS 27.2.1 with Docker Desktop 4.83.0, model `claude-haiku-5-5`, Ollama
  `bge-m3`; it used about 105k tokens for the analysis.
- `scripts/preflight.sh`: its bridge-side checks run in CI against a bridge with fake backends;
  the full script was run by hand against the running stack with a correct env file and four
  broken ones (missing vector endpoint, wrong vector bucket, wrong secret, missing `--add-host`).
- `scripts/analyze_zip.sh` was run on 2026-12-18 on a private TypeScript/Vue app (a 3.9 MB zip,
  536 files): Ready after about 4 minutes with concurrency 8, 120 files analysed (85 Vue and
  Swift files skipped by CodeKB), about 754k tokens with `claude-haiku-5-5`.
- The embedding fallback was checked against two real Ollama hosts: switchover after the primary
  timeout, cosine 0.999998 between the two hosts' vectors, and the bridge container refusing to
  start when the fallback reports a different model build. Not inside a full analysis.

- Linux: the stack check (`scripts/ci_stack_check.sh`: stack up, healthz, preflight, the
  bridge running as uid 10001 with no capabilities, the storage refusing a wrong key) ran on
  2026-12-18 in a local Linux arm64 Docker (docker-in-docker) as uid 1001, and runs in CI on
  x86_64 and arm64. No analysis has been run on Linux.

Not tested: a full analysis on Linux, Windows hosts, repositories much larger than the two above, Claude models
other than `claude-haiku-5-5` in a full analysis, how CodeKB reacts when the bridge refuses a request at a
spending limit mid-analysis, and restoring a backup.

## Compatibility

`compat/codekb.json` records the CodeKB tag and commit the bridge was tested against (v1.2.1),
the boto3/botocore versions inside the built image (1.43.113), and those pinned in the clone's
`uv.lock` (1.43.106), which the contract tests use. Other CodeKB versions are not tested; see
[Upgrading CodeKB](docs/operations.md#upgrading-codekb).

## License

Apache-2.0. See `LICENSE` and `NOTICE` (third-party attributions).
