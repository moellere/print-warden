#!/bin/sh
# update.sh <tag> [--no-build]: bring a deploy folder that is a copy of the release files (not a git clone) to
# release <tag>, then rebuild and restart the container.
#
# The release is downloaded and unpacked first; nothing in the folder changes unless that worked. Then:
# - src/ is replaced whole, and every other file the release ships is copied over its old copy;
# - printers.yaml, .env, data/ and compose.override.yml are never touched (the release does not ship them);
# - compose.yml and slicer/house-rules.json are yours to edit: one you changed since the last update is kept and the
#   release's copy is written next to it as <file>.new to compare (.release-files remembers what was installed).
# PRINT_WARDEN_TARBALL overrides where the release comes from (a URL or a local .tar.gz).
set -eu

tag="${1:-}"
build=1
[ "${2:-}" = "--no-build" ] && build=0
case "$tag" in
v[0-9]*) ;;
*)
    echo "usage: ./update.sh v<version> [--no-build]   (run it in the deploy folder, next to compose.yml)" >&2
    exit 2
    ;;
esac
if [ -e .git ]; then
    echo "this folder is a git clone: git fetch --tags && git checkout $tag && docker compose up -d --build" >&2
    exit 2
fi
if [ ! -f compose.yml ] || [ ! -f Dockerfile ]; then
    echo "run this in the deploy folder (the one with compose.yml and Dockerfile)" >&2
    exit 2
fi

src="${PRINT_WARDEN_TARBALL:-https://github.com/moellere/print-warden/archive/refs/tags/$tag.tar.gz}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
case "$src" in
http://* | https://*) curl -fsSL "$src" -o "$tmp/release.tar.gz" ;;
*) cp "$src" "$tmp/release.tar.gz" ;;
esac
mkdir "$tmp/new"
tar -xzf "$tmp/release.tar.gz" -C "$tmp/new" --strip-components=1
if [ ! -f "$tmp/new/pyproject.toml" ] || [ ! -d "$tmp/new/src/print_warden" ]; then
    echo "$src is not a print-warden release" >&2
    exit 1
fi

version() { sed -n 's/^version = "\(.*\)"/\1/p' "$1" | head -n 1; }
old="$(version pyproject.toml 2>/dev/null || true)"
sum() { sha256sum "$1" | cut -d' ' -f1; }
installed() { [ -f .release-files ] && grep " $1\$" .release-files | cut -d' ' -f1; }

rm -rf src
cp -R "$tmp/new/src" src
(cd "$tmp/new" && find . -type f ! -path './src/*' | sed 's|^\./||') | while read -r f; do
    case "$f" in
    compose.yml | slicer/house-rules.json)
        if [ -f "$f" ] && [ "$(sum "$f")" != "$(installed "$f" || true)" ] &&
            [ "$(sum "$f")" != "$(sum "$tmp/new/$f")" ]; then
            cp "$tmp/new/$f" "$f.new"
            echo "kept your $f; the release's is $f.new"
            continue
        fi
        ;;
    esac
    mkdir -p "$(dirname "$f")"
    # a new file moved into place, never written over: the running update.sh is one of these
    cp "$tmp/new/$f" "$f.part" && mv -f "$f.part" "$f"
done
for f in compose.yml slicer/house-rules.json; do
    if [ -f "$tmp/new/$f" ]; then echo "$(sum "$tmp/new/$f") $f"; fi
done >.release-files
chmod +x update.sh 2>/dev/null || true

echo "print-warden ${old:-?} -> $(version pyproject.toml)"
if [ "$build" = 1 ]; then
    docker compose up -d --build
fi
