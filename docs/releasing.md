# Releasing

1. Bump `version` in `pyproject.toml`, run `uv lock`, and add a `CHANGELOG.md` section; merge that PR.
   **Merging is the release**: any push to `main` whose version has no tag yet is published.
2. `.github/workflows/release.yml` checks the changelog has a `## <version>` section, runs lint, mypy and the tests,
   pushes `ghcr.io/moellere/print-warden:v<version>` and `:latest`, then tags the commit `v<version>`.

The tag comes last, so the warden's update check never offers a version whose image is missing. If a run fails, no tag
is made: re-run its failed jobs, or merge a fix, which releases the same version. An existing tag is never moved.
Pushing a `v<version>` tag by hand still publishes.

The first published image is private by default on GHCR: make it public (or log the Docker host in with a token
that has `read:packages`) under the repository's Packages settings.
