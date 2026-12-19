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
  directly, or on CodeKB's web page (**New space**, **Upload zip**). Use this for private code: no
  Git URL or Git credentials are involved.
- Creating a space from a **private GitHub repository** by URL, with one extra compose file; see
  [Private GitHub repositories](#private-github-repositories).
- Creating a space from a repository on **your own Gitea** by URL, with two extra compose files; see
  [Repositories on your own Gitea](#repositories-on-your-own-gitea).
- Search over the analysed space.
- **Agent chat** and **overviews**, on request from CodeKB's web page. Run against the real Claude
  API on one project; an overview of a much larger project may fail. See [Testing](#testing) and
  [Chat and overviews](docs/configuration.md#chat-and-overviews).

What does **not** work:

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
`codekb.env`; see [Batch backend](docs/configuration.md#batch-backend). Chat and overviews do not
wait for a batch: with this backend they use the Claude API directly, at full price.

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
cp examples/bridge.env.example .env.bridge        # Claude Sonnet 5.5 by default; adjust the limits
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
`http://storage.localhost:8333`). Upgrading from 0.2.0: run `docker compose up -d --build` (the bridge image
must match `compose.yaml`) and add `bridge:8787` to `BRIDGE_ALLOWED_HOSTS` in `.env.bridge`
(`scripts/analyze_zip.sh` uses the service names and stops with a message without it). An
existing `codekb.env` using `host.docker.internal` keeps working on Docker Desktop. See the
[CHANGELOG](CHANGELOG.md).

Open http://127.0.0.1:8000 and create a space from a public Git URL on a host listed in
`CODEKB_ALLOWED_GIT_HOSTS`.

**Run `scripts/preflight.sh` before creating a space.** It runs inside the CodeKB image with the
same env file and checks, without any Claude call: that embeddings come back through the bridge,
that every model set in it is in `BRIDGE_MODEL_MAP`, that the vector index exists with the
embeddings' dimension, and that the file store accepts a write and refuses a wrong `IfMatch`
with 412. It does not check that your Claude API key is valid or has credit. CodeKB writes vectors only after it has summarised
every component, so a broken vector endpoint otherwise shows up after the model tokens are spent.

### Analysing private code from a zip

On CodeKB's web page, choose **New space**, then **Upload zip** (500 MB at most). Your browser sends
the file to the bundled storage on this machine. This needs the `AWS_ENDPOINT_URL_S3` and
`CODEKB_SECURITY_CSP` lines from `examples/codekb.env.example`; `scripts/preflight.sh` says whether
it is on. See [Zip upload on the web page](docs/configuration.md#zip-upload-on-the-web-page).

Or from the command line, with a CodeKB container of its own:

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

CodeKB addresses S3 buckets in the host name (`codekb-files.storage.localhost`). The storage service
has that name as a network alias; if you change `CODEKB_S3_BUCKET`, rename the aliases in
`compose.yaml` and the host in `CODEKB_SECURITY_CSP`. The scripts also pass `--add-host codekb-files.host.docker.internal:host-gateway`,
so an env file using `host.docker.internal` works on Docker Desktop.

### Private GitHub repositories

CodeKB keeps your GitHub token encrypted with a key from AWS KMS. `compose.kms.yaml` makes the bridge
play that part, with a key file on your machine.

1. Create the key file (your other secrets are kept): `scripts/init_storage.sh`
2. Edit `.env` next to `compose.yaml` and set `COMPOSE_FILE`, or extend the line you already have. The
   order matters, and compose no longer loads a `compose.override.yaml` unless you list it too:

   ```sh
   COMPOSE_FILE=compose.yaml:compose.kms.yaml
   # with the bedrock backend:
   # COMPOSE_FILE=compose.yaml:compose.bedrock.yaml:compose.kms.yaml
   ```

3. Edit `codekb.env`. Add these lines, or remove the `#` if they are there. If your other endpoints use
   `host.docker.internal` instead of `bridge`, use that name here too: the bridge answers only to the
   names in `BRIDGE_ALLOWED_HOSTS`.

   ```sh
   AWS_ENDPOINT_URL_KMS=http://bridge:8787
   CODEKB_GIT_CREDENTIALS_KMS_KEY_ARN=arn:aws:kms:us-east-1:000000000000:key/codekb-git-credentials
   ```

4. Start, check, and recreate CodeKB:

   ```sh
   docker compose up -d --build --wait
   scripts/preflight.sh codekb.env                 # must say: PASS  Git tokens (KMS)
   docker compose --profile codekb up -d
   ```

5. Save a token on CodeKB's **Git credentials** page. Use a
   [fine-grained token](https://github.com/settings/personal-access-tokens) for only the repositories
   you want to analyse, with **Contents: Read-only**.

To turn it off, see [Turning the emulated KMS off](docs/operations.md#turning-the-emulated-kms-off).

For a project that keeps changing, a Git URL is the better choice: CodeKB can refresh such a space and
compare it with the last commit. It cannot refresh a space made from a zip; a new zip makes a new space
and a full analysis.

### Repositories on your own Gitea

CodeKB knows three services: GitHub, GitLab and Bitbucket. `compose.gitea.yaml` adds a small nginx that
makes your Gitea look like one of them, and serves Git to CodeKB over https inside the compose network. It
passes on only what CodeKB needs to read: two API requests, and `git fetch`.

1. Create the certificate (your other secrets are kept): `scripts/init_storage.sh`
2. Edit `.env` next to `compose.yaml`. `GITEA_URL` is your Gitea as a container sees it, without a path; the
   line below is for a Gitea on this machine. For one on another machine use `https://` and the
   name on its certificate (an IP address does not work), or the token crosses your network in clear text.

   ```sh
   COMPOSE_FILE=compose.yaml:compose.kms.yaml:compose.gitea.yaml
   # with the bedrock backend:
   # COMPOSE_FILE=compose.yaml:compose.bedrock.yaml:compose.kms.yaml:compose.gitea.yaml
   GITEA_URL=http://host.docker.internal:3000
   ```

3. Choose which service Gitea takes the place of. CodeKB has one address and one token for each, so that
   service's own site cannot be used with a token meanwhile. Pick one you do not use:

   | In the place of | Setting in `codekb.env` | Name to add to `CODEKB_GIT_CREDENTIALS_PROVIDERS` |
   |---|---|---|
   | Bitbucket (the example) | `CODEKB_BITBUCKET_CUSTOM_HOST` | `bitbucket` |
   | GitLab | `CODEKB_GITLAB_CUSTOM_HOST` | `gitlab` |
   | GitHub | `CODEKB_GITHUB_CUSTOM_HOST` | `github` |

   If you saved a token for that service before, delete it on the **Git credentials** page first: testing it
   there would send it to your Gitea.

4. Edit `codekb.env`. Besides the two KMS lines from
   [Private GitHub repositories](#private-github-repositories) it needs:

   ```sh
   CODEKB_ALLOWED_GIT_HOSTS=github.com,gitea.internal
   CODEKB_ALLOW_PRIVATE_GIT_ADDRESSES=true
   CODEKB_BITBUCKET_CUSTOM_HOST=http://gitea.internal
   CODEKB_GIT_CREDENTIALS_PROVIDERS=github,bitbucket
   ```

5. Start, check, and recreate CodeKB:

   ```sh
   docker compose up -d --build --wait
   scripts/preflight.sh codekb.env                 # must say: PASS  Gitea
   docker compose --profile codekb up -d
   ```

6. In Gitea, create a token (**Settings**, **Applications**) with **repository: Read** and **user: Read**.
   Such a token reads every repository its account can see, so use an account that sees only the ones you want
   to analyse. Save it on CodeKB's **Git credentials** page under the service you chose.
7. Create a space with the URL `https://gitea.internal/OWNER/REPOSITORY`. That name exists only inside the
   compose network; your browser cannot open it.

CodeKB shows the name of the service you chose, not "Gitea". Names that start with a dot (`.profile`) are
refused. On Linux, a Gitea that listens only on `127.0.0.1` cannot be reached from a container.
`scripts/analyze_zip.sh`, `scripts/e2e.sh` and a CodeKB you start with `docker run` do not use this proxy.

To turn it off, see [Turning the Gitea proxy off](docs/operations.md#turning-the-gitea-proxy-off).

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
[Testing](#testing)). With Sonnet 5.5 only CodeKB's start-up check (three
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
[Bedrock backend](docs/configuration.md#bedrock-backend).

## Configuration

All settings, defaults and the reason for each CodeKB setting: [docs/configuration.md](docs/configuration.md).
The ones you are most likely to change, in `.env.bridge`:

| Variable | Default | |
|---|---|---|
| `BRIDGE_MODEL_MAP` | none (the example allows Claude Sonnet 5.5) | The models CodeKB may use. See [Choosing the model](#choosing-the-model) |
| `BRIDGE_DAILY_TOKEN_LIMIT` | `2000000` | Tokens per UTC day |
| `BRIDGE_TOTAL_TOKEN_LIMIT` | `0` (none) | Tokens over the ledger's lifetime |
| `BRIDGE_MAX_CONCURRENCY` | `8` | Model requests in flight |
| `BRIDGE_EMBED_PRIMARY_URL` / `BRIDGE_EMBED_FALLBACK_URL` | none | Ollama endpoints |

After editing `.env.bridge`, run `docker compose up -d bridge` (a restart does not re-read it).

**How tokens are counted.** Before each model request the bridge reserves an estimate (request
bytes ÷ 3 + `max_tokens`, about 130k with CodeKB's defaults) and refuses the request with
`ThrottlingException` if that would pass a limit. On success the reservation becomes the
usage the API reports. It is released when the request was refused unprocessed (invalid, bad key,
the API's 429), and kept at the estimate when the outcome is unknown (timeout, API 5xx). Chat and
overviews differ in the error code and for answers that break off. The ledger counts tokens, not
money. Details: [Spending limits](docs/configuration.md#spending-limits).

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
- **Nothing is backed up automatically.** Lost analyses must be paid for again, and if the ledger
  is lost, the limits start from 0. Use `scripts/backup.sh` and
  `scripts/restore.sh`:
  [docs/operations.md](docs/operations.md#backup-and-restore).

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
- `scripts/run_converse_contract.sh`: chat and overview calls made by the Strands agent library
  inside the CodeKB v1.2.1 image, with CodeKB's model settings, against bridges with a fake
  model (no tokens). Includes a negative control that must fail.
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
- Zip upload on the web page was run on 2026-12-19 on macOS with the Chromium 161, Firefox 162 and
  WebKit 27.2 builds that Playwright ships: a small zip and a 40 MB one each, up to the start of the
  analysis, with no valid Claude key. With CodeKB's own policy all three browsers blocked the upload. Safari
  itself and browsers on Linux were not tried; CI checks the same request with curl.
- The emulated KMS was run on 2026-12-19 on macOS with CodeKB's own credential code and a made-up token,
  in a separate stack: saved, read back, not found in clear text in the storage, unreadable after the
  key was replaced, and repaired by saving again. With a real read-only GitHub token a very small
  private repository (one Python file, 45 lines) was then analysed with `claude-sonnet-5-5` summaries: 2,492
  tokens. Refreshing it used none without changes, and 2,025 (one request) after a three-line file was
  added. Most of that is CodeKB's fixed instructions, so it says little about larger repositories.
- The Gitea proxy was run on 2026-12-19 on macOS against throwaway Gitea 28.5.0 and 1.25.5 servers, through
  CodeKB's own API and without AI summaries (no tokens). With 28.5.0, in the place of each of the three
  services, a private repository was read and a wrong token refused; a 125 MB repository with 2,000 branches
  was cloned; a refresh picked up one changed file; a push was blocked; the token was not found in any log,
  `docker inspect` or the storage. With 1.25.5 a private repository was read in Bitbucket's place.
  `tests/gitea_proxy_check.py` checks the proxy's rules, also on Linux. A private
  repository on a real Gitea 1.25.5 (a small Python and Vue app: 12 Python files, 1,219 lines; 11 Vue files
  skipped by CodeKB) was then analysed with `claude-sonnet-5-5` summaries: 36 seconds, about 35k tokens, and
  none for a refresh without changes.
- Chat and overviews were run on 2026-12-19 on that app with `claude-haiku-5-5`: questions were
  answered in 13 to 18 seconds, and the four overview documents took 8 minutes and 2.4 million
  tokens. Chat's impact analysis mode and hyperspace overviews were not run.
- The embedding fallback was checked against two real Ollama hosts: switchover after the primary
  timeout, cosine 0.999998 between the two hosts' vectors, and the bridge container refusing to
  start when the fallback reports a different model build. Not inside a full analysis.

- `scripts/backup.sh` and `scripts/restore.sh` were run on 2026-12-19 on macOS against a separate stack with made-up data (two spaces, a hyperspace, 200
  vectors, ledger entries). After deleting the volumes and restoring, every file, vector row and
  ledger row was the same as before. Damaged, incomplete and wrong archives, and a volume still in
  use, were refused with the data intact, and a restore that failed halfway was repaired by running it again. Restoring on another machine was not tried.

- Linux: the stack check (`scripts/ci_stack_check.sh`: stack up, healthz, preflight, the
  bridge running as uid 10001 with no capabilities, the storage refusing a wrong key) ran on
  2026-12-18 in a local Linux arm64 Docker (docker-in-docker) as uid 1001, and runs in CI on
  x86_64 and arm64. No analysis has been run on Linux.

Not tested: a full analysis on Linux, Windows hosts, repositories much larger than the two above, Claude models
other than `claude-haiku-5-5` in a full analysis of more than a few small files, and how CodeKB reacts when
the bridge refuses a request at a spending limit mid-analysis. Nor are private repositories by Git URL on GitLab, Bitbucket or a Git
server other than Gitea; upload a zip instead.

## Compatibility

`compat/codekb.json` records the CodeKB tag and commit the bridge was tested against (v1.2.1),
the boto3/botocore versions inside the built image (1.43.113), and those pinned in the clone's
`uv.lock` (1.43.106), which the contract tests use. Other CodeKB versions are not tested; see
[Upgrading CodeKB](docs/operations.md#upgrading-codekb).

## License

Apache-2.0. See `LICENSE` and `NOTICE` (third-party attributions).
