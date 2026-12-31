#!/usr/bin/env bash
# Install packages leave CI only encrypted: the repository is public (#2098).
#   seal-packages.sh seal DIR OUT CERTIFICATE     in CI; OUT must not exist
#   seal-packages.sh open DIR OUT PRIVATE_KEY     on SWPC; checks every SHA-256
set -euo pipefail
mode="$1" source="$2" out="$3" key="$4"
digest() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }
say() { echo "$1"; [ -z "${GITHUB_STEP_SUMMARY:-}" ] || echo "$1" >> "$GITHUB_STEP_SUMMARY"; }
# Windows runners pass C:\ paths.
if command -v cygpath >/dev/null; then source="$(cygpath -u "$source")"; out="$(cygpath -u "$out")"; fi
test -d "$source" && test ! -e "$out"
shopt -s nullglob
case "$mode" in
  seal)
    files=("$source"/*); test "${#files[@]}" -gt 0
    for f in "${files[@]}"; do test -f "$f" && test ! -L "$f"; say "package $(basename "$f") sha256 $(digest "$f")"; done
    if [ ! -f "$key" ]; then
      say "No package certificate: nothing is uploaded."
      sealed=false
    else
      mkdir -p "$out"
      for f in "${files[@]}"; do
        n="$(basename "$f")"
        openssl cms -encrypt -binary -aes-256-cbc -outform DER -in "$f" -out "$out/$n.cms" "$key"
        printf '%s  %s\n' "$(digest "$f")" "$n" >> "$out/SHA256SUMS"
      done
      sealed=true
    fi
    [ -z "${GITHUB_OUTPUT:-}" ] || echo "sealed=$sealed" >> "$GITHUB_OUTPUT" ;;
  open)
    umask 077; mkdir -p "$out"; count=0
    while read -r expected n; do
      [[ "$expected" =~ ^[0-9a-f]{64}$ && "$n" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]
      openssl cms -decrypt -binary -inform DER -inkey "$key" -in "$source/$n.cms" -out "$out/$n"
      if [ "$(digest "$out/$n")" != "$expected" ]; then rm -f "$out/$n"; echo "wrong SHA-256: $n" >&2; exit 1; fi
      count=$((count + 1))
    done < "$source/SHA256SUMS"
    test "$count" -gt 0; echo "opened $count files" ;;
  *) echo "unknown mode: $mode" >&2; exit 2 ;;
esac
