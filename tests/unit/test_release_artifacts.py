"""Tests for release archive and PyPI integrity checks."""

from __future__ import annotations

import io
import json
import tarfile
import urllib.error
import zipfile
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from scripts.release_artifacts import (
    build,
    check,
    ci_inventory,
    digest,
    ensure_draft,
    pypi_check,
    workflow_inventory,
)


@pytest.mark.parametrize("workflow", [None, {"commit": "a" * 40, "declared_actions": ["a@b"]}])
def test_build_records_workflow_or_local_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workflow: dict[str, Any] | None
) -> None:
    uv = tmp_path / "uv"
    uv.write_bytes(b"uv")
    output = tmp_path / "output"
    monkeypatch.setattr("scripts.release_artifacts.shutil.which", lambda _name: str(uv))
    monkeypatch.setattr("scripts.release_artifacts.check", lambda *_args: None)

    def run(command: list[str], _cwd: Path) -> str:
        if command[1:3] == ["build", "--verbose"]:
            return "Using bundled `uv_build` backend"
        if command[1:3] == ["python", "find"]:
            return "/usr/bin/python3"
        if command[1:3] == ["rev-parse", "HEAD"]:
            return "a" * 40
        return ""

    monkeypatch.setattr("scripts.release_artifacts.run", run)
    build(tmp_path, output, workflow)
    record = json.loads((output / "build-inputs.json").read_text(encoding="utf-8"))
    assert record["workflow"] == workflow


def test_workflow_inventory_uses_revision_and_deduplicates_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = "a" * 40
    path = ".github/workflows/release-please.yml"

    def show(command: list[str], cwd: Path) -> str:
        assert command == ["git", "show", f"{commit}:{path}"]
        assert cwd == tmp_path
        return (
            "  - uses: actions/checkout@abc # comment\n"
            "  - uses: actions/checkout@abc\n"
            '  - uses: "astral-sh/setup-uv@def"\n'
        )

    monkeypatch.setattr("scripts.release_artifacts.run", show)
    assert workflow_inventory(tmp_path, commit, path) == {
        "commit": commit,
        "path": path,
        "declared_actions": ["actions/checkout@abc", "astral-sh/setup-uv@def"],
    }


def test_workflow_inventory_rejects_invalid_revision_or_missing_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = ".github/workflows/argus.yml"
    with pytest.raises(ValueError, match="full lowercase Git SHA"):
        workflow_inventory(tmp_path, "main", path)
    monkeypatch.setattr("scripts.release_artifacts.run", lambda *_args: "jobs: {}\n")
    with pytest.raises(ValueError, match="No action references"):
        workflow_inventory(tmp_path, "b" * 40, path)


def test_ci_inventory_records_installed_packages_and_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = "a" * 40
    output = tmp_path / "inventory.json"

    def run(command: list[str], _cwd: Path) -> str:
        if command[:2] == ["git", "show"]:
            return "  - uses: example/action@123\n"
        if command[:2] == ["git", "rev-parse"]:
            return "b" * 40
        return "Python 3.11.0"

    monkeypatch.setattr("scripts.release_artifacts.run", run)
    ci_inventory(tmp_path, commit, output)
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["workflow"]["commit"] == commit
    assert result["workflow"]["declared_actions"] == ["example/action@123"]
    assert result["source_commit"] == "b" * 40
    assert any(
        package["name"].lower() == "pytest" for package in result["installed_python_packages"]
    )


@pytest.fixture
def release(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "source"
    package = source / "src" / "keychain_cli"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("value = 1\n", encoding="utf-8")
    project = '[project]\nname = "keychain-cli"\nversion = "1.0"\ndependencies = []\n'
    (source / "pyproject.toml").write_text(project, encoding="utf-8")

    output = tmp_path / "artifacts"
    dist = output / "dist"
    dist.mkdir(parents=True)
    (output / "sbom.cdx.json").write_text(
        json.dumps(
            {
                "bomFormat": "CycloneDX",
                "metadata": {
                    "component": {"name": "keychain-cli", "version": "1.0", "bom-ref": "root"}
                },
                "components": [],
                "dependencies": [{"ref": "root"}],
            }
        ),
        encoding="utf-8",
    )
    (output / "build-inputs.json").write_text(
        json.dumps({"backend": {"name": "uv_build", "source": "bundled in uv"}}),
        encoding="utf-8",
    )
    metadata = b"Metadata-Version: 2.4\nName: keychain-cli\nVersion: 1.0\n\n"
    with zipfile.ZipFile(dist / "package.whl", "w") as archive:
        archive.writestr("keychain_cli/__init__.py", b"value = 1\n")
        archive.writestr("keychain_cli-1.0.dist-info/METADATA", metadata)
    with tarfile.open(dist / "package.tar.gz", "w:gz") as archive:
        for name, content in {
            "pkg/PKG-INFO": metadata,
            "pkg/pyproject.toml": project.encode(),
            "pkg/src/keychain_cli/__init__.py": b"value = 1\n",
        }.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return source, output


def test_checks_reject_mismatched_runtime_metadata(release: tuple[Path, Path]) -> None:
    source, output = release
    check(source, output)
    wheel = output / "dist" / "package.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("keychain_cli/__init__.py", b"value = 1\n")
        archive.writestr(
            "keychain_cli-1.0.dist-info/METADATA",
            b"Name: keychain-cli\nVersion: 1.0\nRequires-Dist: unexpected\n\n",
        )
    with pytest.raises(ValueError, match="runtime dependencies"):
        check(source, output)


def test_checks_reject_unexpected_bundled_files(release: tuple[Path, Path]) -> None:
    source, output = release
    with zipfile.ZipFile(output / "dist" / "package.whl", "a") as archive:
        archive.writestr("other_package/__init__.py", b"")
    with pytest.raises(ValueError, match="unexpected top-level"):
        check(source, output)


def test_checks_reject_changed_source_distribution(release: tuple[Path, Path]) -> None:
    source, output = release
    sdist = output / "dist" / "package.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        contents = {
            "pkg/PKG-INFO": b"Name: keychain-cli\nVersion: 1.0\n\n",
            "pkg/pyproject.toml": (source / "pyproject.toml").read_bytes(),
            "pkg/src/keychain_cli/__init__.py": b"value = 2\n",
        }
        for name, content in contents.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    with pytest.raises(ValueError, match="Source distribution package files differ"):
        check(source, output)


