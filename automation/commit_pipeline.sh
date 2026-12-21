#!/usr/bin/env bash
# Commit and push the pipeline-owned data files — the one list, shared by the
# daily refresh and the weekly review so the two can never drift apart again.
# (The review's own list once left out data/slug-registry.json; the tree stayed
# dirty and the next refresh refused to run.)
#
#   automation/commit_pipeline.sh "<commit message>" [author name] [author email]
#
#   automation/commit_pipeline.sh --recover
#
# Exits 0 when there was nothing to commit. Pulls with rebase before pushing,
# so a commit a human pushed meanwhile does not fail the push.
#
# --recover commits, without pushing, what an unfinished review left behind, so
# the next run can start. It touches only files the review itself writes; with
# anything else modified (sources.json included, which people edit by hand), staged or untracked it commits nothing and exits 3.
# Until a review finishes, events-published.json, the only one of these files
# the site shows, still holds the last version that passed.
set -euo pipefail

REPO_DIR="${BLD_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$REPO_DIR"

RECOVER=0
if [[ "${1:-}" == "--recover" ]]; then
  RECOVER=1
  set -- "Save unfinished weekly review state"
fi

MESSAGE="${1:?commit message required}"
AUTHOR_NAME="${2:-}"
AUTHOR_EMAIL="${3:-}"

PIPELINE_FILES=(
  data/events-published.json
  data/events
  data/venues.json
  data/sources.json
  data/known_duplicates.json
  data/link-check.json
  data/slug-registry.json
  data/facebook-signals.json
  data/last-checked.json
)

if [[ "$RECOVER" -eq 1 ]]; then
  # The review never writes sources.json, so a change there is someone's work.
  MACHINE_FILES=()
  for path in "${PIPELINE_FILES[@]}"; do
    [[ "$path" == data/sources.json ]] || MACHINE_FILES+=("$path")
  done
  excludes=()
  for path in "${MACHINE_FILES[@]}"; do excludes+=(":(exclude)$path"); done
  foreign="$(git status --porcelain -- . "${excludes[@]}")"
  if [[ -n "$foreign" ]]; then
    echo "changes that are not the pipeline's own:"
    echo "$foreign"
    exit 3
  fi
  PIPELINE_FILES=("${MACHINE_FILES[@]}")
fi

existing=()
for path in "${PIPELINE_FILES[@]}"; do
  [[ -e "$path" ]] && existing+=("$path")
done
git add -- "${existing[@]}"

if git diff --cached --quiet; then
  echo "no changes to publish"
  exit 0
fi

if [[ -n "$AUTHOR_NAME" ]]; then
  git -c user.name="$AUTHOR_NAME" -c user.email="$AUTHOR_EMAIL" commit --quiet -m "$MESSAGE"
else
  git commit --quiet -m "$MESSAGE"
fi
if [[ "$RECOVER" -eq 1 ]]; then
  echo "saved locally: $(git log --oneline -1)"
  exit 0
fi
git pull --rebase --quiet
git push --quiet
echo "pushed: $(git log --oneline -1)"
