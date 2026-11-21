# Updating release assets

Each manual build requires one `source_tag` and `cef_packages`, a JSON array of
1-32 unique stable standard CEF SDK archive filenames. XCef Console provides a
release dropdown and four searchable multi-select lists: Windows-x64, macOS-arm64,
macOS-x64, and Linux-x64. One request can include different targets and versions.

Example workflow inputs:

```json
{
  "source_tag": "v1.0.0",
  "cef_packages": "[\"cef_binary_151.3.24+g2384915+chromium-151.0.7922.174_windows64.tar.bz2\",\"cef_binary_151.3.24+g2384915+chromium-151.0.7922.174_linux64.tar.bz2\"]"
}
```

The workflow derives each version, platform, and architecture from the package
name and validates the exact filename against the live stable-channel SDK index.
Beta, minimal, unsupported, duplicate, and unavailable packages are rejected before
builds start. The configured target pairs are Windows/x64, Linux/x64, macOS/arm64, and macOS/x64.
macOS/x64 uses the Intel `macos-15-intel` runner and the `macosx64` CEF SDK.
New targets must first be added to `config/builds.json` with the correct runner.

There is no mode parameter. Missing SDK assets are added automatically; existing
assets with exactly matching filenames are replaced. Other assets remain intact.
Different full CEF versions produce different XCef filenames, including different
versions within the same CEF major. Each package is published as soon as its own build and verification succeed.
A failed package does not block successful siblings.

Existing release updates require a mutable release with a valid `manifest.json`
and the same XCef source repository, tag, and version. The source commit may change:
selected assets are overwritten with the new build, while retained assets preserve
their own source SHA, build SHA, and checksum. The catalog-level source SHA identifies
the latest uploader; consumers should use each asset record for provenance. Preparation
validates inputs and creates an initial draft release only if no release exists for the
tag yet. Each build job verifies its package metadata, checksum, and `.package` marker,
then uploads the SDK ZIP and temporary metadata directly to the release without using
GitHub Actions artifacts. Finalization runs once after the build matrix finishes,
merges `build-plan.json`, `manifest.json`, and `SHA256SUMS`, removes the temporary
per-package metadata JSON assets, and deletes an empty newly-created draft if every
build in the run failed. Retained assets keep their original source commit, build
commit, and checksum. Existing releases retain their notes and publication state: draft
releases stay drafts and published releases stay published. Promoting a draft release
to a published release is always performed manually from XCef Console or GitHub.
Replacing an SDK changes its checksum and can invalidate cached downloads.

One dispatch remains one workflow run. The workflow uses a per-tag concurrency
group with `queue: max` to prevent overlapping runs for the same release. Each matrix
row builds and uploads its uniquely named SDK directly into the release in parallel,
followed by a single `finalize` job that updates the release catalog. Build and upload
failures remain visible in the run without blocking successful sibling targets. GitHub
uploads are separate operations, not an atomic transaction: interrupted uploads can
require reconciling assets and catalogs before retrying. Avoid manual asset edits while
builds are running. Publishing a draft is always a manual step.

The existing
`repository_dispatch` source-tag event may omit `cef_packages` to build the configured
matrix: CEF `151.3.24+g2384915+chromium-151.0.7922.174` across all four targets.
It may instead supply the package array to select other stable SDKs. Manual dispatch always
requires an explicit nonempty package array. Every path validates stable SDK availability.

## Package identity

Every uploaded SDK ZIP contains a UTF-8 `.package` file in its runtime directory.
Its content is the complete SDK filename without `.zip`, with no BOM or newline.
For example: `xcef-1.0.0-151.3.24+g2384915+chromium-151.0.7922.174-windows-x64`.

- Windows: `XCef/bin/Win64/.package`
- Linux (both architectures): `XCef/bin/Linux/.package`
- macOS ARM64: `XCef/bin/Mac/arm64/.package`
- macOS x64: `XCef/bin/Mac/x86_64/.package` (or `Mac/x64` for older layouts)

The build repository adds the record to the staged ZIP, including builds from older
XCef tags. Existing compressed entries and symlink metadata are preserved. SHA-256
and size are calculated after the record is added. Conflicting or duplicate records
and missing or ambiguous runtime directories are rejected before release upload.

Preparation needs `contents: write` to list draft releases, although it performs
no mutations. This matches publish visibility before compilation. Moving a source tag is allowed
for incremental updates; existing package source commits do not block replacement.
