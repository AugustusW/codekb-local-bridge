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

Tested against CodeKB **v1.2.1**.

**Works:** analysis of public Git repositories, zips, private GitHub repositories and your own Gitea;
search; agent chat and overviews (an overview of a large project may fail).

**Does not work:** CodeKB's user login, which supports only Amazon Cognito and is switched off.

**Not tested:** a full analysis on Linux, Windows hosts, large repositories, and private repositories on
other Git servers (upload a zip instead). What was run, and how: [docs/testing.md](docs/testing.md).

| Model backend | Where Claude requests go |
|---|---|
| `anthropic` (default) | The Claude API, after secret redaction |
| [`batch`](docs/configuration.md#batch-backend) | Claude Message Batches, after secret redaction: half price, but an analysis can take hours |
| [`bedrock`](docs/configuration.md#bedrock-backend) | Amazon Bedrock with your AWS credentials, **not redacted**; its guardrails are not tested |

## Requirements

- Docker with Compose v2.24 or later, on macOS (Docker Desktop, Apple silicon) or Linux (Docker
  Engine, x86_64 or arm64).
- [Ollama](https://ollama.com) with `bge-m3` (`ollama pull bge-m3`). On Linux, use the bundled container:
  see [Embeddings](docs/configuration.md#embeddings-ollama).
- A Claude API key in `~/.config/codekb-bridge/anthropic_api_key` (mode 0600). Do not export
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

Open http://127.0.0.1:8000 and create a space from a public Git URL. Start with a small repository.
`scripts/preflight.sh` finds setup errors that would otherwise show up only after the model tokens
are spent. For private code, see [Adding code to CodeKB](docs/sources.md).

Analysis uses Claude Sonnet 5.5 and stops at 2,000,000 tokens a day; to change either, see
[Choosing the model](docs/configuration.md#choosing-the-model) and
[Spending limits](docs/configuration.md#spending-limits).

Stop with `docker compose stop`. **`docker compose down -v` deletes your analyses**, and nothing is
backed up automatically: see [Backup and restore](docs/operations.md#backup-and-restore).

## Security

- Your source code goes to the Claude API. Secrets in known formats are redacted; **personal data is not**.
- CodeKB runs **without login**. Keep its port on 127.0.0.1, on a machine only you use.
- The bridge and the storage listen on 127.0.0.1 only and check a signature on every request.
- Set a monthly spend limit in the Claude Console as well; the bridge's limits count tokens, not money.

What each safeguard stops, and what remains: [docs/security.md](docs/security.md).

## Documentation

[Adding code](docs/sources.md) · [Configuration](docs/configuration.md) ·
[Operations](docs/operations.md) · [Security](docs/security.md) · [Testing](docs/testing.md) ·
[Changelog](CHANGELOG.md)

## License

Apache-2.0. See `LICENSE` and `NOTICE` (third-party attributions).
