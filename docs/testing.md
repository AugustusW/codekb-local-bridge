# Testing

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
- The `batch` backend was run end to end with CodeKB v1.2.1 against the Batches API once, on a small
  repository.
- The `bedrock` backend was run against real AWS: see [below](#bedrock-backend-on-real-aws).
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

Not tested: a full analysis on Linux, Windows hosts, repositories much larger than those above, and how CodeKB reacts when
the bridge refuses a request at a spending limit mid-analysis. Nor are private repositories by Git URL on GitLab, Bitbucket or a Git
server other than Gitea; upload a zip instead.

### Bedrock backend on real AWS

Run on 2026-12-19 and 20 in `ap-southeast-2`, with one new AWS account. The automated tests use a local fake Bedrock
and compare the bridge's signatures with those of the boto3 client.

- A full analysis with CodeKB v1.2.1 and Claude Sonnet 4.6 (`au.anthropic.claude-sonnet-4-6`) of a private
  repository: 175 files, 828 functions. It took 13 minutes, 104 requests and about 537k tokens, roughly 3 USD
  at list price, and every function got a description. This was the second try: the first ended as `FAILED`
  because of the account's [low request quota](configuration.md#low-request-quotas).
- Single requests with Claude Haiku 4.5: `InvokeModel` by inference profile ID and by ARN, `Converse`,
  `ConverseStream`, tool use in a stream, an error from AWS passed on, and the bridge's own refusals. The
  ledger matched the usage AWS reported. `Converse` also with Amazon Nova Micro.
- Credentials: an IAM key pair, temporary credentials with a session token, and a short-term Bedrock API key.

- A stack started with `compose.bedrock.yaml`, with CodeKB and Claude Sonnet 4.6, on a made-up project of 12
  functions with made-up secrets: analysis, chat with a follow-up question, and the four overview documents.
- Guardrails, with the rules CodeKB's own setup creates: masked in the prompt for `InvokeModel`, `Converse` and
  `ConverseStream`, but [not in tool results](security.md). No made-up secret ended up in a description or
  document. Asked to spell out a key, Bedrock stopped the answer (`content_filtered`) and CodeKB showed an
  empty one.
- Prompt caching: a second request read what the first one wrote, for `Converse` and `InvokeModel`, and the
  ledger matched.
- The overview of the 828-function repository with `BRIDGE_BEDROCK_CONVERSE_CACHE=on` and a limit of 9 requests
  per minute: 8 minutes, 19 requests, 2.3 million tokens, of which 2.0 million were read from the cache. At the
  prices we assumed (3.30 USD per million input tokens, 16.50 output, 0.33 cache read, 4.13 cache write) that is
  about 2.30 USD; the same tokens without the cache would be about 8.20 USD.

Not tested on real AWS: other regions, and the Claude 5 models, which this account could not use.

## Compatibility

`compat/codekb.json` records the CodeKB tag and commit the bridge was tested against (v1.2.1),
the boto3/botocore versions inside the built image (1.43.113), and those pinned in the clone's
`uv.lock` (1.43.106), which the contract tests use. Other CodeKB versions are not tested; see
[Upgrading CodeKB](operations.md#upgrading-codekb).
