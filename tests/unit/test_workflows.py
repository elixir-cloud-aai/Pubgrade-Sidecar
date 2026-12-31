"""Tests for the release workflow (`.github/workflows/release.yml`).

The wiring of its jobs and steps is checked in the file; the scripts of the
steps that guard a release run with stand-ins (e.g., for `docker`), with the options
of GitHub's default shell for steps without `shell:` (`bash -e`, no
`pipefail`). They need `bash`, `jq` and GNU `sha256sum`, as on the GitHub
runners.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
# A chart file name as the release workflow packages it
CHART = "pubgrade-sidecar-1.2.3.tgz"
IMAGE = "docker.io/elixircloud/pubgrade-sidecar"
# The digest of a release run's image, and another one
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
# Name of the step that decides `latest`
LATEST_STEP = "Check whether this is the highest release"


def _load(name: str) -> dict[str, Any]:
    """Load a workflow.

    Args:
        name: File name of the workflow.

    Returns:
        The workflow.
    """
    workflow: dict[str, Any] = yaml.safe_load(
        (WORKFLOWS / name).read_text(encoding="utf-8")
    )
    return workflow


def _steps(job_id: str) -> dict[str, dict[str, Any]]:
    """Get the steps of a job of the release workflow by name.

    Args:
        job_id: ID of the job.

    Returns:
        The steps of the job, by name (which are unique), in their order.
    """
    steps = _load("release.yml")["jobs"][job_id]["steps"]
    named = {step["name"]: step for step in steps}
    assert len(named) == len(steps)
    return named


def _shared_action(uses: str, name: str) -> bool:
    """Check whether a step uses a shared action of `elixir-cloud-aai/.github`.

    Args:
        uses: The `uses` of the step.
        name: Name of the action, e.g., `check-release`.

    Returns:
        Whether `uses` is the action, pinned to a full commit SHA.
    """
    pattern = rf"elixir-cloud-aai/\.github/actions/{re.escape(name)}@[0-9a-f]{{40}}"
    return re.fullmatch(pattern, uses) is not None


def _run(
    step: dict[str, Any], cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run the script of a step.

    Args:
        step: The step.
        cwd: Working directory; its `bin/`, if any, comes first in `PATH`.
        env: Environment variables of the step.

    Returns:
        The finished process.
    """
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", step["run"]],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={
            **os.environ,
            "PATH": f"{cwd / 'bin'}{os.pathsep}{os.environ['PATH']}",
            **env,
        },
        check=False,
    )


def test_job_permissions() -> None:
    """Every job of the release has the least permissions, and only one signs.

    `release-image` has the signing identity and the Docker Hub credentials,
    but can't write to the repository; `publish` creates the GitHub release,
    without environment (and so without secrets) or signing identity.
    """
    workflow = _load("release.yml")
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert {job_id: job["permissions"] for job_id, job in jobs.items()} == {
        "prepare": {"contents": "read", "actions": "read"},
        "push": {"contents": "read"},
        "scan": {"contents": "read"},
        "release-image": {
            "contents": "read",
            "id-token": "write",
            "attestations": "write",
        },
        "publish": {"contents": "write"},
    }
    environments = {
        job_id: job["environment"]
        for job_id, job in jobs.items()
        if "environment" in job
    }
    assert set(environments) == {"push", "release-image"}
    assert environments["push"] == environments["release-image"]["name"] == "release"
    for job_id, job in jobs.items():
        if job_id not in environments:
            assert "secrets." not in yaml.safe_dump(job), job_id


def test_trigger() -> None:
    """Only version tags start a release, one run per tag, never canceled."""
    workflow = _load("release.yml")
    # YAML 1.1 reads the key `on` as a boolean
    assert workflow[True] == {"push": {"tags": ["v*"]}}  # type: ignore[index]
    assert workflow["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.ref }}",
        "cancel-in-progress": False,
    }


def test_nothing_skipped() -> None:
    """No job or step has a condition, may fail or changes the shell.

    `always()` or `continue-on-error` would sign, tag or release an image
    whose scan failed, or skip a check. The default shell stops at the first
    command that fails (`bash -e`).
    """
    skips = {"if", "continue-on-error"}
    workflow = _load("release.yml")
    assert "defaults" not in workflow
    for job_id, job in workflow["jobs"].items():
        assert not (skips | {"defaults"}) & set(job), job_id
        for step in job["steps"]:
            assert not (skips | {"shell"}) & set(step), (job_id, step["name"])


