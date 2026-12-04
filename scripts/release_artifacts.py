"""Build and check release artifacts without installing project dependencies."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Any, NoReturn


def fail(message: str) -> NoReturn:
    raise ValueError(message)


def run(command: list[str], cwd: Path) -> str:
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{command[0]} failed:\n{result.stdout}{result.stderr}")
    return result.stdout + result.stderr


def one_file(directory: Path, pattern: str) -> Path:
    matches = list(directory.glob(pattern))
    if len(matches) != 1:
        fail(f"Expected exactly one {pattern} in {directory}, found {len(matches)}")
    return matches[0]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def workflow_inventory(repository: Path, commit: str, path: str) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        fail("Workflow commit must be a full lowercase Git SHA")
    if path not in {".github/workflows/release-please.yml", ".github/workflows/argus.yml"}:
        fail("Unexpected workflow path")
    workflow = run(["git", "show", f"{commit}:{path}"], repository)
    references = re.findall(r"^\s*(?:-\s*)?uses:\s*([^\s#]+)", workflow, re.MULTILINE)
    if not references:
        fail("No action references found in workflow")
    return {
        "commit": commit,
        "path": path,
        "declared_actions": list(dict.fromkeys(reference.strip("'\"") for reference in references)),
    }


def build(source: Path, output: Path, workflow: dict[str, Any] | None = None) -> None:
    if output.exists() and any(output.iterdir()):
        fail(f"{output} is not empty; choose an empty output directory")
    distribution = output / "dist"
    distribution.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv")
    if uv is None:
        fail("uv is required")
    uv_version = run([uv, "--version"], source).strip()
    python = run([uv, "python", "find"], source).strip()
    python_version = run([python, "--version"], source).strip()
    build_log = run(
        [uv, "build", "--verbose", "--python", python, "--out-dir", str(distribution.resolve())],
        source,
    )
    if "Using bundled `uv_build` backend" not in build_log:
        fail("Build did not use the bundled uv_build backend; update build-input capture")
    run(
        [
            uv,
            "export",
            "--locked",
            "--no-default-groups",
            "--preview",
            "--format",
            "cyclonedx1.5",
            "--output-file",
            str((output / "sbom.cdx.json").resolve()),
        ],
        source,
    )
    record = {
        "description": "Observed build inputs, not a complete build environment inventory",
        "source": {
            "commit": run(["git", "rev-parse", "HEAD"], source).strip(),
            "dirty": bool(run(["git", "status", "--porcelain"], source).strip()),
        },
        "uv": {"version": uv_version, "sha256": digest(Path(uv).resolve())},
        "backend": {"name": "uv_build", "source": "bundled in uv"},
        "python": {"version": python_version, "role": "selected interpreter"},
        "workflow": workflow,
    }
    (output / "build-inputs.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    check(source, output)


def ci_inventory(repository: Path, commit: str, output: Path) -> None:
    packages = [
        {"name": distribution.metadata["Name"], "version": distribution.version}
        for distribution in importlib.metadata.distributions()
    ]
    record = {
        "description": "Declared workflow actions and Python packages installed before scanning",
        "workflow": workflow_inventory(repository, commit, ".github/workflows/argus.yml"),
        "source_commit": run(["git", "rev-parse", "HEAD"], repository).strip(),
        "python": run([sys.executable, "--version"], repository).strip(),
        "installed_python_packages": sorted(packages, key=lambda package: package["name"].lower()),
    }
    output.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def archive_files(path: Path) -> dict[str, bytes]:
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            names = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
            if len(names) != len(set(names)):
                fail(f"Duplicate paths in {path.name}")
            return {name: archive.read(name) for name in names}
    with tarfile.open(path, "r:gz") as archive:
        members = archive.getmembers()
        if any(not (entry.isfile() or entry.isdir()) for entry in members):
            fail(f"Unexpected non-file entry in {path.name}")
        files = [entry for entry in members if entry.isfile()]
        names = [entry.name for entry in files]
        if len(names) != len(set(names)):
            fail(f"Duplicate paths in {path.name}")
        result: dict[str, bytes] = {}
        for entry in files:
            stream = archive.extractfile(entry)
            if stream is None:
                fail(f"Cannot read {entry.name}")
            result[entry.name] = stream.read()
        return result


def metadata(contents: bytes, name: str, version: str) -> None:
    parsed = BytesParser(policy=policy.default).parsebytes(contents)
    if parsed.get("Name") != name or parsed.get("Version") != version:
        fail("Distribution metadata name/version does not match the project")
    if parsed.get_all("Requires-Dist"):
        fail("Distribution declares runtime dependencies; update the release SBOM checks")


def check(source: Path, output: Path) -> None:
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    name, version = project["name"], project["version"]
    if project.get("dependencies", []) or project.get("optional-dependencies", {}):
        fail("Project declares runtime dependencies; update the release SBOM checks")
    sbom = json.loads((output / "sbom.cdx.json").read_text(encoding="utf-8"))
    component = sbom["metadata"]["component"]
    if (
        sbom.get("bomFormat") != "CycloneDX"
        or component["name"] != name
        or component["version"] != version
        or sbom.get("components")
        or sbom["dependencies"] != [{"ref": component["bom-ref"]}]
    ):
        fail("SBOM does not describe the project with zero runtime dependencies")
    inputs = json.loads((output / "build-inputs.json").read_text(encoding="utf-8"))
    if inputs["backend"] != {"name": "uv_build", "source": "bundled in uv"}:
        fail("Build-input record does not identify the bundled uv_build backend")
    wheel = one_file(output / "dist", "*.whl")
    sdist = one_file(output / "dist", "*.tar.gz")
    source_files = {
        path.relative_to(source / "src").as_posix(): path.read_bytes()
        for path in (source / "src" / "keychain_cli").rglob("*.py")
    }
    if not source_files:
        fail("No project source files found")
    if any(
        part.lower() in {"vendor", "_vendor", "vendored"}
        for path in source_files
        for part in Path(path).parts
    ):
        fail("Possible vendored code in source; review and update the SBOM checks")

    wheel_files = archive_files(wheel)
    wheel_sources = {
        key: value for key, value in wheel_files.items() if key.startswith("keychain_cli/")
    }
    if wheel_sources != source_files:
        fail("Wheel package files differ from the checked source")
    wheel_metadata = [key for key in wheel_files if key.endswith(".dist-info/METADATA")]
    if len(wheel_metadata) != 1:
        fail("Expected one wheel METADATA file")
    prefix = wheel_metadata[0].removesuffix("METADATA")
    if any(not key.startswith(("keychain_cli/", prefix)) for key in wheel_files):
        fail("Wheel contains unexpected top-level files")
    if {key.removeprefix(prefix) for key in wheel_files if key.startswith(prefix)} - {
        "METADATA",
        "WHEEL",
        "RECORD",
        "entry_points.txt",
        "licenses/LICENSE",
    }:
        fail("Wheel contains unexpected distribution metadata files")
    metadata(wheel_files[wheel_metadata[0]], name, version)

    sdist_files = archive_files(sdist)
    roots = {key.split("/", 1)[0] for key in sdist_files}
    if len(roots) != 1:
        fail("Source distribution has multiple roots")
    root = roots.pop() + "/"
    relative = {key.removeprefix(root): value for key, value in sdist_files.items()}
    sdist_sources = {
        key.removeprefix("src/"): value for key, value in relative.items() if key.startswith("src/")
    }
    if sdist_sources != source_files:
        fail("Source distribution package files differ from the checked source")
    if (
        set(relative)
        - {f"src/{key}" for key in source_files}
        - {"PKG-INFO", "pyproject.toml", "pyproject.toml.orig", "LICENSE", "README.md"}
    ):
        fail("Source distribution contains unexpected files")
    sdist_project = tomllib.loads(relative["pyproject.toml"].decode())["project"]
    if (
        sdist_project["name"] != name
        or sdist_project["version"] != version
        or sdist_project.get("dependencies", [])
        or sdist_project.get("optional-dependencies", {})
    ):
        fail("Source distribution declares runtime dependencies")
    metadata(relative["PKG-INFO"], name, version)
    print(f"Checked {wheel.name}, {sdist.name}, and SBOM")


def pypi_check(source: Path, output: Path, require_all: bool) -> None:
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    url = f"https://pypi.org/pypi/{project['name']}/{project['version']}/json"
    paths = (one_file(output / "dist", "*.whl"), one_file(output / "dist", "*.tar.gz"))
    attempts = 13 if require_all else 1
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                release: dict[str, Any] = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            if not require_all:
                print("No files for this version on PyPI yet")
                return
            if attempt == attempts - 1:
                raise
            print("PyPI release metadata is not available yet; retrying", file=sys.stderr)
            time.sleep(5)
            continue

        published = {entry["filename"]: entry["digests"]["sha256"] for entry in release["urls"]}
        missing = []
        for path in paths:
            if path.name not in published:
                missing.append(path.name)
            elif published[path.name] != digest(path):
                fail(f"{path.name} on PyPI differs from the release artifact")
            else:
                print(f"PyPI hash matches {path.name}")
        if not missing or not require_all:
            return
        if attempt == attempts - 1:
            fail(f"{', '.join(missing)} missing from PyPI")
        print(f"PyPI files not available yet: {', '.join(missing)}; retrying", file=sys.stderr)
        time.sleep(5)


def ensure_draft(tag: str) -> None:
    repo = os.environ["GH_REPO"]
    token = os.environ["GH_TOKEN"]
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases/tags/{tag}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            release: dict[str, Any] = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        subprocess.run(
            [
                "gh",
                "release",
                "create",
                tag,
                "--draft",
                "--verify-tag",
                "--title",
                tag,
                "--notes",
                "Release artifacts and verification instructions.",
            ],
            check=True,
        )
        return
    if not release["draft"]:
        fail(f"Release {tag} is already published; its assets cannot be replaced")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["build", "check", "pypi-before", "pypi-after", "draft", "ci-inventory"]
    )
    parser.add_argument("--source", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=Path("build/release-check"))
    parser.add_argument("--tag")
    parser.add_argument("--workflow-repository", type=Path)
    parser.add_argument("--workflow-commit")
    args = parser.parse_args()
    if args.command == "build":
        if bool(args.workflow_repository) != bool(args.workflow_commit):
            parser.error("--workflow-repository and --workflow-commit must be supplied together")
        workflow = None
        if args.workflow_repository:
            workflow = workflow_inventory(
                args.workflow_repository,
                args.workflow_commit,
                ".github/workflows/release-please.yml",
            )
        build(args.source, args.output, workflow)
    elif args.command == "check":
        check(args.source, args.output)
    elif args.command == "draft":
        if not args.tag:
            parser.error("--tag is required for draft")
        ensure_draft(args.tag)
    elif args.command == "ci-inventory":
        if not args.workflow_repository or not args.workflow_commit:
            parser.error("ci-inventory requires --workflow-repository and --workflow-commit")
        ci_inventory(args.workflow_repository, args.workflow_commit, args.output)
    else:
        pypi_check(args.source, args.output, args.command == "pypi-after")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Release check failed: {error}", file=sys.stderr)
        sys.exit(1)
