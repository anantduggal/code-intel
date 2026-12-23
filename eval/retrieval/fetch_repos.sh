#!/usr/bin/env bash
# Fetch the pinned public repos used by the retrieval eval and build a code-intel index in each: at every call, so that
# the numbers belong to the code-intel that is measured, never to the one that built the index some time ago.
#
#   eval/retrieval/fetch_repos.sh [cache_dir]      (default: $CODE_INTEL_EVAL_CACHE or ~/.cache/code-intel-eval)
#
# Each repo ends up at <cache_dir>/<name> with its index at <cache_dir>/<name>/.code-intel/.
# code-intel itself is evaluated from the working tree: build it with
#   code-intel build --repo . --db .code-intel/graph.db
set -euo pipefail

CACHE="${1:-${CODE_INTEL_EVAL_CACHE:-$HOME/.cache/code-intel-eval}}"
mkdir -p "$CACHE"

# name|git url|tag  (pinned so numbers are comparable across runs)
REPOS=(
  "click|https://github.com/pallets/click|8.1.7"
  "rich|https://github.com/Textualize/rich|v13.9.4"
  "django|https://github.com/django/django|5.1.4"
)

for spec in "${REPOS[@]}"; do
  IFS="|" read -r name url tag <<<"$spec"
  dest="$CACHE/$name"
  if [ ! -d "$dest/.git" ]; then
    git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$tag" "$url" "$dest"
  fi
  echo "building $name @ $tag ..."
  start=$(date +%s)
  code-intel build --repo "$dest" --db "$dest/.code-intel/graph.db" >"$CACHE/$name.build.log" 2>&1
  echo "  built $name in $(( $(date +%s) - start ))s (log: $CACHE/$name.build.log)"
done
