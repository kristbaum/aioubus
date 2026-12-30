#!/usr/bin/env bash
# Build rpcd-acl-aioubus with the OpenWrt SDK (Docker) and check the package.
#
# Usage: openwrt/build.sh [out_dir]       default out_dir: openwrt/dist
#        SDK_IMAGE=openwrt/sdk:<target>-<version> openwrt/build.sh
#        <version> can be SNAPSHOT (OpenWrt main) for SDK_IMAGE and ROOTFS_IMAGE
#
# Runs the Makefile check, builds the apk, and verifies its metadata and
# files against the sources. Then installs it on an OpenWrt rootfs without
# LuCI and without the LuCI feed (ROOTFS_IMAGE), because the package is meant
# for the packages feed, which allows no dependencies on other feeds.
# CI runs exactly this script.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/dist}"
SDK_IMAGE="${SDK_IMAGE:-openwrt/sdk:x86-64-25.12.7}"
ROOTFS_IMAGE="${ROOTFS_IMAGE:-openwrt/rootfs:x86-64-25.12.7}"
PKG=rpcd-acl-aioubus

mkdir -p "$OUT"
# The SDK runs as uid 1000. Sources are mounted read-only and the result
# comes back as a tar stream on stdout, so the host's uid doesn't matter.
docker run --rm -i -v "$HERE/$PKG:/src:ro" "$SDK_IMAGE" sh -euc '
  {
    [ -d package ] || ./setup.sh # snapshot images download the SDK first
    cp -r /src package/'"$PKG"'
    make defconfig >/dev/null
    make package/'"$PKG"'/check V=s
    make package/'"$PKG"'/compile V=s
    apk_file="$(ls bin/packages/*/base/'"$PKG"'-*.apk)"
    dump="$(staging_dir/host/bin/apk adbdump "$apk_file")"
    echo "$dump"
    for want in "arch: noarch" "license: GPL-3.0-or-later" \
        "- rpcd-mod-iwinfo" "- rpcd-mod-file" "- arp-scan" \
        "aioubus.json" "aioubus-arp-scan" "90-'"$PKG"'"; do
      echo "$dump" | grep -q -- "$want" || { echo "missing in package: $want"; exit 1; }
    done
    if echo "$dump" | grep -E "^ *- (rpcd-mod-luci|luci)"; then
      echo "depends on the LuCI feed"; exit 1
    fi
    mkdir /tmp/x
    staging_dir/host/bin/apk extract --allow-untrusted --destination /tmp/x "$apk_file"
    cmp /tmp/x/usr/share/rpcd/acl.d/aioubus.json /src/files/aioubus.json
    cmp /tmp/x/etc/uci-defaults/90-'"$PKG"' /src/files/'"$PKG"'.defaults
    cmp /tmp/x/usr/libexec/aioubus-arp-scan /src/files/aioubus-arp-scan
    test -x /tmp/x/usr/libexec/aioubus-arp-scan
    test -x /tmp/x/etc/uci-defaults/90-'"$PKG"'
    echo "package OK: $apk_file"
  } >&2
  tar -C "$(dirname "$(ls bin/packages/*/base/'"$PKG"'-*.apk)")" -cf - "$(basename "$(ls bin/packages/*/base/'"$PKG"'-*.apk)")"
' | tar -x -C "$OUT"
ls -l "$OUT"/$PKG-*.apk

apk="$(basename "$(ls -t "$OUT"/$PKG-*.apk | head -n 1)")"
echo "installing $apk without LuCI and its feed"
docker run --rm -v "$(cd "$OUT" && pwd)/$apk:/$apk:ro" -v "$HERE/$PKG/test-version.sh:/test-version.sh:ro" \
  "$ROOTFS_IMAGE" sh -euc '
  retry() { # the download server drops connections now and then
    for n in 1 2 3; do "$@" && return; sleep 5; done
    return 1
  }
  mkdir -p /var/lock /var/run
  apk del $(apk info 2>/dev/null | grep -E "^(luci|rpcd-mod-luci$)") >/dev/null 2>&1 ||
    { echo "could not remove LuCI"; exit 1; }
  [ ! -e /usr/lib/rpcd/luci.so ] || { echo "rpcd-mod-luci is still installed"; exit 1; }
  # only the feeds the package may depend on: base and packages
  sed -i -E "\,/(base|packages)/packages\.adb$,!d" /etc/apk/repositories.d/*
  retry apk update >/dev/null
  out="$(retry apk add --allow-untrusted "/$0" 2>&1)" || { echo "$out"; exit 1; }
  echo "$out"
  echo "$out" | grep -q "apk add rpcd-mod-luci" || { echo "no hint about rpcd-mod-luci"; exit 1; }
  grep -q "^hass:x:10001:10001:" /etc/passwd
  uci get rpcd.aioubus.read | grep -qw aioubus
  PKG_NAME=rpcd-acl-aioubus sh /test-version.sh
' "$apk"
echo "install OK: $apk"
