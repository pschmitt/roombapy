# Agent Instructions

## Releasing

The release workflow (`.github/workflows/release.yaml`) triggers on any pushed
tag: it builds with `uv build`, publishes to PyPI via trusted publishing, and
creates a GitHub release with generated notes.

To cut a release:

1. Bump `version` in `pyproject.toml`.
2. Run `uv lock` and commit the regenerated `uv.lock` together with the bump.
   CI installs with `uv sync --locked`, so a stale lockfile fails every job.
3. Tag the commit (annotated, matching the version, e.g. `2.0.3`) and push
   both the commit and the tag.

Commit message: `chore: release X.Y.Z`.
