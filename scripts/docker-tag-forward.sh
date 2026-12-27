#!/usr/bin/env bash
# Prints IMAGE:TAG when it may move to COMMIT, nothing when it would go back:
# ci runs do not end in the order of their commits, and an old run can be
# started again. What the tag holds now is read from the image itself.
#
#   docker-tag-forward.sh ghcr.io/owner/image:latest COMMIT
#
# Run in a full clone. A registry that does not answer is an error, not a guess.
set -euo pipefail

image="$1" commit="$2"

errors="$(mktemp)"
trap 'rm -f "$errors"' EXIT
if ! inspected="$(docker buildx imagetools inspect "$image" --format '{{json .Image}}' 2>"$errors")"; then
  case "$(cat "$errors")" in
    *": not found"*)
      echo "$image does not exist yet" >&2
      echo "$image"
      exit 0
      ;;
  esac
  echo "::error::$image could not be read: $(cat "$errors")" >&2
  exit 1
fi

# one platform, or a map of them: every one says the commit it was built from
held="$(python3 -c '
import json, sys
image = json.loads(sys.argv[1])
platforms = [image] if "config" in image else list(image.values())
revisions = {(p.get("config", {}).get("Labels") or {}).get("org.opencontainers.image.revision", "") for p in platforms}
print(revisions.pop() if len(revisions) == 1 else "")
' "$inspected")"

if ! git cat-file -e "$held^{commit}" 2>/dev/null; then
  echo "::warning::$image says it was built from '${held}', which is not in this history: it moves" >&2
elif [ "$(git rev-parse "$held^{commit}")" != "$(git rev-parse "$commit^{commit}")" ] &&
  ! git merge-base --is-ancestor "$held" "$commit"; then
  echo "::notice::$image stays at ${held:0:7}: ${commit:0:7} does not come after it" >&2
  exit 0
fi
echo "$image"
