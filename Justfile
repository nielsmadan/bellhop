[private]
default:
    @just --list

setup:
    @uv sync --locked --all-groups
    @lefthook install

typescript:
    @test -f .cache/typescript/node_modules/@earendil-works/pi-coding-agent/dist/index.d.ts -a -f .cache/typescript/node_modules/@types/node/package.json -a -x .cache/typescript/node_modules/typescript/bin/tsc || npm install --prefix .cache/typescript --no-save --ignore-scripts --omit=optional --no-audit --no-fund typescript@5.9.3 @earendil-works/pi-coding-agent@1.5.2 @types/node@26.6.6

package-check:
    @UV_CACHE_DIR=.cache/uv uv run --locked pytest -q -m packaging

test: typescript
    @uv run --locked pytest -q

coverage: typescript
    @uv run --locked pytest --cov --cov-report=term-missing --cov-report=html --cov-report=xml -q

smoke:
    @uv run --locked pytest -m smoke -q

# Exercise `bellhop start` in a private world of fakes; --bellhop PATH takes an installed bellhop.
probe-starts *args:
    @uv run --locked timeout --foreground --kill-after=90 240 python scripts/external_start_probe.py {{args}}

lint:
    @uv run --locked ruff check

format:
    @uv run --locked ruff format

typecheck:
    @uv run --locked mypy

check-static:
    @uv run --locked ruff check
    @uv run --locked ruff format --check
    @uv run --locked pylint src/bellhop
    @uv run --locked mypy

check: check-static test

build:
    @rm -rf dist build
    @uv build --sdist
    @uv build --wheel dist/bellhop-*.tar.gz

# Build the sdist and wheel, then install each into a fresh environment and smoke-test it.
check-dist: build
    #!/usr/bin/env bash
    set -euo pipefail
    version=$(uv version --short)
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    for archive in "dist/bellhop-${version}-py3-none-any.whl" "dist/bellhop-${version}.tar.gz"; do
        if [ ! -f "$archive" ]; then
            echo "check-dist: $archive was not built" >&2
            exit 1
        fi
        env_dir="$work/$(basename "$archive")-env"
        uv venv --quiet --python 3.13 "$env_dir"
        uv pip install --quiet --no-deps --python "$env_dir/bin/python" "$archive"
        reported=$(cd "$work" && "$env_dir/bin/bellhop" --version)
        if [ "$reported" != "bellhop $version" ]; then
            echo "check-dist: $archive reports '$reported', expected 'bellhop $version'" >&2
            exit 1
        fi
        (cd "$work" && "$env_dir/bin/bellhop" integration show pi > /dev/null)
    done

# Render dist/formula/bellhop.rb from HEAD's source archive, or from a release tag's GitHub archive.
render-formula tag="":
    #!/usr/bin/env bash
    set -euo pipefail
    name=bellhop
    tag={{quote(tag)}}
    formula="dist/formula/$name.rb"
    mkdir -p dist/formula
    if [ -z "$tag" ]; then
        version=$(uv version --short)
        archive="$PWD/dist/formula/$name-$version.tar.gz"
        git archive --format=tar.gz --prefix="$name-$version/" -o "$archive" HEAD
        python3 {{quote(justfile_directory() / "scripts" / "release.py")}} formula "v$version" "$archive" "$formula.tmp"
        awk -v url="file://$archive" -v version="$version" '
            /^  url / && !found { print "  url \"" url "\""; print "  version \"" version "\""; found = 1; next }
            { print }
            END { if (!found) { print "render-formula: no url line in the rendered formula" > "/dev/stderr"; exit 1 } }
        ' "$formula.tmp" > "$formula"
        rm "$formula.tmp"
    else
        work=$(mktemp -d)
        trap 'rm -rf "$work"' EXIT
        curl --fail --location --retry 3 --silent --show-error --output "$work/source.tar.gz" \
            "https://github.com/nielsmadan/$name/archive/refs/tags/$tag.tar.gz"
        python3 {{quote(justfile_directory() / "scripts" / "release.py")}} formula "$tag" "$work/source.tar.gz" "$formula"
    fi

# Install and test dist/formula/bellhop.rb through a throwaway Homebrew tap; CI only.
check-formula:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -z "${CI:-}" ]; then
        echo "check-formula installs into Homebrew, so it runs only in CI (with CI set)" >&2
        exit 1
    fi
    name=bellhop
    tap="nielsmadan/$name-check"
    formula="dist/formula/$name.rb"
    if [ ! -f "$formula" ]; then
        echo "check-formula: $formula is missing; run just render-formula first" >&2
        exit 1
    fi
    cleanup() {
        brew uninstall --force "$tap/$name" > /dev/null 2>&1 || true
        brew untap --force "$tap" > /dev/null 2>&1 || true
    }
    trap cleanup EXIT
    cleanup
    brew tap-new --no-git "$tap"
    cp "$formula" "$(brew --repository "$tap")/Formula/$name.rb"
    brew install --build-from-source "$tap/$name"
    brew test "$tap/$name"

install:
    @uv tool install --reinstall --force .

install-editable:
    @uv tool install --reinstall --force --editable .

uninstall:
    @uv tool uninstall bellhop

# Cut a release with curtains: --dry-run, patch|minor|major or X.Y.Z, --yes.
release *args:
    @LEFTHOOK=0 curtains {{args}}

clean:
    @rm -rf dist build .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage coverage.xml
