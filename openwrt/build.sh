#!/usr/bin/env bash
# Build rpcd-acl-aioubus with the OpenWrt SDK (Docker) and check the package.
#
# Usage: openwrt/build.sh [out_dir]       default out_dir: openwrt/dist
#        SDK_IMAGE=openwrt/sdk:<target>-<version> openwrt/build.sh
#
# Runs the Makefile check, builds the apk, and verifies its metadata and
# files against the sources. CI runs exactly this script.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/dist}"
SDK_IMAGE="${SDK_IMAGE:-openwrt/sdk:x86-64-25.12.7}"
PKG=rpcd-acl-aioubus

mkdir -p "$OUT"
# The SDK runs as uid 1000. Sources are mounted read-only and the result
# comes back as a tar stream on stdout, so the host's uid doesn't matter.
docker run --rm -i -v "$HERE/$PKG:/src:ro" "$SDK_IMAGE" sh -euc '
  {
    cp -r /src package/'"$PKG"'
    make defconfig >/dev/null
    make package/'"$PKG"'/check V=s
    make package/'"$PKG"'/compile V=s
    apk_file="$(ls bin/packages/*/base/'"$PKG"'-*.apk)"
    dump="$(staging_dir/host/bin/apk adbdump "$apk_file")"
    echo "$dump"
    for want in "arch: noarch" "license: GPL-3.0-or-later" \
        "rpcd-mod-luci" "rpcd-mod-iwinfo" "rpcd-mod-file" "arp-scan" \
        "aioubus.json" "aioubus-arp-scan" "aioubus-ping6" "90-'"$PKG"'"; do
      echo "$dump" | grep -q -- "$want" || { echo "missing in package: $want"; exit 1; }
    done
    mkdir /tmp/x
    staging_dir/host/bin/apk extract --allow-untrusted --destination /tmp/x "$apk_file"
    cmp /tmp/x/usr/share/rpcd/acl.d/aioubus.json /src/files/aioubus.json
    cmp /tmp/x/etc/uci-defaults/90-'"$PKG"' /src/files/'"$PKG"'.defaults
    cmp /tmp/x/usr/libexec/aioubus-arp-scan /src/files/aioubus-arp-scan
    test -x /tmp/x/usr/libexec/aioubus-arp-scan
    cmp /tmp/x/usr/libexec/aioubus-ping6 /src/files/aioubus-ping6
    test -x /tmp/x/usr/libexec/aioubus-ping6
    test -x /tmp/x/etc/uci-defaults/90-'"$PKG"'
    echo "package OK: $apk_file"
  } >&2
  tar -C "$(dirname "$(ls bin/packages/*/base/'"$PKG"'-*.apk)")" -cf - "$(basename "$(ls bin/packages/*/base/'"$PKG"'-*.apk)")"
' | tar -x -C "$OUT"
ls -l "$OUT"/$PKG-*.apk
