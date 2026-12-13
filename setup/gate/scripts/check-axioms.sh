#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Fails unless every theorem the gate's README cites is proven from Lean's three standard
# axioms only.
#
# `#print axioms` lists what a theorem rests on: a `sorry` shows up as `sorryAx`,
# `native_decide` as `Lean.ofReduceBool`, a declared `axiom` under its own name. Each must be
# one of `propext`, `Classical.choice`, `Quot.sound`. The theorem list below must equal the
# list in README.md's "Theorems" section (lines `- \`name\`: …`), so neither can drift.
#
#   scripts/check-axioms.sh      exit 0 when every theorem is checked and clean
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
cd "$here"

theorems=(
  step_dest_allowed
  step_paths_ok
  gate_dest_in_csp
  parse_render
  csp_iff_allowlist
  csp_https_only
  url_host
  step_secrets_placed
  render_noninterference
  relay_no_secret
  answers_roundtrip
  server_from_provider_or_user
  server_shown_before_request
  server_change_hides
  mode_fixed
  at_most_one_create
  create_sets_flag
  post_is_create
  backup_targets_own
  backup_ids_from_provider
  ssh_key_json_safe
  stepBytes_requests
  cloud_init_note_local
  output_roundtrip
)
allowed='propext Classical.choice Quot.sound'

out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

# The README's list, in the "## Theorems" section up to the next heading.
awk '/^## /{in_ = ($0 == "## Theorems"); next} in_' README.md \
  | sed -n 's/^- `\([A-Za-z0-9_.]*\)`:.*/\1/p' | LC_ALL=C sort > "$out/readme"
printf '%s\n' "${theorems[@]}" | LC_ALL=C sort > "$out/script"
if ! diff -u "$out/script" "$out/readme" > "$out/diff"; then
  echo "check-axioms: the theorem list here differs from README.md's (- here, + README):" >&2
  tail -n +3 "$out/diff" | grep '^[-+]' >&2
  exit 1
fi

lake build >/dev/null
{
  echo 'import Gate.Proofs'
  echo 'import Gate.Wire'
  for t in "${theorems[@]}"; do echo "#print axioms $t"; done
} > "$out/Axioms.lean"
if ! lake env lean "$out/Axioms.lean" > "$out/log" 2>&1; then
  echo "check-axioms: lean failed:" >&2
  cat "$out/log" >&2
  exit 1
fi

# One message per theorem: "'t' depends on axioms: [a, b, …]" (may wrap) or
# "'t' does not depend on any axioms".
bad=0
for t in "${theorems[@]}"; do
  msg=$(tr '\n' ' ' < "$out/log" | grep -o "'$t' \(depends on axioms: \[[^]]*\]\|does not depend on any axioms\)" || true)
  if [ -z "$msg" ]; then
    echo "check-axioms: no axiom report for $t" >&2
    bad=1
    continue
  fi
  for a in $(printf '%s' "$msg" | sed -n 's/.*\[\(.*\)\]/\1/p' | tr ',' ' '); do
    case " $allowed " in
      *" $a "*) ;;
      *) echo "check-axioms: $t depends on $a" >&2; bad=1 ;;
    esac
  done
done
[ "$bad" -eq 0 ] || exit 1
echo "check-axioms: ${#theorems[@]} theorems, axioms within: $allowed"
