# Development

CI (`.github/workflows/ci.yml`) checks the pull request title, runs the linters
and type checks, validates the citation metadata (`CITATION.cff`), runs the
unit tests with their coverage, builds and starts the image, scans it for
known vulnerabilities, lints and tests the chart, runs the integration test
and builds the documentation.

Dependencies are declared in `pyproject.toml` and locked, with their hashes, in
`uv.lock`; the image installs exactly the locked runtime dependencies. Use
[uv](https://docs.astral.sh/uv/) and Python 3.13, the version of the base image
(`requires-python` in `pyproject.toml`). To set up the environment, with the
dev dependencies, and run the unit tests:

```bash
uv sync --python 3.13
uv run pytest --cov
```

The app is built on [FOCA](https://foca.readthedocs.io/): its configuration is
`app/config/config.yaml`, and `app/pubgrade_sidecar/app.py` creates the app
(`create_app()`). The image serves it with Gunicorn, with FOCA's settings
(`foca.gunicorn_config`): one worker process with threads, as the sidecar
keeps its deliveries in memory. To run it locally with Flask's development
server, on port 8080, without a cluster:

```bash
cd app
ACCESS_TOKEN=local KUBECONFIG=/dev/null uv run python -m pubgrade_sidecar.app
```

Without `KUBECONFIG`, it refuses to start; to work against a test cluster, set
`KUBECONFIG` to its kubeconfig and `NAMESPACE` to the namespace of the
Deployments, which isn't taken from the kubeconfig's context (see
[Running outside a cluster](deployment.md#running-outside-a-cluster)).

The unit tests need neither a cluster nor a Kubernetes configuration (they set
`KUBECONFIG` to an empty one, so they never load yours), and fail below 100%
coverage. The chart tests in `tests/chart` run if Helm is installed. The test
of the availability check against a real registry runs if `OCI_REGISTRY` names
one that serves HTTP, as in CI:

```bash
docker run --detach --rm --name registry --publish 5000:5000 registry:2
OCI_REGISTRY=localhost:5000 uv run pytest tests/unit/test_registry.py
docker stop registry
```

It checks anonymous access only; token and Basic authentication are tested
with mocked responses.

After changing dependencies in `pyproject.toml`, update the lock with `uv lock`;
CI fails if it doesn't match.

The integration test runs the sidecar on a real, throw-away cluster: it builds
the image, starts k3s in a Docker container, installs the chart into two
namespaces and checks that notifications roll the target Deployments out to
the new tag and that the status reports it, with the chart's minimal Role, and
in one namespace under an arbitrary user ID with group 0, as on OpenShift, and
with `allowedTags`, which refuses tags unlike the new one. With
`patchReleasesOnly`, it checks that patch releases of the running minor version
roll out, also after an upgrade to the next one, and that others don't. It
also runs the check of deployed instances (`tests/check_deployment.sh`, see
[Deployment](deployment.md#checking-a-deployed-sidecar)) against one of the
sidecars, over a port forward, without its HTTPS checks, which need a host
with a certificate. It takes about five minutes and needs bash 4.4 or newer,
Docker (privileged containers), kubectl, Helm, curl, jq and access to Docker
Hub. At the end, it removes the cluster, with its volumes, and the image it
built; kubectl and Helm use a kubeconfig of their own, so other clusters aren't
touched:

```bash
tests/integration/k3s.sh
```

`K3S_IMAGE` sets the k3s image, and `API_PORT` and `FORWARD_PORT` the local
ports (16443, and 18080 and 18081). `KEEP=1` keeps the cluster and the image
for debugging; remove them afterwards with
`docker rm -f -v pubgrade-sidecar-integration` and
`docker rmi pubgrade-sidecar:integration`.

Linters (ruff), type checks (mypy) and the secret scan (gitleaks) run with
[pre-commit](https://pre-commit.com/), on every commit once installed, and in
CI:

```bash
uv run pre-commit install
uv run pre-commit run --all-files
```

The mypy hook runs the mypy of the environment, so activate it
(`source .venv/bin/activate`) before committing.

Dependabot proposes updates of the locked dependencies, the actions, the image
of uv and the hooks. FOCA, and with it connexion and the base image, is updated
by hand: the tag and digest of the base image in the `Dockerfile` (its FOCA and
Python versions), `foca` in `pyproject.toml` and the lock (`uv lock`) together,
following FOCA's migration guides. The unit tests
(`tests/unit/test_image.py`) fail if the base image's FOCA isn't the locked
one, or its Python isn't the one `pyproject.toml` requires.

The documentation is built with [MkDocs](https://www.mkdocs.org/) and
[Material for MkDocs](https://squidfunk.github.io/mkdocs-material/) from
`docs/` (`mkdocs.yml`), with the dependency group `docs` of the lock; the code
reference comes from the docstrings. It is published as the Sidecar section
of [Pubgrade's documentation](https://pubgrade.readthedocs.io/en/latest/sidecar/),
whose build pulls in `docs/` from this repository; this repository publishes
nothing itself. So keep the pages self-contained: link to other pages of
`docs/` with relative links, to files of the repository with absolute links
(on GitHub), and don't rely on the navigation of the site. The README only
points to the documentation. Serve it locally while editing, or build it as
CI does, which fails on warnings, e.g., broken links:

```bash
uv run --group docs mkdocs serve
uv run --group docs mkdocs build --strict
```

## Versioning and releases

The app and its chart are released together, with one version: the tag
`vX.Y.Z` (or `vX.Y.ZaN`, `vX.Y.ZbN` and `vX.Y.ZrcN` for pre-releases), the
version in `pyproject.toml`, the chart's `appVersion` (the default image
tag) and `version` (the SemVer form, e.g., `1.2.3-rc1` for `1.2.3rc1`), and
the version in `CITATION.cff`. Until 1.0.0, all releases are GitHub
pre-releases.

The first release is 0.2.0, the chart's `version` from before the release
workflow: its release-prep pull request moved the app from 0.1.0 to it.

1. Release-prep pull request to `dev`: set the version in `pyproject.toml`,
   `deployment/Chart.yaml` (`version` and `appVersion`) and `CITATION.cff`
   (`python scripts/citation.py set <version>`, which also sets the release
   date), run `uv lock`, and add the curated release notes
   `docs/releases/<version>.md` (see below), also to the `nav` of
   `mkdocs.yml`, newest first, in the section "Releases" before
   "Code reference" (the first notes add it):

   ```yaml
   - Releases:
       - "0.3.0": releases/0.3.0.md
   ```
2. Once CI has passed for its commit on `dev`, run the release workflow's
   checks that need no tag (a failure there needs a new version):

   ```bash
   python scripts/check_versions.py <version> <chart version>
   python scripts/citation.py check <version>
   ! grep -nE 'TODO|FIXME' docs/releases/<version>.md
   python scripts/release_notes.py check docs/releases/<version>.md
   gh release view v<version>  # must not find a release (delete a draft)
   ```

   Then bring that commit to `main`. If CI ran some days ago, re-run it
   before you tag: a fix published since then for a vulnerability in the
   image fails the release's scan, and then needs a new version.
3. Tag it on `main` with a signed, annotated tag and push the tag:
   `git tag -s v<version> -m v<version>`, then
   `git push origin v<version>`.

The release workflow (`.github/workflows/release.yml`) checks the tag and the
commit with the organization's shared action
[`check-release`](https://github.com/elixir-cloud-aai/.github/tree/main/actions/check-release):
the tag is a release version, annotated, with a signature that GitHub
verified; the commit is on `main`, CI passed for a push of it to `dev`, and
its `CITATION.cff` has the release version and a date that is not in the
future. It also checks that the other versions above match the tag
(`scripts/check_versions.py`) and the curated notes (see below), and, with the
shared action
[`publish-release`](https://github.com/elixir-cloud-aai/.github/tree/main/actions/publish-release)
(`check-only`), that no published release of the tag exists. Its jobs then

1. package the chart, with the image of the release as default ("Prepare
   release");
2. push the image by digest, untagged ("Push release image"), and scan it
   ("Scan release image");
3. check that the image tag `X.Y.Z` doesn't exist or points to this digest
   already, attest and sign the image and the chart, and tag the image `X.Y.Z`
   (and `latest` if it is the highest stable release;
   `scripts/release_version.py`) ("Release image");
4. create the GitHub release with `publish-release`, with the chart and its
   Sigstore bundle attached ("Publish release"). That job can write releases,
   but has no secrets and no signing identity.

"Push release image" and "Release image" each need approval in the environment
`release`, which holds the Docker Hub secrets `DOCKERHUB_LOGIN` and
`DOCKERHUB_TOKEN`. In forks, the workflow fails before it builds anything
unless the repository variable `DOCKERHUB_ORG` names their own Docker Hub
organization: set it before pushing a test tag. Its repository
`pubgrade-sidecar` must be public, as the scan and the check of the image tag
read it without credentials.

If a job fails, re-run only the failed jobs: that reuses the digest already
pushed and the packaged chart. Re-running all jobs builds a new digest, so it
fails in "Release image", before anything is attested, signed or tagged, once
the image tag `X.Y.Z` exists, and already in "Prepare release" once the GitHub
release is published: a released image never changes. If re-running the failed
jobs can't finish the release, release a new patch version. Re-runs use the
workflow of the tagged commit: never re-run all jobs of 0.3.1 and older
releases, whose workflow moves the image tags to the new digest.

"Publish release" creates the release as a draft, uploads the assets and
publishes it last, as the assets of immutable releases can't be changed. If
that fails, it deletes the draft; if a draft is left all the same, the job
fails when it is re-run: delete the draft, then re-run the job. A published
release is never changed: the job then passes only if the release has the same
curated notes, title and flags, and the same chart and signature. Don't re-run "Release image" once the
release is published: it signs the chart anew, and "Publish release" then
fails, as the published signature differs (the release itself is fine).

Release notes follow the format agreed for all repositories of the
organization:

1. An intro paragraph saying what the release brings, with a link to the
   upgrade or migration guide if there is one.
2. Grouped sections, empty ones left out, in this order: `## Breaking
   changes`, `## Features`, `## Security`, `## Fixes`, `## Documentation`,
   `## Maintenance`. Each bullet ends with its issue and pull request
   numbers, e.g., `(#12, #34)`.
3. `## Commits`: GitHub's generated notes, verbatim (including "New
   Contributors"), without their `## What's Changed` header.
4. Last, GitHub's generated `**Full Changelog**: ...` line.

The curated notes in `docs/releases/<version>.md` hold parts 1 and 2, without
a title (the release's title is its tag), and are required; `publish-release`
adds parts 3 and 4 from GitHub's generated notes, for the changes since the
previous published release. The release body doesn't change with the docs, so
the notes link with full URLs to the release's files, docs included
(`https://github.com/elixir-cloud-aai/Pubgrade-Sidecar/blob/v<version>/docs/...`),
never to versions that move (`latest`, `dev`), and never with relative links or
links within the page (`#...`), which `publish-release` rejects. They don't
link the docs on Read the Docs: those are a section of Pubgrade's, versioned by
Pubgrade's releases, which show the Sidecar commit that Pubgrade's submodule
pins, so a version of them with the Sidecar's version may not exist or may show
another one. The notes must be a regular file (not a symbolic link). The
release workflow fails if the notes are missing, contain `TODO` or `FIXME`, or
aren't in this format (`scripts/release_notes.py check`); the unit tests check
all notes in `docs/releases/` too. `publish-release` checks the notes again,
but only once the tag is pushed, so the script must reject all that the action
rejects. When the pin of the action moves, a test fails until you have compared
the action's pattern for relative links with `SHARED_RELATIVE` in the script
and set `SHARED_VERSION`.

Every job reads the notes of the tagged commit, which can't change, so the
notes must be right before the tag (the checks above). To fix the notes of a
published release, edit them by hand (they stay editable), and make the same
change in `docs/releases/<version>.md` on `dev`, for the docs. Don't re-run
"Publish release" then: it fails, as the notes differ.

The images are scanned for known vulnerabilities with Trivy: in CI, in the
release workflow before the image is signed and tagged, and weekly for
`latest` (`.github/workflows/scan.yml`). All three fail on critical and high
vulnerabilities that have a fix; accept a finding only with a reason and an
expiry date, in `.trivyignore.yaml`.

The scripts in `scripts/` use only the standard library and are tested in
`tests/unit/`, with the app's coverage. `tests/unit/test_workflows.py` tests
the release workflow: its permissions and the order of its jobs and steps, and
the scripts of the steps that guard a release, with stand-ins for `docker` and
`cosign`. The checks of the tag and the commit, and the GitHub release, are the
shared actions': change them in
[elixir-cloud-aai/.github](https://github.com/elixir-cloud-aai/.github), whose
releases reach this repository as Dependabot updates of the pins.
