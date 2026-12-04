# Verifying release artifacts

Download a wheel or source distribution from PyPI, and download `sbom.cdx.json` and
`build-inputs.json` from the corresponding GitHub Release. Use the same version throughout.
For each distribution, set `FILE` to its path and verify its attestations with the GitHub CLI:

```sh
export FILE=path/to/keychain_cli-0.1.3-py3-none-any.whl
export REPO=CivicActions/keychain-cli
export WORKFLOW="$REPO/.github/workflows/release-please.yml"

gh attestation verify "$FILE" --repo "$REPO" --signer-workflow "$WORKFLOW" \
  --source-ref refs/heads/main
gh attestation verify "$FILE" --repo "$REPO" --signer-workflow "$WORKFLOW" \
  --source-ref refs/heads/main \
  --predicate-type https://cyclonedx.org/bom --format json > sbom-attestation.json
jq -e --slurpfile expected sbom.cdx.json \
  'any(.[]; .verificationResult.statement.predicate == $expected[0])' sbom-attestation.json
gh attestation verify "$FILE" --repo "$REPO" --signer-workflow "$WORKFLOW" \
  --source-ref refs/heads/main \
  --predicate-type https://github.com/CivicActions/keychain-cli/attestations/build-inputs/v1 \
  --format json > build-inputs-attestation.json
jq -e --slurpfile expected build-inputs.json \
  'any(.[]; .verificationResult.statement.predicate == $expected[0])' build-inputs-attestation.json
```

In a checkout of this repository, compare the recorded source commit with the release tag:

```sh
export TAG=vX.Y.Z
jq -e --arg sha "$(git rev-parse "$TAG^{commit}")" \
  '.source.commit == $sha and .source.dirty == false' build-inputs.json
```

Repeat with the other distribution. Verification matches the downloaded file's digest and the
signing workflow; the `jq` checks match the attached documents to the signed predicates. PyPI's
own publish attestations are separate from these GitHub attestations.

The CycloneDX SBOM describes the runtime dependency lock, not the build tools or a complete scan
of vendored code. `build-inputs.json` is a best-effort record of observed build inputs, not a
complete inventory or proof of a trusted build environment. The build-input predicate type above
uses the JSON object in that file as its predicate. Its `source.commit` identifies the checked-out
release source; on a manual retry the GitHub workflow's provenance source can instead identify the
`main` commit running the workflow. The Python version is the interpreter selected for the build;
the bundled `uv_build` backend may not execute it.

The `workflow` field identifies the release workflow revision and its directly declared action
references. These are declarations across the workflow, not evidence that every step ran; they
exclude nested actions and downloaded dependencies. Local builds set `workflow` to `null`.
Retries that reuse existing release assets also reuse their original build-input record.

Argus runs separately from the release build. Its `argus-inventory` workflow-run artifact records
the scan workflow's declared actions and Python packages installed before scanning. It does not
include tools or dependencies installed later by scanner actions, and it is not a release
attestation. GitHub retains workflow-run artifacts according to the repository's artifact retention
policy.