def test_prepare_outputs() -> None:
    """The later jobs get the checked version and commit, and the chart."""
    assert _load("release.yml")["jobs"]["prepare"]["outputs"] == {
        "version": "${{ steps.version.outputs.version }}",
        "prerelease": "${{ steps.version.outputs.prerelease }}",
        "sha": "${{ steps.release.outputs.sha }}",
        "chart_file": "${{ steps.chart.outputs.file }}",
        "chart_sha256": "${{ steps.chart.outputs.sha256 }}",
    }


def test_versions_checked() -> None:
    """A release fails if the app or the chart has another version."""
    assert _steps("prepare")["Check app and chart versions"]["run"] == (
        'python scripts/check_versions.py "${VERSION}" "${CHART_VERSION}"'
    )


def test_job_order() -> None:
    """The image is tagged after the scan, and the release created last."""
    jobs = _load("release.yml")["jobs"]
    assert {job_id: job.get("needs", []) for job_id, job in jobs.items()} == {
        "prepare": [],
        "push": "prepare",
        "scan": ["prepare", "push"],
        "release-image": ["prepare", "push", "scan"],
        "publish": ["prepare", "release-image"],
    }
    assert jobs["publish"]["concurrency"] == {
        "group": "${{ github.workflow }}-publish-release",
        "cancel-in-progress": False,
    }


