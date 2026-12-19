# Configuration

There are three places to configure, all as environment variables:

1. **`.env.bridge`** (copy of `examples/bridge.env.example`): the bridge itself. Read at
   container creation, so after a change run `docker compose up -d bridge`. A plain
   `docker compose restart` does not re-read the file.
2. **`.env`** next to `compose.yaml` (optional): where compose finds secrets and which host ports
   it publishes.
3. **`codekb.env`** (copy of `examples/codekb.env.example`): the CodeKB container. Read when that
   container starts.

Secret values never go in any of these files. They live as files in `BRIDGE_SECRETS_DIR`
(created by `scripts/init_storage.sh`, mode 0600) and are mounted with compose `secrets:`.

## Bridge settings (`.env.bridge`)

Required settings have no default; the bridge refuses to start without them.

| Variable | What it does | Default | Example |
|---|---|---|---|
| `BRIDGE_ACCESS_KEY_ID` | Access key ID CodeKB signs with. Must equal `AWS_ACCESS_KEY_ID` in `codekb.env`. Not secret on its own. | required | `CODEKBBRIDGELOCAL` |
| `BRIDGE_SECRET_ACCESS_KEY_FILE` | File holding the matching secret. Set by `compose.yaml` to the mounted secret. | required (set by compose) | `/run/bridge-secrets/bridge_secret_access_key` (the entrypoint's copy; see [security](security.md)) |
| `BRIDGE_ALLOWED_HOSTS` | Comma-separated `Host` header values the bridge answers. Anything else: 403. | required | `bridge:8787,host.docker.internal:8787,127.0.0.1:8787` |
| `BRIDGE_DATABASE_URL` | pgvector connection (password from `PGPASSFILE`). Set by `compose.yaml`. | required (set by compose) | `postgresql://bridge@pgvector:5432/bridge` |
| `BRIDGE_USAGE_DB` | SQLite usage ledger path. Set by `compose.yaml` to the `bridge_state` volume. | `/state/usage.sqlite3` | |
| `BRIDGE_VECTOR_BUCKET` | The one S3 Vectors bucket name served. Must equal `CODEKB_S3_VECTORS_BUCKET`. Other names: 404. | required | `codekb-vectors` |
| `BRIDGE_VECTOR_INDEX` | The one index name served. Must equal `CODEKB_S3_VECTORS_INDEX`. | required | `codekb-index` |
| `BRIDGE_EMBED_PRIMARY_URL` | Ollama endpoint for embeddings. | required | `http://host.docker.internal:11434` |
| `BRIDGE_EMBED_FALLBACK_URL` | Second Ollama endpoint, used when the primary is unavailable: connection error, timeout, any error status other than "input too long", or an unusable response. Must serve the same model build: checked at startup by dimension and `/api/tags` digest (if either endpoint hides its digest, only the dimension is checked and a warning is logged). | unset (no fallback) | `http://10.0.0.10:11434` |
| `BRIDGE_EMBED_PRIMARY_TIMEOUT` | Seconds to wait for the primary before trying the fallback. The fallback always gets 120 s. | `15` | |
| `BRIDGE_EMBED_MODEL` | Ollama model name. | `bge-m3` | |
| `BRIDGE_EMBED_DIMENSION` | Vector size. Must equal the model's output and CodeKB's index dimension (1024 in CodeKB v1.2.1). | `1024` | |
| `BRIDGE_EMBED_MODEL_IDS` | Bedrock model IDs that are treated as embedding requests. | `amazon.titan-embed-text-v2:0` | |
| `BRIDGE_LLM_BACKEND` | Model backend: `anthropic` (the Claude API), `batch` (Claude Message Batches, half price, slow; see [Batch backend](#batch-backend)) or `bedrock` (forwards to Amazon Bedrock; see [Bedrock backend](#bedrock-backend)). | `anthropic` | |
| `BRIDGE_ANTHROPIC_KEY_FILE` | File holding the Claude API key. Required with the `anthropic` and `batch` backends. Set by `compose.yaml` to the mounted secret. | required for `anthropic` and `batch` (set by compose) | `/run/bridge-secrets/anthropic_api_key` |
| `ANTHROPIC_API_KEY` | **Must not be set.** The bridge refuses to start if it is, so the key never shows in `docker inspect` or process listings. | | |
| `BRIDGE_MODEL_MAP` | JSON object: the model ID CodeKB sends (Bedrock's name) → the Claude API's name of the same model. Every model ID CodeKB sends must be listed; others get 400. Naming two different models works, but CodeKB then shows and records the wrong one; the bridge logs a warning at startup, unless one side is an ARN that does not contain the model's name. | required | `{"us.anthropic.claude-sonnet-5-5":"claude-sonnet-5-5"}` |
| `BRIDGE_STRIP_FIELDS` | Comma-separated request fields removed before forwarding. Empty for CodeKB v1.2.1 (every field it sends is accepted by the Claude API). | empty | |
| `BRIDGE_MAX_TOKENS_CAP` | Highest `max_tokens` accepted per request (400 above it). CodeKB v1.2.1 sends 128000. | `128000` | |
| `BRIDGE_DAILY_TOKEN_LIMIT` | Tokens per UTC day. See [Spending limits](#spending-limits). | `2000000` | |
| `BRIDGE_TOTAL_TOKEN_LIMIT` | Tokens over the ledger's lifetime. `0` = no total limit. | `0` | `10000000` |
| `BRIDGE_MAX_CONCURRENCY` | Model requests in flight at once. Requests beyond it wait. | `8` | `2` |
| `BRIDGE_CONVERSE_CONCURRENCY` | Chat and overview requests in flight at once. Separate from `BRIDGE_MAX_CONCURRENCY`, so a running analysis or batch cannot block chat. Requests beyond it wait. | `4` | `4` |
| `BRIDGE_CONVERSE_CACHE` | `on` or `off`. Adds Claude prompt caching to chat requests that use tools, which send the whole conversation again on every step. Not for the `bedrock` backend, which has `BRIDGE_BEDROCK_CONVERSE_CACHE`. Cached tokens cost less but count in full towards the token limits. | `on` | `off` |
| `BRIDGE_REDACTION` | Secret redaction before prompts leave the machine. `off` disables it. | `on` | |

## Choosing the model

The example files use **Claude Sonnet 5.5** for everything: analysis, chat and overviews. CodeKB's
web page shows the models in use but cannot change them; the model is set in two files, and both
must name the same one:

1. `codekb.env` chooses the model, by its Amazon Bedrock name:

   ```sh
   CODEKB_BEDROCK_MODEL_ID=us.anthropic.claude-sonnet-5-5
   ```

2. `.env.bridge` lists the models CodeKB may use, each with its Claude API name. A model that is
   not listed is refused with a 400, so a wrong setting cannot spend money on a model you did not
   allow:

   ```sh
   BRIDGE_MODEL_MAP={"us.anthropic.claude-sonnet-5-5":"claude-sonnet-5-5"}
   ```

To change the model, change both, then apply them, the bridge first:

```sh
docker compose up -d bridge
docker compose --profile codekb up -d codekb
```

| Model | In `codekb.env` | In `BRIDGE_MODEL_MAP` | Input / output, USD per million tokens |
|---|---|---|---|
| Claude Haiku 5.5 | `us.anthropic.claude-haiku-5-5` | `claude-haiku-5-5` | 0.10 / 0.50 (prompts over 100,000 tokens: 0.50 / 2.50) |
| **Claude Sonnet 5.5** (default) | `us.anthropic.claude-sonnet-5-5` | `claude-sonnet-5-5` | 2 / 10 |
| Claude Opus 5.5 | `us.anthropic.claude-opus-5-5` | `claude-opus-5-5` | 4 / 20 |

Claude API prices on 2026-12-19; see [current prices](https://claude.com/pricing). **The bridge's
limits count tokens, not money**, so set them again when you change the model. If every token were
output, the example's 2,000,000 tokens a day would cost 20 USD with Sonnet 5.5, 40 USD with
Opus 5.5 and at most 5 USD with Haiku 5.5. That is the ceiling; what you pay depends on the share
of output, which includes the model's thinking.

**Set a money limit at Anthropic as well.** Create a workspace for this bridge in the Claude
Console, set its monthly spend limit on the [Spend limits](https://platform.claude.com/spending/spend-limits)
page, and use an API key that belongs to that workspace. That limit is in USD and holds whatever
model you choose; the bridge's token limits are a second guard that stops a runaway day earlier.

Full analyses, chat and overviews have so far been run with Haiku 5.5 only (see
[Testing](testing.md)). With Sonnet 5.5 only CodeKB's start-up check (three
short calls) has been run, and with Opus 5.5 nothing yet, so start with a small repository.

To use another model for one feature, set any of these in `codekb.env` and add the model to the
map: `CODEKB_SUMMARIZATION_MODEL_ID` (analysis), `CODEKB_CHAT_MODEL_ID`,
`CODEKB_OVERVIEW_MODEL_ID`. For example, analysis with Haiku and the rest with Sonnet:

```sh
# codekb.env
CODEKB_BEDROCK_MODEL_ID=us.anthropic.claude-sonnet-5-5
CODEKB_SUMMARIZATION_MODEL_ID=us.anthropic.claude-haiku-5-5

# .env.bridge (one line)
BRIDGE_MODEL_MAP={"us.anthropic.claude-sonnet-5-5":"claude-sonnet-5-5","us.anthropic.claude-haiku-5-5":"claude-haiku-5-5"}
```

`scripts/analyze_zip.sh` starts CodeKB from `examples/codekb.env.example`, not from your
`codekb.env`. To analyse with another model, change that file or point `CODEKB_ENV_TEMPLATE` at a
copy of it.

Keep both sides of each map entry on the same model. The bridge would accept
`{"us.anthropic.claude-opus-4-6-v1":"claude-haiku-5-5"}`, but CodeKB would then show and record
Opus 4.6 while Haiku answers. The bridge logs a warning at startup when an entry does this, except
when one side is an ARN that does not contain the model's name.

With the `bedrock` backend the right-hand side is a Bedrock name too; see
[Bedrock backend](#bedrock-backend).

## Private GitHub repositories (emulated KMS)

`compose.kms.yaml` sets both. Without them the bridge refuses KMS requests and CodeKB cannot save
Git tokens.

| Variable | What it does | Default |
|---|---|---|
| `BRIDGE_KMS_KEY_FILE` | File holding the local master key: 64 hexadecimal digits. | unset |
| `BRIDGE_KMS_KEY_ARN` | The key ARN the bridge answers to. Must equal `CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN` in `codekb.env`. The account and name are made up. | unset |

To use another ARN, set `BRIDGE_KMS_KEY_ARN` in `.env` next to `compose.yaml`, not in `.env.bridge`,
where `compose.kms.yaml` overrides it. Tokens saved under the old ARN cannot be read afterwards; save
them again.

## Your own Gitea (`compose.gitea.yaml`)

Set these in `.env` next to `compose.yaml`. Steps: [Repositories on your own Gitea](sources.md#repositories-on-your-own-gitea).

| Variable | What it does | Default |
|---|---|---|
| `GITEA_URL` | Your Gitea as seen from a container: `http://` or `https://`, host and port, no path and no user name. With `https://` use the name on the certificate; an IP address is refused. Looked up once, when the proxy starts. | `http://host.docker.internal:3000` |
| `GITEA_CA_FILE` | PEM file with the authority that signed your Gitea's certificate, when it is not a public one. The certificate and its name are always checked. | none |

After a change run `docker compose up -d gitea-proxy`. If your Gitea gets another IP address, run
`docker compose restart gitea-proxy`.

## Bedrock backend

With `BRIDGE_LLM_BACKEND=bedrock` the bridge re-signs each Claude request with the credentials below
and forwards it to Amazon Bedrock unchanged. What was run against real AWS, and what was not:
[Testing](testing.md#bedrock-backend-on-real-aws).

To use it, put the AWS credential in a 0600 file, set the region, access key ID (for an IAM key
pair) and a model map of Bedrock inference profile IDs in `.env.bridge`, and start the stack with
the override:

```sh
docker compose -f compose.yaml -f compose.bedrock.yaml up -d
```

| Variable | What it does | Default | Example |
|---|---|---|---|
| `BRIDGE_BEDROCK_REGION` | AWS region the requests are signed for. | required | `us-west-2` |
| `BRIDGE_BEDROCK_ENDPOINT_URL` | Bedrock runtime endpoint. Set it for a VPC endpoint, or for the China, GovCloud or FIPS endpoints. Must be https, unless the host is `127.0.0.1`, `localhost` or `::1`. No credentials, query or fragment. | `https://bedrock-runtime.<region>.amazonaws.com` | |
| `BRIDGE_BEDROCK_ACCESS_KEY_ID` | IAM access key ID. Use with `BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE`. | either this pair or a bearer token | |
| `BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE` | File holding the IAM secret access key. | | `/run/bridge-secrets/bedrock_credential` |
| `BRIDGE_BEDROCK_SESSION_TOKEN_FILE` | File holding a session token, for temporary credentials. | unset | |
| `BRIDGE_BEDROCK_BEARER_TOKEN_FILE` | File holding an Amazon Bedrock API key, sent as `Authorization: Bearer`. Use instead of the IAM pair. | either this or the IAM pair | `/run/bridge-secrets/bedrock_credential` |
| `BRIDGE_BEDROCK_READ_TIMEOUT` | Seconds to wait for one Bedrock response. Keep it at or above `CODEKB_BEDROCK_READ_TIMEOUT`. | `1800` | |
| `BRIDGE_BEDROCK_REQUESTS_PER_MINUTE` | Spaces out Claude requests, analyses and chat together: `10` lets one through every 6 seconds and the others wait. `0` turns it off. See [Low request quotas](#low-request-quotas). | `0` | `9` |
| `BRIDGE_BEDROCK_CONVERSE_CACHE` | `on` or `off`. Adds prompt cache points to chat and overview requests, which send the whole conversation again on every step. CodeKB sets none itself, so without it every step is charged in full. Cached tokens cost less but count in full towards the token limits. Off by default because it changes the request. The model must support caching with tools, as Claude Sonnet 4.6 does. | `off` | `on` |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, `AWS_BEARER_TOKEN_BEDROCK` | **Must not be set** with the `bedrock` backend. The bridge refuses to start if any is set, so credentials never show in `docker inspect`. They are ignored with the `anthropic` backend. | | |

With this backend, the right-hand side of `BRIDGE_MODEL_MAP` is a Bedrock inference profile ID or
its ARN, for example `{"us.anthropic.claude-sonnet-5-5": "global.anthropic.claude-sonnet-5-5"}`.
In most regions a base model ID without a prefix returns 400.

What the bridge does with each Claude request on this backend:

- The same checks as the `anthropic` backend: signature, model allowlist, `max_tokens` cap,
  token limits. A request that repeats a JSON key is refused (400), so the `max_tokens` that was
  checked is the one Bedrock reads.
- The body is forwarded **byte for byte**, including `anthropic_version`; the only exception is
  `BRIDGE_BEDROCK_CONVERSE_CACHE=on`, which writes the JSON anew with the cache points added. `BRIDGE_REDACTION` and
  `BRIDGE_STRIP_FIELDS` do not apply; the bridge logs this once at startup.
- Copied request headers: `Content-Type`, `Accept` and the `X-Amzn-Bedrock-*` headers of
  `InvokeModel` (guardrail ID and version, trace, latency, service tier, request metadata).
  CodeKB's own signature headers are replaced by the bridge's.
- Bedrock's answer goes back to CodeKB with its status and body unchanged, including errors.
  Only `Content-Type`, `x-amzn-ErrorType` and the latency and service-tier headers are returned.
  When Bedrock sends an error without `x-amzn-ErrorType`, the bridge adds one
  (`InternalServerException` for 5xx, `ThrottlingException` for 429, `ValidationException` for
  other 4xx). Redirects are not followed (503). A request the bridge cannot forward, such as a
  header value that is not ASCII, gets 400 and is not sent. The bridge does not retry; CodeKB does.
- Token limits: a 2xx answer is settled with its `usage` (or Bedrock's token-count response
  headers, if present). Without either, the whole reservation is kept and
  `bedrock.invoke.forward_no_usage` counts it. Answers 400, 401, 403, 404, 413, 422 and 429, and
  connection failures before the request was sent, release the reservation; other errors,
  timeouts and callers that disconnect keep it.
- The bridge uses no proxy or CA settings from the environment (`HTTPS_PROXY` is ignored). To reach
  Bedrock through private networking, set `BRIDGE_BEDROCK_ENDPOINT_URL` to a VPC endpoint.

With compose, use the `compose.bedrock.yaml` override. It mounts one credential file instead of
the Claude API key:

| Variable (`.env` next to `compose.yaml`) | What it does | Default |
|---|---|---|
| `BRIDGE_BEDROCK_SECRET_PATH` | The credential file on the host, mode 0600: the IAM secret access key or a Bedrock API key. | `~/.config/codekb-bridge/bedrock_credential` |
| `BRIDGE_BEDROCK_CREDENTIAL` | Which setting the file is mounted as: `BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE` (IAM key pair; also set `BRIDGE_BEDROCK_ACCESS_KEY_ID` in `.env.bridge`) or `BRIDGE_BEDROCK_BEARER_TOKEN_FILE`. | `BRIDGE_BEDROCK_SECRET_ACCESS_KEY_FILE` |

A session token file (`BRIDGE_BEDROCK_SESSION_TOKEN_FILE`) is not wired in the override; add a
secret for it yourself if you use temporary credentials. The override uses Compose's `!reset` and
`!override` tags, which need Docker Compose 2.24.4 or later (tested with 5.3.1).
Switching between `compose.yaml` alone and the override changes the bridge's secret mounts: run
`up -d --force-recreate bridge`, since Compose does not recreate a container for a changed secret
source alone.

### Low request quotas

A new AWS account can have a very low quota of requests per minute: ours had 10 for Claude Sonnet 4.6,
where AWS's default is 10,000. Above it Bedrock answers 429. CodeKB gives up on a function after a few
tries, and a space with even one function missing ends as `FAILED` and cannot be refreshed. An analysis of
828 functions with `CODEKB_SUMMARIZATION_CONCURRENCY=2` got 61 such answers and missed 11 functions;
with the limit set to 9, the next run got none and described all 828.

Look up your quota under Service Quotas, Amazon Bedrock, "model inference requests per minute" for your
model, and set `BRIDGE_BEDROCK_REQUESTS_PER_MINUTE` a little below it. One limit covers all models, so use
the lowest quota among those in your model map. Other programs using the same account are not counted.
A waiting request keeps its concurrency slot but reserves no tokens; `bedrock.rate_waits` in the stats
counts the requests that had to wait. Service Quotas refuses a request for less than AWS's default, so
asking for a modest increase may need a support case.

Chat and analyses wait in the same line. During an analysis, one chat request can wait up to
(`BRIDGE_MAX_CONCURRENCY` + `BRIDGE_CONVERSE_CONCURRENCY`) × 60 / the limit, in seconds: 80 with the default
8 and 4 and a limit of 9. Lower `BRIDGE_MAX_CONCURRENCY` to shorten that. A chat request whose caller leaves while
waiting is dropped; an analysis request is still sent.

## Batch backend

With `BRIDGE_LLM_BACKEND=batch` the bridge collects the Claude requests that arrive together into
one [Message Batch](https://platform.claude.com/docs/en/build-with-claude/batch-processing),
waits for it to finish and answers each waiting request. Batch usage costs half the standard
price.

**It is slow.** CodeKB summarises one call-graph depth at a time and waits for the whole depth
before starting the next, so each depth waits for one batch: an analysis can take tens of minutes
to hours, and a batch can take up to 24 hours. Chat and overviews do not wait for a batch: they use
the Claude API directly, at full price.

| Variable | What it does | Default |
|---|---|---|
| `BRIDGE_BATCH_WINDOW_SECONDS` | Send the collected requests once no new request has arrived for this long. At least 1. | `5` |
| `BRIDGE_BATCH_MAX_WAIT_SECONDS` | Send them at the latest this long after the first one arrived. At least the window. | `60` |
| `BRIDGE_BATCH_POLL_SECONDS` | How often to check a sent batch. At least 5. | `30` |
| `BRIDGE_BATCH_MAX_REQUESTS` | Most requests in one batch (the API allows 100,000). | `10000` |
| `BRIDGE_BATCH_RESULT_TTL_SECONDS` | How long a successful answer is kept for a repeated identical request. `0` turns this off. | `120` |
| `BRIDGE_BATCH_DELETE_AFTER_READ` | Delete each batch from your Anthropic workspace once its results are read (`true` or `false`). | `true` |

**Change three CodeKB settings** in `codekb.env` (the bridge logs this reminder at start-up):

| CodeKB setting | Value | Why |
|---|---|---|
| `CODEKB_BEDROCK_READ_TIMEOUT` | `86400` | A batch can take up to 24 hours. With the default 1800, CodeKB gives up after 30 minutes and sends the request again. |
| `CODEKB_LLM_STARTUP_CHECK` | `false` | The start-up check waits 60 seconds for one answer, which a batch does not give. It would only log a warning, but its request still goes into a batch and is billed. |
| `CODEKB_SUMMARIZATION_CONCURRENCY` | at most `BRIDGE_MAX_CONCURRENCY` | See below. |

**Concurrency, batch size and reservations.** Each waiting request holds one of the
`BRIDGE_MAX_CONCURRENCY` slots until its answer arrives, so while every caller stays connected a
batch holds at most that many requests and the reservations held at once are at most
`BRIDGE_MAX_CONCURRENCY` × (request bytes ÷ 3 + `max_tokens`), roughly 130k each with CodeKB's
`max_tokens`. This is not a hard ceiling: a request whose caller disconnects gives its slot back
but keeps its reservation until its batch's result arrives, and new requests can then reserve
again. `usage.reserved` and `batch_inflight` in `/_bridge/stats` show what is held. CodeKB's
default summarization concurrency is 40; to put a whole depth in one batch, set both to 40 and
make `BRIDGE_DAILY_TOKEN_LIMIT` comfortably larger than 40 × 130k (5.2M). Each depth waits at
least `BRIDGE_BATCH_WINDOW_SECONDS` plus the batch's processing time.

**Identical requests.** A request whose model and body are identical to one already waiting
joins it: one request is sent, one reservation is held, and every caller gets the same answer.
This covers CodeKB sending a request again after its own timeout. For
`BRIDGE_BATCH_RESULT_TTL_SECONDS` after a success, an identical request is answered from that
result without sending or reserving anything (`batch.ttl_hit`). Failures are never reused: the
next identical request is sent again.

**What is billed.** Anthropic bills succeeded requests only; errored, cancelled and expired ones
are free. The ledger follows the same rule: succeeded requests settle to their reported usage,
the others release their reservation. If creating a batch fails with a timeout or a server
error, the bridge cannot tell whether the batch exists: it keeps the reservation and answers
with an error, and when CodeKB sends the request again it goes into a new batch. If the first
batch did exist, that request is billed twice (`batch.create_unknown` counts these).

Requests with `stream`, `speed` or `fallbacks` are refused with a 400, since the Batches API does
not accept them.

## Embeddings (Ollama)

The bridge needs an Ollama endpoint serving `bge-m3` at start-up (it checks the model and the
dimension and refuses to start otherwise). Two ways:

- **Ollama on the host** (the example default, `http://host.docker.internal:11434`). On a Mac
  this uses the GPU. Docker Desktop forwards `host.docker.internal` to the host. On Linux,
  `host.docker.internal:host-gateway` is the docker0 gateway (usually 172.17.0.1), and an Ollama
  listening on 127.0.0.1 is not reachable from there. Making it listen on that address
  (`OLLAMA_HOST=172.17.0.1:11434`) works, but every container, and anything else that can
  reach that address, can then use it; check your firewall before you do that.
- **The Ollama container** (`--profile ollama`): on the compose network, no published port, models
  in the `ollama_data` volume. Set `BRIDGE_EMBED_PRIMARY_URL=http://ollama:11434` and start it
  before the bridge, so the model is there when the bridge checks it:

  ```sh
  docker compose --profile ollama up -d ollama
  docker compose --profile ollama exec ollama ollama pull bge-m3
  docker compose up -d --build
  ```

  It runs on the CPU unless you give the container a GPU. The first embedding loads the model
  and can take longer than `BRIDGE_EMBED_PRIMARY_TIMEOUT` (15 s); raise it if start-up fails.

## How CodeKB reaches the stack

By default CodeKB runs on the compose network, as `docker compose --profile codekb up -d` or
through the scripts (`preflight.sh`, `analyze_zip.sh`, `e2e.sh`), which join that network. They
find it by its compose labels; set `BRIDGE_NETWORK` to use another. CodeKB then uses
`http://bridge:8787` and `http://storage.localhost:8333`, which works on Linux and macOS
(`http://storage:8333` works too, except for zip upload on the web page).

On Docker Desktop, a CodeKB container started by hand outside that network can still use
`http://host.docker.internal:8787` / `:8333`, with `host.docker.internal:8787` in
`BRIDGE_ALLOWED_HOSTS` and `--add-host <bucket>.host.docker.internal:host-gateway`. On Linux
this does not work, because the published ports are bound to 127.0.0.1.

### Zip upload on the web page

CodeKB's page does not send the zip through CodeKB: the browser uploads it to the storage, at the
address CodeKB uses itself. That needs two settings in `codekb.env`, both in the example file:

- `AWS_ENDPOINT_URL_S3=http://storage.localhost:8333`, a name that works in the containers (a network
  alias) and in the browser (names ending in `.localhost` mean this machine).
- `CODEKB_SECURITY_CSP`, CodeKB v1.2.1's own policy with
  `http://codekb-files.storage.localhost:8333` added to `connect-src`. CodeKB adds the bucket's
  `amazonaws.com` address to whatever is set here. The setting replaces CodeKB's policy, so
  compare it with `security.headers` in CodeKB's `backend/src/core/default.yaml` when you upgrade.

Open the page on the machine that runs the stack; from another machine `localhost` is the wrong one.
The port must be the same inside and outside the containers, so with another `STORAGE_PORT` the page
cannot upload; `scripts/analyze_zip.sh` still can.

## Compose settings (`.env` next to `compose.yaml`)

| Variable | What it does | Default |
|---|---|---|
| `BRIDGE_SECRETS_DIR` | Directory holding the generated secret files. | `~/.config/codekb-bridge` |
| `BRIDGE_ANTHROPIC_KEY_PATH` | The Claude API key file mounted into the bridge. | `~/.config/codekb-bridge/anthropic_api_key` |
| `BRIDGE_PORT` | Host port for the bridge, bound to 127.0.0.1 only. | `8787` |
| `STORAGE_PORT` | Host port for SeaweedFS's S3 API, bound to 127.0.0.1 only. With another port, a CodeKB using `host.docker.internal` needs it in `AWS_ENDPOINT_URL_S3`, and zip upload on the web page does not work. `scripts/analyze_zip.sh` finds the port itself. | `8333` |

## Spending limits

The bridge counts Claude tokens in a SQLite ledger (`bridge_state` volume).

- **Before each request** it reserves an estimate: request bytes ÷ 3 plus `max_tokens`. The first
  part is usually more than the input tokens, but long prompts full of code have come out about
  20% above it. With CodeKB's `max_tokens` of 128000 that is roughly 130k per
  request. If the reservation would take the day's total past `BRIDGE_DAILY_TOKEN_LIMIT`, or the
  lifetime total past `BRIDGE_TOTAL_TOKEN_LIMIT`, the request is refused with
  `ThrottlingException` (429) and nothing is sent. What CodeKB does next is its own retry
  policy; it was not tested against a refusing bridge. Chat and overviews get another error code,
  and settle a broken-off answer differently: see [Chat and overviews](#chat-and-overviews).
- **Reservation is taken only once a concurrency slot is free**, so queued requests hold none.
- **On success** the reservation is replaced by the API's reported usage: input + output (which
  includes thinking) + cache writes + cache reads.
- **Released** (counts nothing) when the request was refused before it was processed: invalid
  request, bad API key, the API's own 429, or a failure before the request was sent. This also holds
  when the API reports such an error inside the stream, as long as the answer had not begun.
- **Kept at the estimate** when the outcome is unknown: timeout, API 5xx, the client
  disconnecting after the request was sent, or any error after the answer began. The API may have billed it, so the ledger errs high.
- **Days are UTC.** In Taipei (UTC+8) the day turns over at 08:00.
- **Tokens, not money.** Cache reads cost much less than input tokens but count the same here.
  The limits are a conservative token ceiling, not an exact bill.

Make the daily limit comfortably larger than `BRIDGE_MAX_CONCURRENCY` × ~130k, or concurrent
reservations alone will be refused.

**To change a limit:** edit `.env.bridge`, run `docker compose up -d bridge`, then check
`curl -s 127.0.0.1:8787/healthz`. The ledger is kept, so a limit lowered below what is already
used refuses new requests at once.

## Chat and overviews

CodeKB's agent chat and overviews use Amazon Bedrock's `Converse` API, which the bridge
translates to the Claude Messages API.

- **They always answer directly.** With `BRIDGE_LLM_BACKEND=batch` they go to the Claude API at
  full price; only analyses use batches. With `bedrock` they are forwarded to Amazon Bedrock
  unchanged, unless `BRIDGE_BEDROCK_CONVERSE_CACHE` is on.
- **They have their own slots** (`BRIDGE_CONVERSE_CONCURRENCY`), and share the token limits with
  everything else.
- **One question is several requests.** The agent looks things up step by step and sends the
  whole conversation again each time, so tokens add up faster than the length of the answer
  suggests.
- **An overview is large.** CodeKB first lets the model explore the code, then writes four
  documents from its report. A space of 120 files took 8 minutes and 2.4 million tokens in
  the ledger (1.6 million of them cache reads), more than the default
  `BRIDGE_DAILY_TOKEN_LIMIT`. Raise the limit first: an overview that hits it fails, and what
  it used is spent.
- **Do not lower `CODEKB_OVERVIEW_MAX_TOKENS`** (CodeKB's default is 128000). With 32000 the
  report was cut off and CodeKB produced no document at all, while its status still said
  `completed`. The report for those 120 files took roughly 100000 output tokens, so a much
  larger space may reach 128000 and fail the same way. CodeKB has no way to continue a report,
  on real AWS either. For a large project, create one space per module, generate each overview,
  and group the spaces in a hyperspace, whose overview is written from theirs (not tried with
  this bridge yet). Analysis and chat do not have this limit.
- **At a token limit** the request is refused with `ServiceQuotaExceededException` (400), not
  `ThrottlingException`: CodeKB's agent library would retry the latter for minutes.
- **An answer that breaks off** (the connection fails, CodeKB stops, the bridge is stopped) is
  charged as its input plus the full `max_tokens`, since the output so far is not known. If it
  broke off before the API reported the input, the reservation is kept, or released for the
  refusals listed under [Spending limits](#spending-limits).
- **CodeKB shows fewer tokens than the ledger.** Its usage display leaves out cached tokens, so
  a question shown as 3,000 tokens can be 40,000 in the ledger. The counters
  `bedrock.converse.tokens.*` have the split (see [operations](operations.md)).
- **If you close the page** while an answer is being written, CodeKB still reads that request to
  its end, then stops: the rest of the answer is billed, no further step is sent.
- **If CodeKB itself goes away** mid-answer (stopped, or its read timeout), the bridge stops the
  request. The output so far, hidden thinking included, is not reported, so the ledger counts
  the input plus the request's whole `max_tokens`. The bill is lower than that. With the
  `bedrock` backend the reservation is kept.
- Not supported, refused with a 400 that names the field: images, documents, guardrail settings
  and other Bedrock-only fields (except with the `bedrock` backend, which forwards them).

## CodeKB settings (`codekb.env`)

Every line CodeKB needs changed from its defaults to run against the bridge, why, and what
happens if it is left out or changed. Values in `examples/codekb.env.example` are working values
for the bundled stack.

| Variable | Why it is set | Risk if left out or changed |
|---|---|---|
| `AWS_ENDPOINT_URL_BEDROCK_RUNTIME` | Sends model calls and embeddings to the bridge. | Calls go to real AWS Bedrock: they fail with the fake key, or are billed there if real AWS credentials are present. |
| `AWS_ENDPOINT_URL_S3VECTORS` | Sends vector reads and writes to the bridge. | Vector writes go to real AWS. CodeKB writes vectors only after summarising, so the model tokens are already spent when this fails. `scripts/preflight.sh` catches it first. |
| `AWS_ENDPOINT_URL_S3` | Sends file storage to the bundled SeaweedFS (not through the bridge), `http://storage.localhost:8333`. CodeKB puts the bucket in the host name (`codekb-files.storage.localhost`); the storage service has that name as a network alias in `compose.yaml`. | Files go to real AWS S3. With another `CODEKB_S3_BUCKET` and the alias not renamed, file storage fails to connect. |
| `CODEKB_SECURITY_CSP` | CodeKB's own browser policy plus the storage address, so that the web page can upload zips. | Left out: the browser blocks zip upload on the web page; everything else works. A wider policy weakens the page's protection against injected scripts. |
| `AWS_ACCESS_KEY_ID` | The key ID CodeKB signs every request with. | Must equal `BRIDGE_ACCESS_KEY_ID` and the SeaweedFS identity, or every call gets 403. |
| `AWS_SECRET_ACCESS_KEY` | The matching secret (`BRIDGE_SECRETS_DIR/bridge_secret_access_key`). | Same as above. |
| `AWS_REGION` | A region for clients that need one. | None locally; keep `us-east-1`. |
| `CODEKB_AWS_ACCOUNT_ID` | CodeKB builds names from it. | Any 12 digits work locally. |
| `CODEKB_STORAGE_BACKEND` | Selects S3 Vectors storage, the backend the bridge emulates. | Another backend is not served by the bridge. |
| `CODEKB_S3_BUCKET` | Bucket for CodeKB's files; `scripts/init_storage.sh` creates `codekb-files`. | A missing bucket fails the first write. |
| `CODEKB_S3_REGION` | Region for the file client. | Keep `us-east-1`. |
| `CODEKB_S3_VECTORS_BUCKET` | Vector bucket name. | Must equal `BRIDGE_VECTOR_BUCKET`, or vector calls get 404. |
| `CODEKB_S3_VECTORS_INDEX` | Vector index name. | Must equal `BRIDGE_VECTOR_INDEX`. |
| `CODEKB_S3_VECTORS_REGION` | Region for the vector client. | Keep `us-east-1`. |
| `CODEKB_ALLOWED_GIT_HOSTS` | Hosts CodeKB may clone from. | Required: CodeKB refuses every Git URL when it is empty. |
| `CODEKB_GITHUB_CUSTOM_HOST`, `CODEKB_GITLAB_CUSTOM_HOST`, `CODEKB_BITBUCKET_CUSTOM_HOST` | With `compose.gitea.yaml`, one of them is `http://gitea.internal`: Gitea takes that service's place. | That service's own site cannot be used with a token meanwhile. Delete a token saved for it earlier: testing it on the page would send it to your Gitea. |
| `CODEKB_GIT_CREDENTIALS_PROVIDERS` | Services you can save a token for (CodeKB's default is `github`). | Without the service you chose, the page does not offer it. |
| `CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES` | `true` with `compose.gitea.yaml`: the proxy has a private address. | Applies to every host in `CODEKB_ALLOWED_GIT_HOSTS`: list only hosts you trust. |
| `CODEKB_BEDROCK_MODEL_ID` | The model for everything CodeKB does. | Must be a key in `BRIDGE_MODEL_MAP`, or every model call gets 400. |
| `CODEKB_SUMMARIZATION_MODEL_ID`, `CODEKB_BUSINESS_CONTEXT_MODEL_ID`, `CODEKB_CHAT_MODEL_ID`, `CODEKB_OVERVIEW_MODEL_ID` | Another model for one kind of work (optional). | Same as above. |
| `CODEKB_BEDROCK_REGION` | Region for the model client. | Keep `us-east-1`. |
| `CODEKB_BEDROCK_READ_TIMEOUT` | Seconds CodeKB waits for one model response (its default is 1800). | Too low: long summaries time out, and the bridge keeps the reservation for each. |
| `CODEKB_SUMMARIZATION_CONCURRENCY` | Parallel summarisation calls (CodeKB default 40). | Above `BRIDGE_MAX_CONCURRENCY` the extra calls just wait at the bridge. |
| `CODEKB_LLM_STARTUP_CHECK` | CodeKB checks its model settings once at startup. | Off: a wrong model map shows up only at the first analysis. On costs a small model call per start for each kind of work that is switched on and has settings of its own. |
| `CODEKB_REQUIRE_AUTHENTICATION` | Off: CodeKB's login supports only Amazon Cognito, which does not exist locally. | Off means anyone who can reach CodeKB's port can use it as any user. Bind CodeKB to 127.0.0.1 on a machine only you use. |
| `CODEKB_REQUIRE_AUTHORIZATION` | Off, for the same reason. | Same as above. |
| `CODEKB_BEDROCK_GUARDRAIL_ENABLED` | Off: Bedrock Guardrails does not exist outside AWS. | CodeKB's secret and personal-data filtering is gone. The bridge redacts common secret formats instead; personal data is **not** filtered (see [security.md](security.md)). |
| `CODEKB_AGENT_HOPPER_ENABLED` | On: agent chat works through the bridge. See [Chat and overviews](#chat-and-overviews). | `false` hides the chat. |
| `CODEKB_OVERVIEW_GENERATION_ENABLED` | On: overviews are generated when you ask for one on the web page. | `false` hides the button. |
| `OTEL_LOGS_EXPORTER` | `none`: logs to stdout only (CodeKB requires a value). | Another exporter tries to send logs elsewhere. |
| `OTEL_SERVICE_NAME` | Service name in logs. | Cosmetic. |
| `CODEKB_LOG_LEVEL` | CodeKB's log level. | Cosmetic. |