def test_checks_reject_inconsistent_sbom(release: tuple[Path, Path]) -> None:
    source, output = release
    sbom_path = output / "sbom.cdx.json"
    sbom = json.loads(sbom_path.read_text(encoding="utf-8"))
    sbom["components"] = [{"name": "unexpected"}]
    sbom_path.write_text(json.dumps(sbom), encoding="utf-8")
    with pytest.raises(ValueError, match="SBOM does not describe"):
        check(source, output)


def test_pypi_hashes_must_match(
    release: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, output = release
    wheel = output / "dist" / "package.whl"
    sdist = output / "dist" / "package.tar.gz"
    body: dict[str, list[dict[str, Any]]] = {
        "urls": [
            {"filename": wheel.name, "digests": {"sha256": digest(wheel)}},
            {"filename": sdist.name, "digests": {"sha256": "incorrect"}},
        ]
    }

    def response(*_args: Any, **_kwargs: Any) -> io.BytesIO:
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr("urllib.request.urlopen", response)
    with pytest.raises(ValueError, match="differs from the release artifact"):
        pypi_check(source, output, require_all=False)
    with pytest.raises(ValueError, match="differs from the release artifact"):
        pypi_check(source, output, require_all=True)
    body["urls"][1]["digests"]["sha256"] = digest(sdist)
    pypi_check(source, output, require_all=True)


def test_pypi_missing_release_only_allowed_before_upload(
    release: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def not_found(*_args: Any, **_kwargs: Any) -> None:
        raise urllib.error.HTTPError("https://pypi.org", 404, "not found", Message(), None)

    monkeypatch.setattr("urllib.request.urlopen", not_found)
    monkeypatch.setattr("scripts.release_artifacts.time.sleep", lambda _seconds: None)
    pypi_check(*release, require_all=False)
    with pytest.raises(urllib.error.HTTPError):
        pypi_check(*release, require_all=True)


def test_published_github_release_is_not_modified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_REPO", "owner/repo")
    monkeypatch.setenv("GH_TOKEN", "test-token")

    def response(*_args: Any, **_kwargs: Any) -> io.BytesIO:
        return io.BytesIO(b'{"draft": false}')

    monkeypatch.setattr("urllib.request.urlopen", response)
    with pytest.raises(ValueError, match="already published"):
        ensure_draft("v1.0")


def test_pypi_partial_upload_must_complete(
    release: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, output = release
    wheel = output / "dist" / "package.whl"
    body = {"urls": [{"filename": wheel.name, "digests": {"sha256": digest(wheel)}}]}

    def response(*_args: Any, **_kwargs: Any) -> io.BytesIO:
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr("urllib.request.urlopen", response)
    monkeypatch.setattr("scripts.release_artifacts.time.sleep", lambda _seconds: None)
    pypi_check(source, output, require_all=False)
    with pytest.raises(ValueError, match="missing from PyPI"):
        pypi_check(source, output, require_all=True)


def test_pypi_retry_waits_for_release_metadata(
    release: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, output = release
    paths = [output / "dist" / "package.whl", output / "dist" / "package.tar.gz"]
    body = {
        "urls": [{"filename": path.name, "digests": {"sha256": digest(path)}} for path in paths]
    }
    calls = 0

    def response(*_args: Any, **_kwargs: Any) -> io.BytesIO:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError("https://pypi.org", 404, "not found", Message(), None)
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr("urllib.request.urlopen", response)
    monkeypatch.setattr("scripts.release_artifacts.time.sleep", lambda _seconds: None)
    pypi_check(source, output, require_all=True)
    assert calls == 2
