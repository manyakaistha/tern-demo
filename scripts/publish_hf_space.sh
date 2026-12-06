#!/usr/bin/env bash
# Stage (default) or publish the hosted demo to a Hugging Face Space (Docker SDK, free CPU tier).
#
#   scripts/publish_hf_space.sh <hf-user>/<space-name>              # stage only: prints the folder it would upload
#   scripts/publish_hf_space.sh <hf-user>/<space-name> --publish    # create the Space if needed and upload
#
# The staged tree is the committed HEAD only (git archive: no untracked files, no .env, no var/), minus the large deck
# and video assets the demo never reads (HF rejects files over 10 MB without LFS). Its README.md is replaced by
# deploy/huggingface/README.md, whose front matter tells HF to build the Dockerfile and route port 7860.
# A PUBLIC Space exposes these source files to anyone. --publish needs `hf auth login` (or HF_TOKEN) first.
set -euo pipefail

space="${1:?usage: $0 <hf-user>/<space-name> [--publish] [--private]}"
publish=false
visibility=--public
for arg in "${@:2}"; do
  case "$arg" in
    --publish) publish=true ;;
    --private) visibility=--private ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

root="$(git rev-parse --show-toplevel)"
stage="$(mktemp -d "${TMPDIR:-/tmp}/tern-space.XXXXXX")"
git -C "$root" archive --format=tar HEAD | tar -x -C "$stage"
for path in docs/deck docs/design video audit; do
  if [ -e "$stage/$path" ]; then rm -r "$stage/$path"; fi
done
cp "$root/deploy/huggingface/README.md" "$stage/README.md"

big="$(find "$stage" -type f -size +10M)"
if [ -n "$big" ]; then
  echo "files over 10 MB would be rejected by the Hub without LFS:" >&2
  echo "$big" >&2
  exit 1
fi
echo "staged $(git -C "$root" rev-parse --short HEAD) in $stage ($(du -sh "$stage" | cut -f1))"

if ! $publish; then
  echo "stage only. Re-run with --publish to upload to https://huggingface.co/spaces/$space"
  exit 0
fi
hf repos create "$space" --type space --space-sdk docker "$visibility" --exist-ok 2>/dev/null \
  || hf repo create "$space" --repo-type space --space-sdk docker "$visibility" --exist-ok
hf upload "$space" "$stage" . --repo-type space \
  --commit-message "Deploy $(git -C "$root" rev-parse --short HEAD)"
echo "uploaded. Build log and app: https://huggingface.co/spaces/$space"
