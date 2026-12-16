#!/usr/bin/env bash
# Signiertes Hub-Paket bauen → releases/latest/ (manifest.json, manifest.sig, hub-<version>.tar.gz)
# Läuft in GitHub Actions (.github/workflows/hub-release.yml), geht aber auch lokal (Linux/macOS).
#
#   HUB_SIGNING_KEY  privater Ed25519-Schlüssel (PEM oder nur die Base64-Zeile dazwischen)
#   HUB_RELEASE_NOTES  optionaler Text für die App ("notes" im Manifest)
#
# Der passende öffentliche Schlüssel steht in hub/hubctl (PUBKEY_CI) – der Pi installiert nur signierte Pakete.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
HUB="$ROOT/hub"
VER=$(tr -d '[:space:]' < "$HUB/VERSION")
NOTES="${HUB_RELEASE_NOTES:-}"
[[ "$VER" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Ungültige Version: $VER"; exit 1; }
[ -n "${HUB_SIGNING_KEY:-}" ] || { echo "HUB_SIGNING_KEY fehlt"; exit 1; }

WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
KEY="$WORK/sign.key"; (umask 077; if grep -q 'BEGIN' <<<"$HUB_SIGNING_KEY"; then printf '%s\n' "$HUB_SIGNING_KEY"; else
  printf -- '-----BEGIN PRIVATE KEY-----\n%s\n-----END PRIVATE KEY-----\n' "$(tr -d '[:space:]' <<<"$HUB_SIGNING_KEY")"; fi > "$KEY")

# Whitelist: genau diese Dateien kommen ins Paket (keine .bak/.orig, keine Zugangsdaten)
FILES=$(cd "$HUB" && ls *.py VERSION requirements.txt hubctl install.sh liesenberg-home.service caddy-https.sh 2>/dev/null | LC_ALL=C sort)
for f in $FILES; do
  case "$f" in *secret*|*token*|*.json|*.p8|*.key|*.env) echo "Verweigert: $f"; exit 1;; esac
done
if (cd "$HUB" && grep -lE 'thinqpat_[0-9a-f]{20}|-----BEGIN (EC |RSA |OPENSSH )?PRIVATE KEY-----' $FILES 2>/dev/null); then
  echo "Abbruch: Datei enthält etwas, das wie ein Schlüssel aussieht"; exit 1
fi
for f in $FILES; do case "$f" in *.py) python3 -m py_compile "$HUB/$f" ;; esac; done
bash -n "$HUB/hubctl"

OUT="$WORK/out"; mkdir -p "$OUT"
TAR="$OUT/hub-$VER.tar.gz"
if tar --version 2>/dev/null | grep -q GNU; then
  (cd "$HUB" && tar --owner=0 --group=0 --numeric-owner -czf "$TAR" $FILES)
else
  (cd "$HUB" && COPYFILE_DISABLE=1 tar --no-xattrs -czf "$TAR" $FILES)
fi
SHA=$( (sha256sum "$TAR" 2>/dev/null || shasum -a 256 "$TAR") | awk '{print $1}')
python3 - "$OUT/manifest.json" "$VER" "$SHA" "$NOTES" $FILES <<'PY'
import json, sys, time
out, ver, sha, notes, *files = sys.argv[1:]
json.dump({"name": "liesenberg-home-hub", "version": ver, "file": f"hub-{ver}.tar.gz", "sha256": sha,
           "files": files, "notes": notes, "created": int(time.time())}, open(out, "w"), indent=1)
PY
openssl pkeyutl -sign -inkey "$KEY" -rawin -in "$OUT/manifest.json" | base64 | tr -d '\n' > "$OUT/manifest.sig"
echo >> "$OUT/manifest.sig"

# Gegenprobe mit dem öffentlichen Schlüssel aus hubctl – passt er nicht, würde der Pi das Paket ablehnen
PUB="$WORK/ci.pub"
awk "/^PUBKEY_CI='/{f=1; sub(/^PUBKEY_CI='/,\"\")} f{l=\$0; sub(/'\$/,\"\",l); print l} f&&/'\$/{exit}" "$HUB/hubctl" > "$PUB"
base64 -d < "$OUT/manifest.sig" > "$WORK/raw.sig"
openssl pkeyutl -verify -pubin -inkey "$PUB" -rawin -in "$OUT/manifest.json" -sigfile "$WORK/raw.sig" >/dev/null \
  || { echo "Signatur passt nicht zu PUBKEY_CI in hub/hubctl – abgebrochen"; exit 1; }

rm -rf "$ROOT/releases/latest"; mkdir -p "$ROOT/releases/latest"
cp "$OUT"/* "$ROOT/releases/latest/"
echo "✓ signiert: releases/latest = $VER ($(echo $FILES | wc -w | tr -d ' ') Dateien)"
