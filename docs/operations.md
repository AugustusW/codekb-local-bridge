# Operations

Commands run from the repository root. Tested on macOS with Docker Desktop only.

## Lifecycle

- **Runs only while started.** Every service has `restart: "no"`: nothing starts on its own at
  boot, after Docker Desktop restarts, or after a crash. Start it when you want to analyse or
  search, stop it when done.
- **The only running cost is model API tokens**, counted by the bridge (see
  [configuration.md](configuration.md#spending-limits)). An idle stack makes no Claude calls.
  Embeddings run on your own Ollama; the compose health check calls `/healthz` every 30 s, which
  does one small embedding on each configured Ollama endpoint (and so keeps a fallback host awake).
- **Data lives in three Docker volumes**, inside Docker Desktop's virtual disk on this machine:

  | Volume | Holds | If lost |
  |---|---|---|
  | `pgvector_data` | Vectors and their metadata | Re-analyse each space; pays the model cost again |
  | `storage_data` | CodeKB's files (space records, analysis output) | Spaces disappear from CodeKB; re-analyse |
  | `bridge_state` | Usage ledger | The limits start counting from 0 again |

  The volume names get the compose project prefix (`docker volume ls | grep codekb`).
- **These delete data:** `docker compose down -v`, `docker volume rm` of one of the volumes, and
  Docker Desktop's *Reset to factory defaults*, *Clean / Purge data* or uninstall.
  `docker compose down` (without `-v`), `stop` and restarts keep it.
- **Nothing is backed up automatically.** See [Backup and restore](#backup-and-restore).

## Start and stop

```sh
docker compose up -d --build       # start the bridge, pgvector and SeaweedFS
scripts/preflight.sh codekb.env    # before creating a space: every check must pass
docker compose stop                # stop, keep data
docker compose down                # stop and remove containers, keep data
```

`scripts/preflight.sh` runs inside the CodeKB image with the
same env file and checks, without any Claude call: that embeddings come back through the bridge,
that every model set in it is in `BRIDGE_MODEL_MAP`, that the vector index exists with the
embeddings' dimension, and that the file store accepts a write and refuses a wrong `IfMatch`
with 412. It does not check that your Claude API key is valid or has credit. CodeKB writes vectors only after it has summarised
every component, so a broken vector endpoint otherwise shows up after the model tokens are spent.

Start CodeKB itself on the same network (it reads `codekb.env` next to `compose.yaml`):

```sh
docker compose --profile codekb up -d
```

While a CodeKB container started by `scripts/analyze_zip.sh` or `scripts/e2e.sh`
(`codekb-bridge`, `codekb-e2e`) exists, it is attached to the stack's network, and
`docker compose down` reports that the network has active endpoints. Remove that container
first (`docker rm -f codekb-bridge`).

## Emergency stop

```sh
docker compose stop bridge
```

CodeKB's model and vector calls then fail at once (connection refused) and no further tokens
are spent. Requests already sent to the Claude API finish on Anthropic's side and are billed.

## Health and usage

```sh
curl -s 127.0.0.1:8787/healthz
```

Returns 200 when the database, usage ledger and embedding endpoints are reachable, 503
otherwise. For the model it reports only the configured backend name: it does not call the
Claude API, so a wrong or empty-credit key still shows 200. Each call embeds a short text on
every Ollama endpoint.

```sh
python scripts/e2e_probe.py stats      # needs Python with boto3 and httpx (requirements-dev.txt)
```

A signed request to `/_bridge/stats`. It returns:

- `usage`: `day_total` (current UTC day) and `grand_total` (ledger lifetime);
- `counters`: model calls, embeddings by backend, refusals by reason, redactions, and
  `body_too_large` (requests over 32 MB, refused unread);
- `vector_rows`;
- `unknown_ops`: calls the bridge does not serve, since the bridge started. Anything here means
  CodeKB used an API this release does not cover.

### Chat and overview counters

| Counter | Meaning |
|---|---|
| `bedrock.converse.claude` | Requests the Claude API accepted. |
| `bedrock.converse.forward` | Requests Amazon Bedrock accepted (`bedrock` backend). |
| `bedrock.converse.tokens.<kind>` | Tokens of complete answers: `input`, `output`, `cache_read`, `cache_write`. Their prices differ; the ledger only has the sum. |
| `bedrock.converse.budget_refused` | Refused at a token limit. |
| `bedrock.converse.disconnected` | The client left before the answer was complete. |
| `bedrock.converse.error.<kind or status>` | Failed requests, by kind, or by HTTP status for answers from Amazon Bedrock. |
| `bedrock.converse.unknown.<type>` | Events or content the bridge does not know and left out. Anything here is worth an issue. |
| `bedrock.converse.ledger_error` | The usage could not be written; the reservation stays. |
| `bedrock.converse.forward_no_guardrail`, `forward_no_usage`, `forward_unreadable` | `bedrock` backend: sent without a guardrail; no usage in the answer, reservation kept; a message the bridge could not read (forwarded all the same). |

With nothing running, `usage.reserved` holds only the requests whose outcome is unknown.

### Bedrock backend counters

With `BRIDGE_LLM_BACKEND=bedrock`:

| Counter | Means | Look at |
|---|---|---|
| `bedrock.invoke.forward` | Successful forwards | |
| `bedrock.invoke.forward_error.<status>` | Bedrock answered with this HTTP status | 403: the credential or its IAM policy; 400 naming the model: use an inference profile ID in `BRIDGE_MODEL_MAP`; 429: Bedrock quota, see [Low request quotas](configuration.md#low-request-quotas) |
| `bedrock.converse.cache_points` | Requests to which `BRIDGE_BEDROCK_CONVERSE_CACHE` added cache points | `bedrock.converse.tokens.cache_read` should rise with it |
| `bedrock.rate_waits` | Requests, chat included, that waited for `BRIDGE_BEDROCK_REQUESTS_PER_MINUTE` | |
| `bedrock.invoke.forward_error.server` / `.timeout` | No answer: could not connect, connection broken, or `BRIDGE_BEDROCK_READ_TIMEOUT` passed | Endpoint, region, network |
| `bedrock.invoke.forward_no_usage` | A 2xx answer without token usage; its whole reservation was kept | If it keeps rising, the ledger runs high and limits are reached early |
| `bedrock.invoke.forward_no_guardrail` | Requests forwarded without a guardrail header | Turn on CodeKB's Bedrock guardrail |
| `bedrock.invoke.budget_refused` | Refused by the bridge's token limits | Limits |

### KMS counters

With `compose.kms.yaml`, `kms.<operation>.<result>`: the operation is `GenerateDataKey` (a token is
saved), `Decrypt` (a token is read), `DescribeKey` or `other`; the result is `ok` or the error code.
`kms.Decrypt.InvalidCiphertextException` means a saved token cannot be read, usually because
`bridge_kms_key` was replaced; the log then names the fingerprints of both keys.

### Batch backend counters

With `BRIDGE_LLM_BACKEND=batch`, `/_bridge/stats` also returns `batch_inflight` (each sent batch
still waiting: its ID, number of requests, age in seconds and reserved tokens) and
`usage.reserved` (tokens held by reservations not yet settled or released, already included in
the totals).

| Counter | Means | Look at |
|---|---|---|
| `batch.submitted` / `batch.requests` | Batches created, and requests in them | Requests per batch: low means the window closes too early |
| `batch.dedup_joined` | Requests that joined an identical waiting request | Usually CodeKB re-sending after its read timeout: raise `CODEKB_BEDROCK_READ_TIMEOUT` |
| `batch.ttl_hit` | Requests answered from a recent identical success | Set `BRIDGE_BATCH_RESULT_TTL_SECONDS=0` when measuring |
| `batch.result.<type>` | Results by type: `succeeded`, `errored`, `canceled`, `expired` | `expired`: the batch took more than 24 hours |
| `batch.result_missing` | A request had no result line; its reservation was kept and the batch is not deleted | Should stay 0; check the batch in the Console |
| `batch.create_rejected.<kind>` | Creating a batch was refused or never sent (`validation`, `auth`, `rate_limit`, `connect`, `config`: the key file could not be read); reservations released | `auth`: the key; `rate_limit`: the account's batch limits |
| `batch.create_unknown` | Creating a batch timed out or got a server error; reservations kept | Each one may be billed twice, see [Batch backend](configuration.md#batch-backend) |
| `batch.poll_error` | A status check failed; the bridge keeps trying | Network |
| `batch.abandoned` | The bridge stopped waiting for a batch: 20 failed checks in a row, a 401, 403 or 404, more than 25 hours, or results that could not be read; reservations kept. The batch is not deleted | The batch in the Console |
| `batch.delete_failed` | A batch could not be deleted after reading | Delete it in the Console |
| `batch.ledger_error` | An answer went out but the ledger could not record it | The `bridge_state` volume |

**Restarts.** A batch already sent is lost to the bridge when it restarts: its callers get an
error, its reservations stay, and Anthropic still processes (and bills) it. Requests still
waiting to be sent give their reservations back on a normal stop. CodeKB sends the lost requests
again, into new batches. To see or cancel a batch, open the Batches page of the Claude Console.

**Releasing stuck reservations.** Reservations of lost batches stay in `usage.reserved`. Once
`batch_inflight` is empty and the lost batches have ended in the Console, release them:

```sh
docker compose exec -T -u bridge bridge python -c "import sqlite3; c=sqlite3.connect('/state/usage.sqlite3'); print(c.execute(\"UPDATE usage SET state='released' WHERE state='reserved'\").rowcount); c.commit()"
```

This releases every open reservation, so run it only while no request is in progress. The
tokens the lost batches were billed for are then not counted; compare with the Console.

**Measuring a run.** Set `BRIDGE_BATCH_RESULT_TTL_SECONDS=0`, or a repeated run can be answered
from kept results and look cheaper than it is.

To go back to the Claude API: run `docker compose up -d --force-recreate bridge` without
`-f compose.bedrock.yaml` (a plain restart keeps the old secret mounts). The usage ledger is the
same for both.

## Turning the emulated KMS off

1. Put the `#` back before `AWS_ENDPOINT_URL_KMS` and `CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN` in
   `codekb.env`.
2. Take `compose.kms.yaml` out of `COMPOSE_FILE` in `.env` (or out of your `-f` options).
3. Run `docker compose up -d --force-recreate bridge`, then `docker compose --profile codekb up -d`.
   A plain restart keeps the old settings.

Public repositories and zip uploads keep working. Keep `bridge_kms_key`: when you turn it on again,
saved tokens can be read again.

**A lost or replaced `bridge_kms_key`.** CodeKB then cannot decrypt the saved token. Save the token again
on the **Git credentials** page; nothing else depends on the key. If you put the old file back instead,
run `docker compose up -d --force-recreate bridge`: the bridge reads it only when it starts.

## Turning the Gitea proxy off

1. Delete the Gitea token on CodeKB's **Git credentials** page. Do this first: once the address is gone,
   testing the saved token there would send it to the real service.
2. In `codekb.env`, remove the `CODEKB_*_CUSTOM_HOST` line and `CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES`, and take
   `gitea.internal` out of `CODEKB_ALLOWED_GIT_HOSTS`.
3. Take `compose.gitea.yaml` out of `COMPOSE_FILE` in `.env`.
4. Run `docker compose --profile codekb up -d --remove-orphans`.

Spaces made from Gitea stay and can be searched; they cannot be refreshed.

**The certificate** lasts ten years. `scripts/preflight.sh` says when fewer than 30 days are left;
`scripts/init_storage.sh` then makes a new one. Load it with
`docker compose --profile codekb up -d --force-recreate gitea-proxy codekb`.

## Backup and restore

Wait until no analysis or overview is running, and stop a CodeKB container you started by hand
(`docker stop <name>`). Then, in this repository:

```sh
scripts/backup.sh                                          # or: scripts/backup.sh /other/disk
scripts/restore.sh ~/codekb-backup/20261219-101500         # the path backup.sh printed
```

`backup.sh` stops the stack, writes one archive for each of the three volumes, checks them and starts
again what was running. It prints `backup: <directory>` only if all three are good; a directory
ending in `.partial` is an unfinished backup. The archives are compressed copies of the volumes, so
make sure the disk has room. They hold your source code, unencrypted.

`restore.sh` **replaces the data in all three volumes**. It checks the archives first and asks before
it deletes anything. Restore with the same version of this repository that made the backup.
It keeps your containers and their settings, and starts again only what was running. On a new machine
start the stack once first (`docker compose up -d`), so that the volumes exist.

Not in the backup:

- `.env.bridge`, `codekb.env` and the secrets directory (`~/.config/codekb-bridge` or your
  `BRIDGE_SECRETS_DIR`). Keep a private copy; it holds your API key. The database password is stored
  inside `pgvector_data`, so on a new machine copy the old secrets back **before** running
  `scripts/init_storage.sh`, which creates new ones only where none exist. The same goes for
  `bridge_kms_key`: without the old one, GitHub tokens in the backup cannot be read.
- The models of the optional Ollama container (`ollama_data`); pull them again.

## Removing everything

```sh
docker compose down -v                 # deletes all three volumes, including the usage ledger
rm -r ~/.config/codekb-bridge          # generated secrets (not your Claude API key file elsewhere)
```

After this the spending limits start from 0.

## Upgrading CodeKB

The bridge is tested against the CodeKB version in `compat/codekb.json`. For a new version:

1. Update `codekb_tag` and `codekb_commit` in `compat/codekb.json`.
2. `scripts/fetch_codekb.sh` to fetch and build that tag, then record the new Dockerfile hash,
   image ID and boto3/botocore versions in `compat/codekb.json`.
3. `scripts/run_codekb_contract.sh`: CodeKB's own clients against the bridge, with fake model
   and embedding backends (no tokens).
4. `scripts/e2e.sh`: a full analysis of a small public repository. This spends model tokens.
5. Check `unknown_ops` in the stats. Anything new is an API the bridge must learn first.
