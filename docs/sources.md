# Adding code to CodeKB

A public repository needs no setup: create a space from its Git URL, on a host listed in
`CODEKB_ALLOWED_GIT_HOSTS` in `codekb.env`. For private code there are three ways:

- [A zip](#analysing-private-code-from-a-zip): no Git URL and no token.
- [A private GitHub repository](#private-github-repositories), by URL.
- [A repository on your own Gitea](#repositories-on-your-own-gitea), by URL.

## Analysing private code from a zip

On CodeKB's web page, choose **New space**, then **Upload zip** (500 MB at most). Your browser sends
the file to the bundled storage on this machine. This needs the `AWS_ENDPOINT_URL_S3` and
`CODEKB_SECURITY_CSP` lines from `examples/codekb.env.example`; `scripts/preflight.sh` says whether
it is on. See [Zip upload on the web page](configuration.md#zip-upload-on-the-web-page).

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
container started as in the [Quick start](../README.md#quick-start). With `--no-start` it stops after the upload and prints the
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

## Private GitHub repositories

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

To turn it off, see [Turning the emulated KMS off](operations.md#turning-the-emulated-kms-off).

For a project that keeps changing, a Git URL is the better choice: CodeKB can refresh such a space and
compare it with the last commit. It cannot refresh a space made from a zip; a new zip makes a new space
and a full analysis.

## Repositories on your own Gitea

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

To turn it off, see [Turning the Gitea proxy off](operations.md#turning-the-gitea-proxy-off).
