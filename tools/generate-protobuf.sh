#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
generated=$(mktemp -d)
trap 'rm -rf "$generated"' EXIT HUP INT TERM

template=buf.gen.yaml
if [ "${1:-}" = "--local" ]; then
    template="$generated/local.yaml"
    sed -e 's|module: buf.build/tilebox/api|directory: ../api|' \
        -e 's|paths: \[datasets, tilebox, workflows\]|paths: [../api/apis/datasets, ../api/apis/tilebox, ../api/apis/workflows]|' \
        buf.gen.yaml > "$template"
fi
buf generate --template "$template" --output "$generated"
# Strip upstream trailing whitespace, including docstrings, before replacing files.
uv run --no-sync ruff check --isolated --select W291 --fix --unsafe-fixes --ignore-noqa "$generated"

# Storage and workflow automations share messages; only storage owns the RPC client.
mkdir -p "$generated/shared/workflows/v1" "$generated/storage/v1" tilebox-core/_tilebox/tilebox tilebox-core/_tilebox/workflows
mv "$generated"/workflows/v1/storage_*_pb.py "$generated/shared/workflows/v1/"
mv "$generated"/workflows/v1/storage_*_connect.py "$generated/storage/v1/"
for mapping in \
    datasets/v1:tilebox-datasets/tilebox/datasets/v1 \
    datasets/stac:tilebox-datasets/tilebox/datasets/stac \
    tilebox/v1:tilebox-core/_tilebox/tilebox/v1 \
    shared/workflows/v1:tilebox-core/_tilebox/workflows/v1 \
    storage/v1:tilebox-storage/tilebox/storage/v1 \
    workflows/v1:tilebox-workflows/tilebox/workflows/v1 \
    opentelemetry:tilebox-workflows/tilebox/workflows/_otel/opentelemetry
do
    source=${mapping%%:*}
    destination=${mapping#*:}
    rm -rf "$destination"
    mv "$generated/$source" "$destination"
done