def test_pushed_digest_scanned() -> None:
    """The image is pushed untagged, and exactly its digest is scanned.

    Findings fail the release.
    """
    jobs = _load("release.yml")["jobs"]
    assert jobs["push"]["outputs"] == {"digest": "${{ steps.push.outputs.digest }}"}
    (build,) = (
        step
        for step in jobs["push"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    )
    assert build["id"] == "push"
    assert "tags" not in build["with"]
    assert build["with"]["outputs"] == (
        "type=image,name=${{ env.IMAGE_NAME }},"
        "push-by-digest=true,name-canonical=true,push=true"
    )
    assert build["with"]["sbom"] is True
    assert build["with"]["provenance"] == "mode=max"
    scan = _steps("scan")["Scan image"]
    assert _shared_action(scan["uses"], "scan-image")
    assert scan["with"] == {
        "image": "${{ env.IMAGE_NAME }}@${{ needs.push.outputs.digest }}",
        "category": "release",
        "upload": "false",
        "fail": "true",
    }


@pytest.mark.parametrize(
    ("digest", "passes"),
    [
        (DIGEST, True),
        ("", False),
        ("latest", False),
        (DIGEST.upper(), False),
        (f"{DIGEST}0", False),
    ],
)
@pytest.mark.parametrize("job_id", ["scan", "release-image"])
def test_digest_check_runs(
    tmp_path: Path, job_id: str, digest: str, passes: bool
) -> None:
    """The scan and the release take only a complete digest.

    Args:
        tmp_path: Working directory of the step.
        job_id: ID of the job.
        digest: Digest output by `push`.
        passes: Whether the check passes.
    """
    result = _run(_steps(job_id)["Check image digest"], tmp_path, {"DIGEST": digest})
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


def test_shared_actions_pinned() -> None:
    """The shared actions of `elixir-cloud-aai/.github` are pinned alike.

    All pins name the same full commit SHA and, in a comment, its release, so
    that Dependabot bumps them together.
    """
    pin = re.compile(
        r"uses: elixir-cloud-aai/\.github/actions/[a-z-]+"
        r"@([0-9a-f]{40}) # (v\d+\.\d+\.\d+)$"
    )
    pins: set[tuple[str, str]] = set()
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "uses: elixir-cloud-aai/.github/" in line:
                match = pin.search(line)
                assert match, (path.name, line.strip())
                pins.add((match[1], match[2]))
    assert len(pins) == 1, pins


def test_tag_checked_first() -> None:
    """The release tag is checked before any script of the tagged commit runs.

    `check-release` reads the tag, the commit and `CITATION.cff` from the
    GitHub API; the scripts of the commit that run later get no token.
    """
    steps = _steps("prepare")
    assert list(steps)[:4] == [
        "Check image namespace",
        "Check out repository",
        # Reads no file of the commit
        "Set up Python",
        "Check release tag and commit",
    ]
    assert set(steps["Set up Python"]["with"]) == {"python-version"}
    check = steps["Check release tag and commit"]
    assert _shared_action(check["uses"], "check-release")
    # The defaults: the tag and commit of the run, `main`, CI of `dev`, and
    # `CITATION.cff`
    assert not {"with", "if"} & set(check)
    jobs = _load("release.yml")["jobs"]
    assert jobs["prepare"]["outputs"]["sha"] == "${{ steps.release.outputs.sha }}"
    assert check["id"] == "release"
    for name, step in steps.items():
        if "run" in step:
            assert "github.token" not in yaml.safe_dump(step), name
    # The versions that `check-release` doesn't know
    assert "scripts/check_versions.py" in steps["Check app and chart versions"]["run"]
    # All later jobs use the checked commit
    for job_id in ("push", "scan", "release-image", "publish"):
        checkout = _steps(job_id)["Check out repository"]
        assert checkout["with"]["ref"] == "${{ needs.prepare.outputs.sha }}", job_id


def test_notes_checked_first() -> None:
    """The notes and the repository are checked before anything is built.

    The repository's own check comes first, as it rejects symbolic links,
    which the shared action would follow, next to its token. `publish` passes
    the inputs that `prepare` checked.
    """
    steps = _steps("prepare")
    names = list(steps)
    shared = steps["Check release notes and repository"]
    assert _shared_action(shared["uses"], "publish-release")
    assert shared["with"] == {
        "notes": "docs/releases/${{ steps.version.outputs.version }}.md",
        "commit": "${{ steps.release.outputs.sha }}",
        "prerelease": "${{ steps.version.outputs.prerelease }}",
        "check-only": "true",
    }
    assert (
        names.index("Check release notes")
        < names.index("Check release notes and repository")
        < names.index("Package chart")
    )
    assert "if" not in steps["Check release notes"]
    assert "if" not in shared
    create = _steps("publish")["Create release"]
    assert _shared_action(create["uses"], "publish-release")
    assert create["with"] == {
        "notes": "docs/releases/${{ needs.prepare.outputs.version }}.md",
        "commit": "${{ needs.prepare.outputs.sha }}",
        "prerelease": "${{ needs.prepare.outputs.prerelease }}",
        "assets": "dist/${{ needs.prepare.outputs.chart_file }}\n"
        "dist/${{ needs.prepare.outputs.chart_file }}.sigstore.json\n",
    }


@pytest.mark.parametrize(
    ("notes", "message"),
    [
        pytest.param("Intro.\n\n## Fixes\n\n- A fix (#1, #2)\n", None, id="good"),
        pytest.param(None, "docs/releases/1.2.3.md is missing", id="missing"),
        pytest.param("Intro. TODO\n", "contains TODO or FIXME", id="todo"),
        pytest.param("Intro. FIXME\n", "contains TODO or FIXME", id="fixme"),
        pytest.param("## Fixes\n\n- A fix (#1, #2)\n", "No intro", id="no-intro"),
        pytest.param(
            "See [docs](https://pubgrade.readthedocs.io/en/latest/).\n",
            "::error",
            id="moving-link",
        ),
    ],
)
def test_notes_check_runs(
    tmp_path: Path, notes: str | None, message: str | None
) -> None:
    """The notes check fails for missing, unfinished or malformed notes.

    Args:
        tmp_path: Working directory of the step.
        notes: Curated notes of the release, if any.
        message: Part of the error, or `None` if the check passes.
    """
    releases = tmp_path / "docs" / "releases"
    releases.mkdir(parents=True)
    if notes is not None:
        (releases / "1.2.3.md").write_text(notes, encoding="utf-8")
    result = _run_notes_check(tmp_path)
    output = result.stdout + result.stderr
    assert (result.returncode == 0) == (message is None), output
    assert message is None or message in output


@pytest.mark.parametrize("link", ["file", "directory", "dangling"])
def test_notes_check_rejects_links(tmp_path: Path, link: str) -> None:
    """Notes behind a symbolic link are rejected, also if they are valid.

    Args:
        tmp_path: Working directory of the step.
        link: What is a link: the notes (to a file, or `dangling`), or the
            directory `docs/releases`.
    """
    target = tmp_path / "elsewhere"
    target.mkdir()
    if link != "dangling":
        (target / "1.2.3.md").write_text("Intro.\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    releases = tmp_path / "docs" / "releases"
    if link == "directory":
        releases.symlink_to(target)
    else:
        releases.mkdir()
        (releases / "1.2.3.md").symlink_to(target / "1.2.3.md")
    result = _run_notes_check(tmp_path)
    assert result.returncode != 0
    assert "not a symbolic link" in result.stdout


def _run_notes_check(cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run the notes check of `prepare` for version 1.2.3.

    Args:
        cwd: Working directory, which gets the script and `python`.

    Returns:
        The finished process.
    """
    (cwd / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "release_notes.py", cwd / "scripts")
    (cwd / "bin").mkdir()
    (cwd / "bin" / "python").symlink_to(sys.executable)
    return _run(_steps("prepare")["Check release notes"], cwd, {"VERSION": "1.2.3"})


@pytest.mark.parametrize(
    ("upstream", "org", "passes"),
    [
        pytest.param("true", "", True, id="upstream"),
        pytest.param("true", "elixircloud", True, id="upstream-org"),
        pytest.param("false", "", False, id="fork-default"),
        pytest.param("false", "elixircloud", False, id="fork-upstream-org"),
        pytest.param("false", "someone", True, id="fork-own-org"),
    ],
)
def test_namespace_check_runs(
    tmp_path: Path, upstream: str, org: str, passes: bool
) -> None:
    """Releases of forks publish only to the fork's Docker Hub organization.

    Args:
        tmp_path: Working directory of the step.
        upstream: Whether the run is upstream's (`true` or `false`).
        org: Value of `DOCKERHUB_ORG` (empty if unset).
        passes: Whether the check passes.
    """
    step = _steps("prepare")["Check image namespace"]
    assert step["env"] == {
        "UPSTREAM": "${{ github.repository_owner == 'elixir-cloud-aai' }}",
        "DOCKERHUB_ORG": "${{ vars.DOCKERHUB_ORG }}",
    }
    result = _run(step, tmp_path, {"UPSTREAM": upstream, "DOCKERHUB_ORG": org})
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    assert passes or "::error::" in result.stdout


def test_image_checked_before_release() -> None:
    """`release-image` checks everything before it attests, signs or tags.

    The image and the chart are attested and signed before the image is
    tagged, so that a failure leaves no tag behind.
    """
    steps = _steps("release-image")
    order = [
        "Check image digest",
        "Check chart",
        "Check the version tag",
        "Log in to Docker Hub",
        "Attest build provenance",
        "Sign image",
        "Attest chart provenance",
        "Sign chart",
        "Upload chart signature",
        LATEST_STEP,
        "Tag image",
    ]
    assert [name for name in steps if name in order] == order
    assert list(steps)[-1] == "Tag image"
    for name, step in steps.items():
        assert not {"if", "continue-on-error"} & set(step), name
    job = _load("release.yml")["jobs"]["release-image"]
    assert job["env"] == {
        "VERSION": "${{ needs.prepare.outputs.version }}",
        "DIGEST": "${{ needs.push.outputs.digest }}",
    }
    attest = steps["Attest build provenance"]["with"]
    assert attest["subject-name"] == "${{ env.IMAGE_NAME }}"
    assert attest["subject-digest"] == "${{ env.DIGEST }}"
    assert steps["Sign image"]["run"] == ('cosign sign --yes "${IMAGE_NAME}@${DIGEST}"')
    chart = "dist/${{ needs.prepare.outputs.chart_file }}"
    assert steps["Attest chart provenance"]["with"]["subject-path"] == chart
    assert steps["Sign chart"]["env"]["CHART"] == chart
    assert steps[LATEST_STEP]["id"] == "latest"
    assert steps["Tag image"]["env"] == {"LATEST": "${{ steps.latest.outputs.latest }}"}


@pytest.mark.parametrize(
    ("content", "extra", "file", "sha256", "passes"),
    [
        pytest.param(b"chart", None, CHART, None, True, id="good"),
        pytest.param(b"other", None, CHART, None, False, id="tampered"),
        pytest.param(b"chart", "zzz", CHART, None, False, id="extra"),
        pytest.param(b"chart", ".hidden", CHART, None, False, id="hidden"),
        pytest.param(None, None, CHART, None, False, id="empty"),
        pytest.param(
            None, "pubgrade-sidecar-9.9.9.tgz", CHART, None, False, id="renamed"
        ),
        pytest.param(b"chart", None, "../x.tgz", None, False, id="bad-name"),
        pytest.param(b"chart", None, CHART, "", False, id="no-checksum"),
    ],
)
def test_chart_check_runs(
    tmp_path: Path,
    content: bytes | None,
    extra: str | None,
    file: str,
    sha256: str | None,
    passes: bool,
) -> None:
    """The check of `release-image` passes only for the chart of `prepare`.

    Args:
        tmp_path: Working directory of the step.
        content: Content of the downloaded chart, if there is one.
        extra: Another file in the artifact, if any.
        file: Chart file name output by `prepare`.
        sha256: Checksum output by `prepare` (the packaged chart's if None).
        passes: Whether the check passes.
    """
    dist = tmp_path / "dist"
    dist.mkdir()
    if content is not None:
        (dist / CHART).write_bytes(content)
    if extra:
        (dist / extra).write_bytes(b"chart")
    checksum = hashlib.sha256(b"chart").hexdigest() if sha256 is None else sha256
    step = _steps("release-image")["Check chart"]
    assert step["env"] == {
        "FILE": "${{ needs.prepare.outputs.chart_file }}",
        "SHA256": "${{ needs.prepare.outputs.chart_sha256 }}",
    }
    result = _run(step, tmp_path, {"FILE": file, "SHA256": checksum})
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("chart", "bundle", "extra", "bundle_sha256", "passes"),
    [
        pytest.param(b"chart", b"bundle", None, None, True, id="good"),
        pytest.param(b"other", b"bundle", None, None, False, id="tampered-chart"),
        pytest.param(b"chart", b"other", None, None, False, id="tampered-bundle"),
        pytest.param(b"chart", None, None, None, False, id="no-bundle"),
        # As many files as expected, but another one than the bundle
        pytest.param(b"chart", None, f"{CHART}.x", None, False, id="other"),
        pytest.param(b"chart", b"bundle", "zzz", None, False, id="extra"),
        pytest.param(b"chart", b"bundle", None, "", False, id="no-checksum"),
    ],
)
def test_assets_check_runs(
    tmp_path: Path,
    chart: bytes,
    bundle: bytes | None,
    extra: str | None,
    bundle_sha256: str | None,
    passes: bool,
) -> None:
    """The check of `publish` passes only for the chart and its bundle.

    Args:
        tmp_path: Working directory of the step.
        chart: Content of the downloaded chart.
        bundle: Content of the downloaded Sigstore bundle, if there is one.
        extra: Another file in `dist/`, if any.
        bundle_sha256: Checksum output by `release-image` (the signed
            bundle's if None).
        passes: Whether the check passes.
    """
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / CHART).write_bytes(chart)
    if bundle is not None:
        (dist / f"{CHART}.sigstore.json").write_bytes(bundle)
    if extra:
        (dist / extra).write_bytes(b"extra")
    checksum = hashlib.sha256(b"bundle").hexdigest()
    steps = _steps("publish")
    names = list(steps)
    assert names.index("Download chart signature") < names.index("Check chart")
    assert names[-2:] == ["Check chart", "Create release"]
    step = steps["Check chart"]
    assert step["env"] == {
        "FILE": "${{ needs.prepare.outputs.chart_file }}",
        "SHA256": "${{ needs.prepare.outputs.chart_sha256 }}",
        "BUNDLE_SHA256": "${{ needs.release-image.outputs.chart_bundle_sha256 }}",
    }
    result = _run(
        step,
        tmp_path,
        {
            "FILE": CHART,
            "SHA256": hashlib.sha256(b"chart").hexdigest(),
            "BUNDLE_SHA256": checksum if bundle_sha256 is None else bundle_sha256,
        },
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


def test_chart_signature_recorded(tmp_path: Path) -> None:
    """`release-image` records the checksum of the bundle that it uploads.

    Args:
        tmp_path: Working directory of the step.
    """
    jobs = _load("release.yml")["jobs"]
    assert jobs["release-image"]["outputs"] == {
        "chart_bundle_sha256": "${{ steps.sign-chart.outputs.sha256 }}"
    }
    steps = _steps("release-image")
    assert steps["Sign chart"]["id"] == "sign-chart"
    assert steps["Upload chart signature"]["with"] == {
        "name": "chart-signature",
        "path": "dist/${{ needs.prepare.outputs.chart_file }}.sigstore.json",
        "if-no-files-found": "error",
        "overwrite": True,
    }
    (tmp_path / "dist").mkdir()
    (tmp_path / "bin").mkdir()
    cosign = tmp_path / "bin" / "cosign"
    cosign.write_text(
        "#!/usr/bin/env bash\n"
        '[[ "$1 $2 $3" == "sign-blob --yes --bundle" ]] || exit 2\n'
        '[[ "$#" -eq 5 && "$5" == "${CHART}" ]] || exit 3\n'
        'printf bundle > "$4"\n'
    )
    cosign.chmod(0o755)
    output = tmp_path / "output"
    result = _run(
        steps["Sign chart"],
        tmp_path,
        {"CHART": f"dist/{CHART}", "GITHUB_OUTPUT": str(output)},
    )
    assert result.returncode == 0, result.stderr
    checksum = hashlib.sha256(b"bundle").hexdigest()
    assert output.read_text(encoding="utf-8") == f"sha256={checksum}\n"


def _docker(cwd: Path, tags: dict[str, str]) -> dict[str, str]:
    """Put a stand-in for `docker` into `bin/`, with a registry of tags.

    `buildx imagetools inspect` answers with the digest of a tag, "not found"
    or, for the digest `error` or `unrelated`, another failure, and for
    `empty`, nothing; `create` sets a tag. Each call is logged to `calls`.

    Args:
        cwd: Working directory of the step.
        tags: Digests of the tags that exist, by full image name with tag.

    Returns:
        The environment variables of `release-image`.
    """
    assert shutil.which("jq")
    (cwd / "bin").mkdir()
    (cwd / "registry.json").write_text(json.dumps(tags))
    stub = cwd / "bin" / "docker"
    stub.write_text(
        f"""#!{sys.executable}
import json, pathlib, sys
root = pathlib.Path({str(cwd)!r})
args = sys.argv[1:]
with (root / "calls").open("a") as calls:
    calls.write(" ".join(args) + "\\n")
registry = json.loads((root / "registry.json").read_text())
if args[:3] == ["buildx", "imagetools", "inspect"]:
    assert args[4:] == ["--format", "{{{{ json .Manifest }}}}"], args
    digest = registry.get(args[3])
    if digest is None:
        sys.exit(f"ERROR: {{args[3]}}: not found")
    if digest == "error":
        sys.exit("ERROR: toomanyrequests: rate limit")
    if digest == "unrelated":
        sys.exit("ERROR: x509: certificate not found")
    # Warnings on standard error are no part of the answer
    print("WARNING: x", file=sys.stderr)
    if digest != "empty":
        print(json.dumps({{"digest": digest}}))
elif args[:4] == ["buildx", "imagetools", "create", "--tag"]:
    registry[args[4]] = args[5].split("@")[1]
    (root / "registry.json").write_text(json.dumps(registry))
else:
    sys.exit(f"unexpected: {{args}}")
"""
    )
    stub.chmod(0o755)
    return {
        "IMAGE_NAME": IMAGE,
        "VERSION": "1.2.3",
        "DIGEST": DIGEST,
    }


@pytest.mark.parametrize(
    ("current", "message"),
    [
        pytest.param(None, None, id="untagged"),
        pytest.param("same", None, id="rerun-failed-jobs"),
        pytest.param(OTHER_DIGEST, "release a new patch version", id="new-digest"),
        pytest.param("error", "rate limit", id="registry-error"),
        pytest.param("unrelated", "x509", id="unrelated-not-found"),
        pytest.param("empty", "No digest", id="empty-answer"),
        pytest.param("null", "No digest", id="no-digest"),
    ],
)
def test_version_tag_check_runs(
    tmp_path: Path, current: str | None, message: str | None
) -> None:
    """The check of the version tag fails if it has another digest.

    So a re-run of all jobs, which builds a new image, never moves the tag of
    a released version.

    Args:
        tmp_path: Working directory of the step.
        current: Digest of the version tag (`same`: that of the run), if it
            exists, or what the registry answers instead (see `_docker`).
        message: Part of the error, or `None` if the check passes.
    """
    digest = DIGEST if current == "same" else current
    env = _docker(tmp_path, {f"{IMAGE}:1.2.3": digest} if digest else {})
    result = _run(_steps("release-image")["Check the version tag"], tmp_path, env)
    output = result.stdout + result.stderr
    assert (result.returncode == 0) == (message is None), output
    # Reads the version tag, and changes nothing
    (call,) = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert call.startswith(f"buildx imagetools inspect {IMAGE}:1.2.3 ")
    if message is not None:
        assert "::error::" in result.stdout
        assert message in result.stdout


def _git(cwd: Path, *args: str) -> None:
    """Run git, without the user's configuration.

    Args:
        cwd: Working directory.
        *args: Arguments.
    """
    git = shutil.which("git")
    assert git
    config = {"user.name": "t", "user.email": "t@example.org"}
    options = [arg for item in config.items() for arg in ("-c", "=".join(item))]
    subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [git, *options, *args],
        cwd=cwd,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    ("newer", "latest"),
    [
        pytest.param(None, "true", id="highest"),
        # Released since this run checked out the repository
        pytest.param("main", "false", id="newer-on-main"),
        pytest.param("stray", "true", id="newer-elsewhere"),
    ],
)
def test_latest_check_runs(tmp_path: Path, newer: str | None, latest: str) -> None:
    """Only the highest release on `main` is `latest`, by freshly fetched tags.

    Args:
        tmp_path: Directory of the repositories.
        newer: Branch that gets a tag of a higher version, if any, after the
            repository was checked out.
        latest: Expected output.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "--quiet", "--initial-branch=main")
    _git(origin, "commit", "--quiet", "--allow-empty", "-m", "one")
    _git(origin, "tag", "v1.2.3")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "--quiet", str(origin), str(clone))
    if newer:
        _git(origin, "checkout", "--quiet", "-B", newer)
        _git(origin, "commit", "--quiet", "--allow-empty", "-m", "two")
        _git(origin, "tag", "v1.3.0")
    (clone / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "release_version.py", clone / "scripts")
    (clone / "bin").mkdir()
    (clone / "bin" / "python").symlink_to(sys.executable)
    step = _steps("release-image")[LATEST_STEP]
    assert step["env"] == {"TAG": "${{ github.ref_name }}"}
    output = tmp_path / "output"
    result = _run(step, clone, {"TAG": "v1.2.3", "GITHUB_OUTPUT": str(output)})
    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8") == f"latest={latest}\n"


def test_tag_image_checks_result(tmp_path: Path) -> None:
    """Tagging fails if a tag then points to another digest.

    Args:
        tmp_path: Working directory of the step.
    """
    env = _docker(tmp_path, {f"{IMAGE}:1.2.3": OTHER_DIGEST})
    # `create` that changes nothing
    stub = tmp_path / "bin" / "docker"
    text = stub.read_text(encoding="utf-8")
    broken = text.replace("    registry[args[4]] =", "    _ =")
    assert broken != text
    stub.write_text(broken, encoding="utf-8")
    result = _run(
        _steps("release-image")["Tag image"], tmp_path, {**env, "LATEST": "false"}
    )
    assert result.returncode != 0
    assert f"points to {OTHER_DIGEST}, expected" in result.stdout


@pytest.mark.parametrize("latest", ["true", "false"])
def test_tag_image_runs(tmp_path: Path, latest: str) -> None:
    """The image is tagged with the version, and `latest` if it is highest.

    Args:
        tmp_path: Working directory of the step.
        latest: Whether the release is the highest stable one.
    """
    env = _docker(tmp_path, {})
    result = _run(
        _steps("release-image")["Tag image"], tmp_path, {**env, "LATEST": latest}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    tags = ["1.2.3", "latest"] if latest == "true" else ["1.2.3"]
    assert json.loads((tmp_path / "registry.json").read_text()) == {
        f"{IMAGE}:{tag}": DIGEST for tag in tags
    }


def test_image_names() -> None:
    """The chart, the scan and the release name the same image.

    `IMAGE_REPOSITORY` is the default of the packaged chart, `IMAGE_NAME` what
    is pushed, scanned, signed and tagged.
    """
    env = _load("release.yml")["env"]
    assert env["IMAGE_REPOSITORY"] == (
        "${{ vars.DOCKERHUB_ORG || 'elixircloud' }}/pubgrade-sidecar"
    )
    assert env["IMAGE_NAME"] == f"docker.io/{env['IMAGE_REPOSITORY']}"
