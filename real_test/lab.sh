#!/usr/bin/env bash
# lab.sh - OpenWrt QEMU test lab for aioubus (and Home Assistant ubus integrations)
#
# Usage (run as your normal user; sudo is invoked only for network setup and fake devices):
#   lab.sh up              image + network + boot + provision (idempotent, safe to re-run)
#   lab.sh accounts        (re)create the restricted accounts from openwrt/setup.sh
#   lab.sh test [args]     bring all fake devices up, then run the live tests over HTTP and HTTPS
#                          (extra args go to pytest, e.g. `lab.sh test -k wifi`)
#   lab.sh package         build rpcd-acl-aioubus (openwrt/build.sh), replace the setup block on the
#                          router with it, then run all live tests; `accounts` or `up` brings the block back
#                          (PACKAGE_APK=<file> skips the build, e.g. for CI's artifact)
#   lab.sh record          run the live tests over HTTP and record them for test_lab_replay.py
#   lab.sh capture         capture raw fixtures from the lab into .lab/captures/
#   lab.sh fakes <cmd...>  run fakedevs.sh (as root) with the lab settings
#   lab.sh status          VM, network and router state
#   lab.sh ssh [cmd]       shell on the router
#   lab.sh console         follow the VM's serial console log
#   lab.sh env             print the AIOUBUS_LIVE_* variables for running pytest by hand
#   lab.sh stop            power off the VM (disk state is kept)
#   lab.sh reset           stop and delete the VM disk; next `up` starts from a fresh image
#   lab.sh destroy         reset, remove fake devices, bridge and tap, and the cached download
#
# Settings live in lab.env and can be overridden from the environment.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$HERE")"
# shellcheck source=lab.env
source "$HERE/lab.env"

IMG_NAME="openwrt-$OPENWRT_VERSION-x86-64-generic-ext4-combined.img"
IMG_FILE="$IMG_NAME.gz"
IMG_URL="https://downloads.openwrt.org/releases/$OPENWRT_VERSION/targets/x86/64"
if [[ "$OPENWRT_VERSION" == SNAPSHOT ]]; then # OpenWrt main, rebuilt daily
  IMG_FILE="openwrt-x86-64-generic-ext4-combined.img.gz"
  IMG_URL="https://downloads.openwrt.org/snapshots/targets/x86/64"
fi
PRISTINE="$LAB_DIR/$IMG_NAME"
DISK="$LAB_DIR/disk.img"
PIDFILE="$LAB_DIR/qemu.pid"
SERIAL="$LAB_DIR/serial.log"
KEY="$LAB_DIR/id_ed25519"
OWNER="${SUDO_USER:-$(id -un)}"

die() { echo "error: $*" >&2; exit 1; }
log() { printf '\033[1m==> %s\033[0m\n' "$*"; }

rssh() {
  ssh -i "$KEY" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
      -o LogLevel=ERROR -o ConnectTimeout=3 -o BatchMode=yes "root@$ROUTER" "$@"
}

wait_ssh() { # wait_ssh <timeout_s>
  local deadline=$((SECONDS + $1))
  until rssh true 2>/dev/null; do
    (( SECONDS < deadline )) || die "router not reachable via ssh at $ROUTER (see: lab.sh console)"
    sleep 2
  done
}

