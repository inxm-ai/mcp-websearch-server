#!/usr/bin/env bash
# Fails when the chart changed but its version didn't go up. A merge publishes
# the chart at the version in its Chart.yaml, and installs pin that version: a
# change under the same version would reach them without their asking, and
# without the image it may need.
#
# Run: scripts/check-chart-version.sh <base ref>
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
base="$(git merge-base "${1:?usage: scripts/check-chart-version.sh <base ref>}" HEAD)"
if git diff --quiet "${base}" HEAD -- infra/helm; then echo "The chart is unchanged."; exit 0; fi
version_at() { git show "$1:infra/helm/Chart.yaml" | sed -n 's/^version:[[:space:]]*//p'; }
old="$(version_at "${base}")"; new="$(version_at HEAD)"
if [[ "${old}" == "${new}" || "$(printf '%s\n' "${old}" "${new}" | sort -V | tail -n 1)" != "${new}" ]]; then
  echo "::error file=infra/helm/Chart.yaml::The chart changed: raise its version above ${old} (it is ${new})."
  exit 1
fi
echo "Chart version ${old} -> ${new}."
