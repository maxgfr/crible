#!/usr/bin/env bash
# Whether the commit checked out (the head of main) may be versioned: only the
# one whose tests passed is. Prints `eligible=true` or `eligible=false`, for
# $GITHUB_OUTPUT.
#
#   release-eligible.sh TESTED_SHA   after a green ci run on that commit
#   release-eligible.sh              started by hand: ci is asked, and a head it
#                                    has not passed is an error
#
# A newer commit has its own ci run, and its release takes the older ones with
# it: nothing is lost when a run that is no longer about the head does nothing.
set -euo pipefail

tested="${1:-}"
head="$(git rev-parse HEAD)"

if [ -n "$tested" ]; then
  if [ "$tested" = "$head" ]; then
    echo "eligible=true"
  else
    echo "::notice::main is at ${head:0:7}, not at ${tested:0:7} that was tested: its own ci run releases it" >&2
    echo "eligible=false"
  fi
  exit 0
fi

passed="$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/ci.yml/runs?head_sha=$head&event=push&status=success" --jq .total_count)"
if [ "$passed" -gt 0 ]; then
  echo "eligible=true"
else
  echo "::error::no green ci run on ${head:0:7}, the head of main: nothing is released from it" >&2
  exit 1
fi