vm_running() { [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

fakedevs() { sudo --preserve-env=LAB_NET,ROUTER,BRIDGE,SSID,PSK,LAB_DIR "$HERE/fakedevs.sh" "$@"; }

# ---------------------------------------------------------------------------
# image: download once, then inject a first-boot script into a working copy
# ---------------------------------------------------------------------------
cmd_image() {
  mkdir -p "$LAB_DIR"
  [[ -f "$KEY" ]] || ssh-keygen -q -t ed25519 -N '' -C openwrt-testlab -f "$KEY"

  # A cached snapshot can't install kernel modules: the feed has only today's.
  if [[ ! -f "$PRISTINE" || ( "$OPENWRT_VERSION" == SNAPSHOT && ! -f "$DISK" ) ]]; then
    log "downloading OpenWrt $OPENWRT_VERSION"
    curl -fL --progress-bar -o "$PRISTINE.gz" "$IMG_URL/$IMG_FILE"
    (cd "$LAB_DIR" && curl -fsSL "$IMG_URL/sha256sums" \
      | sed -n "s/ \*$IMG_FILE\$/ *$IMG_NAME.gz/p" | sha256sum -c -) \
      || die "checksum mismatch"
    gunzip -f "$PRISTINE.gz" || [[ -f "$PRISTINE" ]] # exit 2 = "trailing garbage ignored"
  fi

  if [[ -f "$DISK" ]]; then
    # Disks from before the version stamp count as 25.12.5, the old default.
    local built
    built="$(cat "$DISK.version" 2>/dev/null || echo 25.12.5)"
    [[ "$built" == "$OPENWRT_VERSION" ]] \
      || die "disk was built from OpenWrt $built, not $OPENWRT_VERSION: run '$0 reset' first"
    log "disk exists ($DISK), keeping it"
    return
  fi
  log "preparing disk"
  cp "$PRISTINE" "$DISK"
  echo "$OPENWRT_VERSION" > "$DISK.version"

  # Runs once on first boot, before the network comes up.
  local first_boot="$LAB_DIR/99-testlab"
  cat > "$first_boot" <<EOF
#!/bin/sh
printf '%s\n%s\n' '$ROOT_PASSWORD' '$ROOT_PASSWORD' | passwd root
echo '$(cat "$KEY.pub")' > /etc/dropbear/authorized_keys
chmod 600 /etc/dropbear/authorized_keys
uci set network.lan.ipaddr='$ROUTER/24'   # 25.12 keeps the prefix here, no netmask option
uci -q delete network.lan.netmask
uci commit network
exit 0
EOF
  chmod 755 "$first_boot"

  # Write into the rootfs (partition 2) without root, via debugfs' offset option.
  local start
  start="$(sfdisk -d "$DISK" | sed -n 's/^.*2 : start= *\([0-9]*\),.*$/\1/p')"
  [[ -n "$start" ]] || die "could not find the rootfs partition in $DISK"
  /usr/sbin/debugfs -w -R "write $first_boot /etc/uci-defaults/99-testlab" \
    "$DISK?offset=$((start * 512))" >/dev/null 2>&1 || die "debugfs could not write to image"
}

# ---------------------------------------------------------------------------
# host network: bridge with the host on .2, plus a tap for the VM's LAN port
# ---------------------------------------------------------------------------
cmd_net() {
  if ip link show "$BRIDGE" >/dev/null 2>&1 && ip link show "$TAP" >/dev/null 2>&1; then
    return
  fi
  log "creating $BRIDGE ($HOST_IP/24) and $TAP (sudo)"
  sudo sh -euc "
    ip link show '$BRIDGE' >/dev/null 2>&1 || {
      ip link add '$BRIDGE' type bridge
      ip addr add '$HOST_IP/24' dev '$BRIDGE'
      ip link set '$BRIDGE' up
    }
    ip link show '$TAP' >/dev/null 2>&1 || {
      ip tuntap add '$TAP' mode tap user '$OWNER'
      ip link set '$TAP' master '$BRIDGE' up
    }
    # With br_netfilter loaded (Docker does this) bridged frames traverse the
    # iptables FORWARD chain, whose policy Docker sets to DROP.
    if command -v iptables >/dev/null && [ \"\$(sysctl -n net.bridge.bridge-nf-call-iptables 2>/dev/null)\" = 1 ]; then
      iptables -C FORWARD -i '$BRIDGE' -o '$BRIDGE' -j ACCEPT 2>/dev/null \
        || iptables -I FORWARD -i '$BRIDGE' -o '$BRIDGE' -j ACCEPT
    fi
  "
}

# ---------------------------------------------------------------------------
# VM
# ---------------------------------------------------------------------------
cmd_start() {
  vm_running && return
  [[ -f "$DISK" ]] || cmd_image
  cmd_net
  command -v qemu-system-x86_64 >/dev/null || die "qemu-system-x86_64 not installed (apt install --no-install-recommends qemu-system-x86)"
  local accel=(-enable-kvm -cpu host)
  [[ -w /dev/kvm ]] || { echo "warning: /dev/kvm not writable, falling back to slow emulation"; accel=(); }

  log "booting VM (serial log: $SERIAL)"
  # eth0 = LAN on the host bridge, eth1 = WAN via QEMU user-net (internet for apk)
  qemu-system-x86_64 "${accel[@]}" -m 512 -smp 2 \
    -display none -daemonize -pidfile "$PIDFILE" -serial "file:$SERIAL" \
    -drive "file=$DISK,format=raw,if=virtio" \
    -netdev "tap,id=lan,ifname=$TAP,script=no,downscript=no" \
    -device virtio-net-pci,netdev=lan,mac=52:54:00:77:00:01 \
    -netdev user,id=wan \
    -device virtio-net-pci,netdev=wan,mac=52:54:00:77:00:02
  wait_ssh 120
  log "router up at $ROUTER"
}

cmd_stop() {
  vm_running || return 0
  log "stopping VM"
  rssh poweroff 2>/dev/null || true
  for _ in $(seq 30); do vm_running || break; sleep 1; done
  vm_running && kill "$(cat "$PIDFILE")"
  rm -f "$PIDFILE"
}

# ---------------------------------------------------------------------------
# provisioning: Wi-Fi packages, 8 virtual radios, AP, restricted ACL user
# ---------------------------------------------------------------------------
cmd_provision() {
  if rssh test -f /etc/testlab-provisioned; then return; fi

  log "installing packages"
  rssh sh -es <<EOF
apk update >/dev/null
apk info -e luci-base >/dev/null || apk add luci-ssl >/dev/null   # not in snapshot images
apk add kmod-mac80211-hwsim wpad-mbedtls iw arp-scan >/dev/null
f=\$(grep -l '^mac80211_hwsim' /etc/modules.d/* 2>/dev/null | head -n1)
echo 'mac80211_hwsim radios=8' > "\${f:-/etc/modules.d/50-mac80211-hwsim}"
EOF

  log "rebooting to load 8 hwsim radios"
  rssh reboot || true
  sleep 10
  wait_ssh 120

  log "configuring AP '$SSID' on radio0"
  rssh sh -es <<EOF
rm -f /etc/config/wireless
wifi config
uci -q get wireless.radio7 >/dev/null || { echo 'expected radio0..radio7' >&2; exit 1; }
# All radios share one 2.4 GHz channel so the stations can associate. hostapd
# takes the country from the last radio that sets one, and rejects '00' (the
# generated default); 2.4 GHz has no 80 MHz mode, so drop the generated EHT80.
for i in 0 1 2 3 4 5 6 7; do
  uci set wireless.radio\$i.band='2g'
  uci set wireless.radio\$i.channel='1'
  uci set wireless.radio\$i.htmode='HT20'
  uci set wireless.radio\$i.country='US'
  uci set wireless.radio\$i.disabled='1'
  [ \$i = 0 ] || uci -q delete wireless.default_radio\$i || true
done
uci set wireless.radio0.disabled='0'
uci set wireless.default_radio0.disabled='0'   # 25.12 generates the interface disabled
uci set wireless.default_radio0.network='lan'
uci set wireless.default_radio0.mode='ap'
uci set wireless.default_radio0.ssid='$SSID'
uci set wireless.default_radio0.encryption='psk2'
uci set wireless.default_radio0.key='$PSK'
uci commit wireless
wifi
for i in \$(seq 30); do [ -n "\$(ubus list 'hostapd.*' 2>/dev/null)" ] && break; sleep 1; done
[ -n "\$(ubus list 'hostapd.*' 2>/dev/null)" ] || { echo 'hostapd did not come up' >&2; exit 1; }
EOF

  log "writing Wi-Fi fake station configs"
  fakedevs setup
  rssh touch /etc/testlab-provisioned
}

# ---------------------------------------------------------------------------
# accounts: the restricted "hass" login from openwrt/setup.sh, exactly as the
# README tells users to create it, plus a login with the old HA docs' ACL.
# Re-runs whenever setup.sh changes (its hash is stored on the router).
# ---------------------------------------------------------------------------
cmd_accounts() {
  local want
  want="$(sha256sum "$REPO/openwrt/setup.sh" | cut -d' ' -f1)"
  [[ "$(rssh cat /etc/testlab-accounts 2>/dev/null)" == "$want" ]] && return

  # `lab.sh package` leaves the package installed instead of the block.
  rssh 'if apk info -e rpcd-acl-aioubus >/dev/null; then apk del rpcd-acl-aioubus >/dev/null; fi'
  log "creating accounts: $ACL_USER (openwrt/setup.sh), $LEGACY_USER (old HA docs ACL)"
  # Lab versions before setup.sh created a login section named "testlab".
  rssh 'uci -q delete rpcd.testlab; uci commit rpcd'
  rssh sh -s < "$REPO/openwrt/setup.sh"
  rssh sh -es <<EOF
printf '%s\n%s\n' '$ACL_PASSWORD' '$ACL_PASSWORD' | passwd hass >/dev/null 2>&1
cat > /usr/share/rpcd/acl.d/hass.json <<'ACL'
{
  "hass": {
    "description": "Access role for OpenWrt ubus integration",
    "read": {
      "ubus": {
        "hostapd.*": ["get_clients"],
        "uci": ["get"],
        "dhcp": ["ipv4leases"],
        "file": ["read"]
      },
      "file": {
        "/tmp/dhcp.leases": ["read"]
      }
    },
    "write": {}
  }
}
ACL
uci -q delete rpcd.legacy || true
uci set rpcd.legacy=login
uci set rpcd.legacy.username='$LEGACY_USER'
uci set rpcd.legacy.password="\$(uhttpd -m '$LEGACY_PASSWORD')"
uci add_list rpcd.legacy.read='hass'
uci add_list rpcd.legacy.read='unauthenticated'
uci commit rpcd
/etc/init.d/rpcd reload
echo '$want' > /etc/testlab-accounts
EOF
}

cmd_up() {
  cmd_image
  cmd_start
  cmd_provision
  cmd_accounts
  log "lab ready: http(s)://$ROUTER/ubus  root/$ROOT_PASSWORD  $ACL_USER/$ACL_PASSWORD"
}

# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------
# The hosts the fakes add up to. Asking fakedevs.sh takes seconds, so ask for
# all kinds at once, and only once per run (call this before live_env).
load_expect() {
  [[ -z "${EXPECT_ENV:-}" ]] || return 0
  EXPECT_ENV="$(
    for kind in lan fixed wifi ipv6; do
      { hosts="$("$HERE/fakedevs.sh" expect "$kind")" && echo "AIOUBUS_LIVE_EXPECT_${kind^^}=$hosts"; } &
    done
    wait
  )"
  [[ "$(wc -l <<<"$EXPECT_ENV")" == 4 ]] || die "fakedevs.sh expect failed: $EXPECT_ENV"
}

live_env() { # live_env <scheme>
  load_expect
  echo "AIOUBUS_LIVE_URL=$1://$ROUTER/ubus"
  echo "AIOUBUS_LIVE_PASSWORD=$ROOT_PASSWORD"
  echo "AIOUBUS_LIVE_ACL_USER=$ACL_USER"
  echo "AIOUBUS_LIVE_ACL_PASSWORD=$ACL_PASSWORD"
  echo "AIOUBUS_LIVE_LEGACY_USER=$LEGACY_USER"
  echo "AIOUBUS_LIVE_LEGACY_PASSWORD=$LEGACY_PASSWORD"
  echo "$EXPECT_ENV"
  echo "AIOUBUS_LIVE_EXPECT_ARP_SCAN=1"
}

# Root as on a stock router: hides the lab's ACL groups (rpcd reads only
# *.json) and arp-scan while "$@" runs, and puts them back afterwards.
STOCK_HIDE="/usr/share/rpcd/acl.d/aioubus.json /usr/share/rpcd/acl.d/hass.json \
  /usr/libexec/aioubus-arp-scan /usr/bin/arp-scan"
stock_router_off() {
  rssh "for f in $STOCK_HIDE; do [ ! -e \$f.lab-off ] || mv \$f.lab-off \$f; done
        /etc/init.d/rpcd reload; sleep 1"
}
stock_router() (
  trap stock_router_off EXIT
  rssh "for f in $STOCK_HIDE; do [ ! -e \$f ] || mv \$f \$f.lab-off; done
        /etc/init.d/rpcd reload; sleep 1" || exit 1
  "$@"
)

stock_env() { # live_env for the `stock` scenarios only
  live_env "$1" | grep -Ev '_(PASSWORD|ACL_USER|LEGACY_USER|EXPECT_ARP_SCAN)='
  echo "AIOUBUS_LIVE_STOCK_PASSWORD=$ROOT_PASSWORD"
  echo "AIOUBUS_LIVE_STOCK_ROOT=1"
}

# A router without rpcd-mod-luci, as rpcd-acl-aioubus leaves one without LuCI.
# rpcd loads every file in its module directory at start, so this moves the
# module out and restarts rpcd (sessions end).
LUCI_MODULE=/usr/lib/rpcd/luci.so
LUCI_MODULE_OFF=/usr/lib/rpcd-luci.so.lab-off
restart_rpcd="/etc/init.d/rpcd restart
  for i in 1 2 3 4 5 6 7 8 9 10; do ubus list session >/dev/null 2>&1 && break; sleep 1; done"
no_luci_router_off() {
  rssh "[ ! -e $LUCI_MODULE_OFF ] || mv $LUCI_MODULE_OFF $LUCI_MODULE
        $restart_rpcd; sleep 1"
}
no_luci_router() (
  trap no_luci_router_off EXIT
  rssh "[ ! -e $LUCI_MODULE ] || mv $LUCI_MODULE $LUCI_MODULE_OFF
        $restart_rpcd; sleep 1" || exit 1
  "$@"
)

no_luci_env() { # live_env for the `noluci` scenarios only
  live_env "$1" | grep -Ev '_(PASSWORD|ACL_USER|LEGACY_USER)='
  echo "AIOUBUS_LIVE_NO_LUCI_USER=$ACL_USER"
  echo "AIOUBUS_LIVE_NO_LUCI_PASSWORD=$ACL_PASSWORD"
}

pytest_live() { # pytest_live <VAR=value>... -- <pytest args>
  local vars=()
  while [[ "$1" != -- ]]; do vars+=("$1"); shift; done
  shift
  (cd "$REPO" && env "${vars[@]}" uv run python -m pytest -m live tests/test_live.py "$@")
}

cmd_test() {
  vm_running || die "lab not running (lab.sh up)"
  fakes_ready
  load_expect

  local scheme rc=0 vars
  for scheme in http https; do
    log "live tests over $scheme"
    mapfile -t vars < <(live_env "$scheme")
    pytest_live "${vars[@]}" -- -v "$@" || rc=1
    log "live tests over $scheme, stock root"
    mapfile -t vars < <(stock_env "$scheme")
    stock_router pytest_live "${vars[@]}" -- -v "$@" || rc=1
    log "live tests over $scheme, $ACL_USER without rpcd-mod-luci"
    mapfile -t vars < <(no_luci_env "$scheme")
    no_luci_router pytest_live "${vars[@]}" -- -v "$@" || rc=1
  done
  (( rc == 0 )) && log "all live tests passed" || die "live tests failed"
}

# Every fake up and associated. LAB_FAKES_UP=1 skips this (and its sudo)
# when the fakes are known to be up already.
fakes_ready() {
  [[ -n "${LAB_FAKES_UP:-}" ]] && return
  log "bringing fake devices up"
  fakedevs up all
  fakedevs wait 60
}

# Installs /tmp/rpcd-acl-aioubus.apk on the router and checks what it set up.
install_package() {
  rssh sh -es <<'EOF' || die "package check failed"
out="$(apk add --allow-untrusted /tmp/rpcd-acl-aioubus.apk 2>&1)" || { echo "$out"; exit 1; }
apk info -e rpcd-acl-aioubus arp-scan >/dev/null || { echo "$out"; exit 1; }
grep -q '^hass:x:10001:10001:' /etc/passwd || { echo "no user hass (10001)"; exit 1; }
s="$(uci show rpcd | sed -n "s/^rpcd\.\([^.]*\)\.username='hass'$/\1/p")"
[ -n "$s" ] && [ "$(echo "$s" | wc -l)" = 1 ] || { echo "not exactly one hass login: $s"; exit 1; }
case " $(uci get "rpcd.$s.read") " in
  *" aioubus "*) ;;
  *) echo "login $s lacks the aioubus group"; exit 1 ;;
esac
EOF
  local files="$REPO/openwrt/rpcd-acl-aioubus/files"
  rssh cat /usr/share/rpcd/acl.d/aioubus.json | cmp - "$files/aioubus.json" || die "installed ACL differs"
  rssh cat /usr/libexec/aioubus-arp-scan | cmp - "$files/aioubus-arp-scan" || die "installed wrapper differs"
}

cmd_package() {
  vm_running || die "lab not running (lab.sh up)"
  local out="$LAB_DIR/package" apk="${PACKAGE_APK:-}"
  if [[ -z "$apk" ]]; then
    mkdir -p "$out"
    log "building rpcd-acl-aioubus with openwrt/build.sh (log: $out/build.log)"
    "$REPO/openwrt/build.sh" "$out" >"$out/build.log" 2>&1 || { tail -n 40 "$out/build.log"; die "build failed"; }
    apk="$(ls -t "$out"/rpcd-acl-aioubus-*.apk | head -n 1)"
  fi
  rssh 'cat > /tmp/rpcd-acl-aioubus.apk; apk update >/dev/null' < "$apk"
  rssh 'echo package > /etc/testlab-accounts' # `accounts` and `up` recreate the block

  log "installing $(basename "$apk") over the setup block"
  install_package

  # Without the block's user, login and files, which would hide what the
  # package fails to create. As in openwrt/README.md, "Removing the setup".
  log "installing it on a router without the setup block"
  rssh sh -es <<'EOF'
apk del rpcd-acl-aioubus >/dev/null
rm -f /usr/share/rpcd/acl.d/aioubus.json /usr/libexec/aioubus-arp-scan
sed -i '\|/usr/share/rpcd/acl.d/aioubus.json|d; \|/usr/libexec/aioubus-arp-scan|d' /etc/sysupgrade.conf
s="$(uci show rpcd | sed -n "s/^rpcd\.\([^.]*\)\.username='hass'$/\1/p")"
[ -n "$s" ] && uci delete "rpcd.$s" && uci commit rpcd
sed -i '/^hass:/d' /etc/passwd /etc/shadow /etc/group
apk del arp-scan >/dev/null
[ ! -e /usr/bin/arp-scan ] || { echo "arp-scan is still installed"; exit 1; }
EOF
  install_package
  rssh "printf '%s\n%s\n' '$ACL_PASSWORD' '$ACL_PASSWORD' | passwd hass >/dev/null 2>&1; rm /tmp/rpcd-acl-aioubus.apk"
  cmd_test "$@"
}

cmd_record() {
  vm_running || die "lab not running (lab.sh up)"
  fakes_ready
  load_expect
  local out="tests/fixtures/openwrt-$OPENWRT_VERSION-lab" vars
  log "recording into $out"
  local record=("AIOUBUS_LIVE_RECORD=$out"
    "AIOUBUS_LIVE_SOURCE=OpenWrt $OPENWRT_VERSION (real_test/ QEMU lab, HTTP)")
  mapfile -t vars < <(live_env http)
  pytest_live "${vars[@]}" "${record[@]}" -- -q --no-cov "$@" || die "live tests failed"
  mapfile -t vars < <(stock_env http)
  stock_router pytest_live "${vars[@]}" "${record[@]}" -- -q --no-cov "$@" \
    || die "live tests failed (stock root)"
  mapfile -t vars < <(no_luci_env http)
  no_luci_router pytest_live "${vars[@]}" "${record[@]}" -- -q --no-cov "$@" \
    || die "live tests failed (without rpcd-mod-luci)"
  echo "review $out (git diff), then run: uv run pytest tests/test_lab_replay.py"
}

# nginx with nginx-mod-ubus on port 8080, next to uhttpd; only for `capture`.
NGINX_CONF=/tmp/aioubus-nginx.conf
nginx_up() {
  rssh sh -es <<EOF
apk add nginx-ssl nginx-mod-ubus >/dev/null
/etc/init.d/nginx stop 2>/dev/null || true
/etc/init.d/nginx disable 2>/dev/null || true
cat > $NGINX_CONF <<'CONF'
include /etc/nginx/module.d/*.module;
user root;
worker_processes 1;
pid /tmp/aioubus-nginx.pid;
error_log /tmp/aioubus-nginx.err;
events { worker_connections 64; }
http {
  access_log off;
  server {
    listen 8080;
    location /ubus {
      ubus_interpreter;
      ubus_socket_path /var/run/ubus/ubus.sock;
      ubus_parallel_req 2;
    }
  }
}
CONF
nginx -c $NGINX_CONF
EOF
}
nginx_down() {
  rssh "[ -f /tmp/aioubus-nginx.pid ] && kill \$(cat /tmp/aioubus-nginx.pid); \
        apk del nginx-ssl nginx-mod-ubus >/dev/null; rm -f /tmp/aioubus-nginx.*" || true
}

cmd_capture() {
  vm_running || die "lab not running (lab.sh up)"
  fakes_ready
  local out="$LAB_DIR/captures/openwrt-$OPENWRT_VERSION" version rc=0
  version="$(rssh cat /etc/openwrt_release 2>/dev/null | sed -n "s/^DISTRIB_RELEASE='\(.*\)'/\1/p")"
  [[ "$version" == "$OPENWRT_VERSION" ]] || die "router runs OpenWrt '$version', not $OPENWRT_VERSION"

  # rpcd's root login has `read '*'`, i.e. every ACL group, not every
  # procedure. Without this group, root gets -32002 for these calls instead
  # of the status codes the fixtures are meant to record (method not found,
  # no payload, not found). Installed only for the capture.
  local acl=/usr/share/rpcd/acl.d/aioubus-capture.json
  rssh "cat > $acl && /etc/init.d/rpcd reload" <<'EOF'
{
	"aioubus-capture": {
		"description": "Capture only: makes procedure status codes reachable for root",
		"read": {
			"ubus": { "luci-rpc": [ "noSuchMethod" ], "file": [ "read" ] },
			"file": { "/tmp/does-not-exist": [ "read" ] }
		},
		"write": {
			"ubus": { "uci": [ "revert" ] },
			"uci": [ "dhcp" ]
		}
	}
}
EOF
  sleep 1
  capture_to() { # url out tag
    (cd "$REPO" && AIOUBUS_PASSWORD="$ROOT_PASSWORD" AIOUBUS_ACL_USER="$ACL_USER" \
      AIOUBUS_ACL_PASSWORD="$ACL_PASSWORD" uv run python scripts/capture_fixtures.py "$@")
  }
  log "capturing over uhttpd"
  capture_to "http://$ROUTER/ubus" "$out" \
    "$OPENWRT_VERSION via uhttpd-mod-ubus (QEMU x86-64, mac80211_hwsim)" || rc=$?
  if (( rc == 0 )); then
    log "capturing over nginx (installed for the capture)"
    local nginx
    if nginx_up; then
      nginx="$(rssh "apk info nginx-mod-ubus | sed -n '1s/ description:\$//p'")"
      capture_to "http://$ROUTER:8080/ubus" "$out-nginx" \
        "$OPENWRT_VERSION via $nginx (QEMU x86-64, mac80211_hwsim)" || rc=$?
    else
      rc=1
    fi
    nginx_down
  fi
  rssh "rm -f $acl && /etc/init.d/rpcd reload"
  (( rc == 0 )) || die "capture failed"
  echo "review $out and $out-nginx, then copy what is useful into tests/fixtures/"
}

cmd_status() {
  echo "VM:      $(vm_running && echo "running (pid $(cat "$PIDFILE"))" || echo stopped)"
  echo "disk:    $([[ -f "$DISK" ]] && echo "$DISK" || echo none)"
  echo "network: $(ip -br addr show "$BRIDGE" 2>/dev/null || echo "no $BRIDGE")"
  vm_running || return 0
  echo "router:  $(rssh test -f /etc/testlab-provisioned 2>/dev/null && echo provisioned || echo 'not provisioned')"
  echo
  fakedevs status
}

cmd_reset() {
  cmd_stop
  log "deleting VM disk"
  rm -f "$DISK" "$DISK.version" "$SERIAL"
}

cmd_destroy() {
  ip link show "$BRIDGE" >/dev/null 2>&1 && vm_running && fakedevs cleanup || true
  cmd_reset
  log "removing $BRIDGE and $TAP (sudo)"
  sudo sh -c "
    ip link del '$TAP' 2>/dev/null
    ip link del '$BRIDGE' 2>/dev/null
    command -v iptables >/dev/null && iptables -D FORWARD -i '$BRIDGE' -o '$BRIDGE' -j ACCEPT 2>/dev/null
    rm -rf /run/fakedevs
    true"
  rm -rf "$LAB_DIR"
}

cmd="${1:-}"; shift || true
case "$cmd" in
  up)        cmd_up ;;
  accounts)  cmd_accounts ;;
  test)      cmd_test "$@" ;;
  package)   cmd_package "$@" ;;
  record)    cmd_record "$@" ;;
  capture)   cmd_capture ;;
  fakes)     fakedevs "$@" ;;
  status)    cmd_status ;;
  ssh)       rssh "$@" ;;
  console)   tail -n 200 -f "$SERIAL" ;;
  env)       live_env "${1:-http}" | sed 's/^/export /' ;;
  stop)      cmd_stop ;;
  reset)     cmd_reset ;;
  destroy)   cmd_destroy ;;
  ""|-h|--help) sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//' ;;
  *) die "unknown command: $cmd (see lab.sh --help)" ;;
esac
