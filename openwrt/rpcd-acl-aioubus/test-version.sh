#!/bin/sh
# Run by OpenWrt's package CI instead of its version check. The
# executables are wrappers without a version of their own: check instead
# that they run and refuse other arguments.

wrapper=/usr/libexec/aioubus-arp-scan
"$wrapper" --version 2>&1 | grep -q '^arp-scan ' || exit 1
if "$wrapper" -I lo -q -x --retry=1 -W /tmp/aioubus-test 127.0.0.1 2>/dev/null; then
	exit 1
fi
[ ! -e /tmp/aioubus-test ] || exit 1

/usr/libexec/aioubus-ping6 --check || exit 1
! /usr/libexec/aioubus-ping6 -I lo -f ::1 2>/dev/null
