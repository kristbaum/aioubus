#!/usr/bin/env bash
# fakedevs.sh - generate fake LAN and Wi-Fi devices against the OpenWrt test VM (see lab.sh)
#
# LAN fakes:   network namespaces on the host bridge (br-owrt). Depending on their
#              profile (see the device table) they take a DHCP lease or use a fixed
#              address, and a keepalive ping keeps them in the router's ARP table.
# Wi-Fi fakes: station interfaces on mac80211_hwsim radios inside the VM,
#              configured via ssh + uci, so they show up in hostapd get_clients.
#
# Usage (run as root, e.g. via sudo):
#   fakedevs.sh setup                    push Wi-Fi station configs to the router
#   fakedevs.sh up   <name|all|lan|wifi>
#   fakedevs.sh down <name|all|lan|wifi> [--hard]
#   fakedevs.sh sleep <name|lan>       lan only: link down, keeps address and lease; `up` wakes it
#   fakedevs.sh churn [interval_s] [rounds]   randomly toggle "mobile" devices (rounds 0 = forever)
#   fakedevs.sh wait [timeout_s]         wait until every Wi-Fi fake that is up has associated
#   fakedevs.sh status
#   fakedevs.sh list
#   fakedevs.sh expect <lan|fixed|wifi>  print "mac=name,..." of fakes that are up (no root needed)
#   fakedevs.sh cleanup                  remove all fakes and router-side config
#
# Settings come from lab.env (ROUTER, BRIDGE, SSID, PSK, LAB_NET, LAB_DIR);
# SSH_KEY, SSH_PORT and STATIC_NET can be overridden as well.

set -uo pipefail

# shellcheck source=lab.env
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lab.env"
SSH_PORT="${SSH_PORT:-22}"
STATIC_NET="${STATIC_NET:-$LAB_NET}"   # fallback if no DHCP client is available
SSH_KEY="${SSH_KEY:-$LAB_DIR/id_ed25519}"   # created by lab.sh
STATE_DIR="/run/fakedevs"

# ---------------------------------------------------------------------------
# Device table
#   name | medium (lan|wifi) | MAC | role (static|mobile) | profile | description
# Wi-Fi devices are assigned radio1..radio7 in table order (radio0 is the AP).
# MACs starting with 02: are locally administered, like phones with randomized MACs.
#
# Profiles (lan only; Wi-Fi fakes are stations on the router and take no address):
#   dhcp            DHCP lease, sends its hostname
#   dhcp-noname     DHCP lease, sends no hostname (many IoT devices)
#   fixed-ip        address set on the device, outside the DHCP pool; no lease, no name
#   fixed-ip-named  fixed-ip, named on the router under DHCP and DNS > Hostnames
#   ...,quiet       pings the router every 10 min instead of every 5 s, so its
#                   neighbour entry goes STALE while it is still there
# ---------------------------------------------------------------------------
DEVICES=(
  "nas|lan|00:11:32:a1:00:01|static|dhcp|Synology NAS"
  "hue-bridge|lan|00:17:88:a1:00:02|static|dhcp|Philips Hue bridge"
  "raspberrypi|lan|dc:a6:32:a1:00:03|static|dhcp|Raspberry Pi 4"
  "sonos-wired|lan|00:0e:58:a1:00:04|static|dhcp|Sonos speaker"
  "desktop|lan|02:00:00:a1:00:05|mobile|dhcp|Desktop PC (sleeps)"
  "printer|lan|00:80:77:a1:00:06|static|fixed-ip|Network printer (fixed IP)"
  "homeserver|lan|02:00:00:a1:00:07|static|fixed-ip-named|Home server (fixed IP, named on the router)"
  "ipcam|lan|9c:8e:cd:a1:00:08|static|dhcp-noname|PoE camera (no DHCP hostname)"
  "tv|lan|a8:23:fe:a1:00:09|static|dhcp,quiet|Smart TV in standby"
  "iphone|wifi|f0:18:98:b2:00:01|mobile|-|iPhone (fixed MAC)"
  "android|wifi|02:5a:3c:b2:00:02|mobile|-|Android phone (randomized MAC)"
  "laptop|wifi|02:00:00:b2:00:03|mobile|-|Laptop"
  "esp32-sensor|wifi|24:0a:c4:b2:00:04|static|-|ESP32 sensor"
  "nest-thermostat|wifi|18:b4:30:b2:00:05|static|-|Nest thermostat"
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
die()  { echo "error: $*" >&2; exit 1; }
log()  { printf '%s  %s\n' "$(date +%T)" "$*"; }

field() { # field <record> <index 1..6>
  echo "$1" | cut -d'|' -f"$2"
}

addressing_of() { # dhcp | dhcp-noname | fixed-ip | fixed-ip-named
  field "$(record_of "$1")" 5 | cut -d, -f1
}

is_quiet() { [[ ",$(field "$(record_of "$1")" 5)," == *,quiet,* ]]; }

fixed_ip_of() { # below dnsmasq's default pool (.100-.249), as people set them
  echo "$STATIC_NET.$((50 + $(index_of "$1")))"
}

record_of() {
  local r
  for r in "${DEVICES[@]}"; do
    [[ "$(field "$r" 1)" == "$1" ]] && { echo "$r"; return 0; }
  done
  return 1
}

index_of() { # position of device in table (0-based)
  local i
  for i in "${!DEVICES[@]}"; do
    [[ "$(field "${DEVICES[$i]}" 1)" == "$1" ]] && { echo "$i"; return 0; }
  done
  return 1
}

wifi_radio_of() { # radioN for a wifi device, by order among wifi devices
  local n=0 r
  for r in "${DEVICES[@]}"; do
    [[ "$(field "$r" 2)" == "wifi" ]] || continue
    n=$((n + 1))
    [[ "$(field "$r" 1)" == "$1" ]] && { echo "radio$n"; return 0; }
  done
  return 1
}

uci_name() { echo "fake_${1//-/_}"; }

select_names() { # expand all|lan|wifi|<name>
  local sel="$1" r
  for r in "${DEVICES[@]}"; do
    local n m
    n="$(field "$r" 1)"; m="$(field "$r" 2)"
    case "$sel" in
      all) echo "$n" ;;
      lan|wifi) [[ "$m" == "$sel" ]] && echo "$n" ;;
      *) [[ "$n" == "$sel" ]] && echo "$n" ;;
    esac
  done
}

rssh() {
  local opts=(-p "$SSH_PORT" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
              -o LogLevel=ERROR -o ConnectTimeout=5 -o BatchMode=yes)
  [[ -f "$SSH_KEY" ]] && opts+=(-i "$SSH_KEY")
  ssh "${opts[@]}" "root@$ROUTER" "$@"
}

need_root() { [[ $EUID -eq 0 ]] || die "run as root (sudo $0 ...)"; }

dhcp_client() {
  if command -v busybox >/dev/null && grep -qx udhcpc < <(busybox --list); then echo udhcpc
  elif command -v dhclient >/dev/null; then echo dhclient
  else echo none
  fi
}

write_udhcpc_script() {
  cat > "$STATE_DIR/udhcpc.sh" <<'EOF'
#!/bin/sh
case "$1" in
  deconfig) ip addr flush dev "$interface" ;;
  bound|renew)
    ip addr flush dev "$interface"
    ip addr add "$ip/${mask:-24}" dev "$interface"
    [ -n "$router" ] && ip route replace default via "${router%% *}" dev "$interface"
    ;;
esac
EOF
  chmod +x "$STATE_DIR/udhcpc.sh"
}

# ---------------------------------------------------------------------------
# lan devices
# ---------------------------------------------------------------------------
lan_up() {
  local name="$1" rec mac idx ns veth client ip addressing
  rec="$(record_of "$name")"; mac="$(field "$rec" 3)"
  idx="$(index_of "$name")"; ns="fd-$name"; veth="fdv$idx"
  addressing="$(addressing_of "$name")"

  if lan_is_asleep "$name"; then lan_wake "$name"; return; fi
  if grep -qw "$ns" < <(ip netns list); then log "$name already up"; return; fi

  ip netns add "$ns"
  ip link add "$veth" type veth peer name eth0 netns "$ns"
  ip link set "$veth" master "$BRIDGE" up
  ip -n "$ns" link set lo up
  ip -n "$ns" link set eth0 address "$mac"
  ip -n "$ns" link set eth0 up

  client="$(dhcp_client)"
  [[ "$addressing" == fixed-ip* ]] && client=fixed
  case "$client" in
    udhcpc)
      local opts=()
      [[ "$addressing" == dhcp-noname ]] || opts=(-x "hostname:$name")
      # Stays running after the first lease (no -q) and renews it, like a
      # real client; `down` stops it with the namespace.
      ip netns exec "$ns" busybox udhcpc -i eth0 -n -t 5 \
        "${opts[@]}" -s "$STATE_DIR/udhcpc.sh" >/dev/null 2>&1 \
        || log "$name: no DHCP lease"
      ;;
    dhclient)
      if [[ "$addressing" == dhcp-noname ]]; then : > "$STATE_DIR/$name.dhclient.conf"
      else printf 'send host-name "%s";\n' "$name" > "$STATE_DIR/$name.dhclient.conf"
      fi
      ip netns exec "$ns" dhclient -1 -cf "$STATE_DIR/$name.dhclient.conf" \
        -pf "$STATE_DIR/$name.dhclient.pid" -lf "$STATE_DIR/$name.leases" eth0 \
        >/dev/null 2>&1 || log "$name: no DHCP lease"
      ;;
    fixed)
      ip="$(fixed_ip_of "$name")"
      ip -n "$ns" addr add "$ip/24" dev eth0
      ip -n "$ns" route replace default via "$ROUTER" dev eth0
      [[ "$addressing" == fixed-ip-named ]] && name_on_router "$name" "$ip"
      ;;
    none)
      ip="$STATIC_NET.$((200 + idx))"
      ip -n "$ns" addr add "$ip/24" dev eth0
      log "$name: no DHCP client on host, using static $ip (ARP only, no lease)"
      ;;
  esac

  start_keepalive "$name"
  ip="$(ip -n "$ns" -4 -o addr show dev eth0 | awk '{print $4}' | cut -d/ -f1)"
  log "UP    lan  $name  $mac  ${ip:-no-ip}  ($(field "$rec" 5))"
}

start_keepalive() { # pings keep the router's neighbour entry fresh, like real traffic
  local name="$1" interval=5
  is_quiet "$name" && interval=600
  ip netns exec "fd-$name" sh -c "while :; do ping -c1 -W1 $ROUTER >/dev/null 2>&1; sleep $interval; done" \
    </dev/null >/dev/null 2>&1 &
  echo $! > "$STATE_DIR/$name.pid"
}

stop_keepalive() {
  if [[ -f "$STATE_DIR/$1.pid" ]]; then
    kill "$(cat "$STATE_DIR/$1.pid")" 2>/dev/null
    rm -f "$STATE_DIR/$1.pid"
  fi
}

name_on_router() { # name ip: a LuCI "Hostnames" entry, which dnsmasq serves forward and reverse
  local sec; sec="$(uci_name "$1")"
  rssh "uci set dhcp.$sec=domain; uci set dhcp.$sec.name='$1'; uci set dhcp.$sec.ip='$2'; \
        uci commit dhcp; service dnsmasq reload" || log "$1: could not name it on the router"
}

# Asleep: the link is down but the device has not left. It keeps its address
# and lease, stops answering, and the router's entry goes STALE, then FAILED
# once the router probes it.
lan_sleep() {
  local name="$1"
  grep -qw "fd-$name" < <(ip netns list) || { log "$name is not up"; return; }
  lan_is_asleep "$name" && return
  stop_keepalive "$name"
  ip -n "fd-$name" link set eth0 down
  touch "$STATE_DIR/$name.asleep"
  log "SLEEP lan  $name  $(field "$(record_of "$name")" 3)"
}

lan_wake() {
  local name="$1"
  rm -f "$STATE_DIR/$name.asleep"
  ip -n "fd-$name" link set eth0 up
  ip -n "fd-$name" route replace default via "$ROUTER" dev eth0 2>/dev/null
  start_keepalive "$name"
  log "WAKE  lan  $name  $(field "$(record_of "$name")" 3)"
}

lan_is_asleep() { [[ -f "$STATE_DIR/$1.asleep" ]]; }

lan_down() {
  local name="$1" hard="$2"
  local ns="fd-$name" rec mac
  rec="$(record_of "$name")"; mac="$(field "$rec" 3)"

  stop_keepalive "$name"
  rm -f "$STATE_DIR/$name.asleep"
  [[ -f "$STATE_DIR/$name.dhclient.pid" ]] && kill "$(cat "$STATE_DIR/$name.dhclient.pid")" 2>/dev/null
  rm -f "$STATE_DIR/$name".dhclient.* "$STATE_DIR/$name.leases"

  if grep -qw "$ns" < <(ip netns list); then
    ip netns pids "$ns" 2>/dev/null | xargs -r kill 2>/dev/null
    ip netns del "$ns"     # takes the veth pair with it
  fi

  if [[ "$hard" == 1 ]]; then
    rssh "ip neigh show dev br-lan | grep -i '$mac' | awk '{print \$1}' | \
          while read a; do ip neigh del \$a dev br-lan; done" 2>/dev/null
  fi
  log "DOWN  lan  $name  $mac$([[ $hard == 1 ]] && echo '  (neighbour flushed)')"
}

lan_is_up() { grep -qw "fd-$1" < <(ip netns list) && ! lan_is_asleep "$1"; }

# ---------------------------------------------------------------------------
# Wi-Fi devices (station interfaces on hwsim radios inside the VM)
# ---------------------------------------------------------------------------
wifi_setup() {
  local r name mac radio sec script=""
  for r in "${DEVICES[@]}"; do
    [[ "$(field "$r" 2)" == "wifi" ]] || continue
    name="$(field "$r" 1)"; mac="$(field "$r" 3)"
    radio="$(wifi_radio_of "$name")"; sec="$(uci_name "$name")"
    script+="
uci -q get wireless.$radio >/dev/null || { echo 'missing $radio (load mac80211_hwsim radios=8)'; exit 1; }
uci set wireless.$radio.disabled='1'
uci set wireless.$radio.band='2g'
uci set wireless.$radio.channel='1'
uci set wireless.$radio.htmode='HT20'
uci set wireless.$radio.country='US'
uci -q delete wireless.default_$radio
uci -q delete wireless.$sec
uci set wireless.$sec=wifi-iface
uci set wireless.$sec.device='$radio'
uci set wireless.$sec.mode='sta'
uci set wireless.$sec.ssid='$SSID'
uci set wireless.$sec.encryption='psk2'
uci set wireless.$sec.key='$PSK'
uci set wireless.$sec.macaddr='$mac'
"
  done
  script+="uci commit wireless; wifi"
  rssh "$script" || die "router setup failed"
  log "router: Wi-Fi station configs written (all start disabled)"
}

wifi_up() {
  local name="$1" radio mac
  radio="$(wifi_radio_of "$name")"; mac="$(field "$(record_of "$name")" 3)"
  rssh "uci set wireless.$radio.disabled='0'; uci commit wireless; wifi up $radio" \
    || { log "$name: ssh failed"; return; }
  log "UP    wifi   $name  $mac  ($radio)"
}

wifi_down() {
  local name="$1" hard="$2" radio mac
  radio="$(wifi_radio_of "$name")"; mac="$(field "$(record_of "$name")" 3)"
  local cmd="wifi down $radio; uci set wireless.$radio.disabled='1'; uci commit wireless"
  [[ "$hard" == 1 ]] && cmd+="; ip neigh show dev br-lan | grep -i '$mac' | awk '{print \$1}' | while read a; do ip neigh del \$a dev br-lan; done"
  rssh "$cmd" || { log "$name: ssh failed"; return; }
  log "DOWN  wifi   $name  $mac  ($radio)"
}

wifi_is_up() {
  local radio; radio="$(wifi_radio_of "$1")"
  [[ "$(rssh "uci -q get wireless.$radio.disabled" 2>/dev/null)" == "0" ]]
}

# ---------------------------------------------------------------------------
# dispatch
# ---------------------------------------------------------------------------
dev_up() {
  case "$(field "$(record_of "$1")" 2)" in
    lan) lan_up "$1" ;; wifi) wifi_up "$1" ;;
  esac
}
dev_down() {
  case "$(field "$(record_of "$1")" 2)" in
    lan) lan_down "$1" "$2" ;; wifi) wifi_down "$1" "$2" ;;
  esac
}
dev_sleep() {
  case "$(field "$(record_of "$1")" 2)" in
    lan) lan_sleep "$1" ;; wifi) log "$1: Wi-Fi fakes cannot sleep, use down" ;;
  esac
}
dev_is_up() {
  case "$(field "$(record_of "$1")" 2)" in
    lan) lan_is_up "$1" ;; wifi) wifi_is_up "$1" ;;
  esac
}

cmd_list() {
  printf '%-16s %-6s %-18s %-7s %-20s %s\n' NAME MEDIUM MAC ROLE PROFILE DESCRIPTION
  local r
  for r in "${DEVICES[@]}"; do
    IFS='|' read -r n m mac role profile desc <<< "$r"
    printf '%-16s %-6s %-18s %-7s %-20s %s\n' "$n" "$m" "$mac" "$role" "$profile" "$desc"
  done
}

cmd_status() {
  echo "== fake devices (host view) =="
  local r n state
  for r in "${DEVICES[@]}"; do
    n="$(field "$r" 1)"
    if dev_is_up "$n"; then state=UP
    elif [[ "$(field "$r" 2)" == lan ]] && lan_is_asleep "$n"; then state=asleep
    else state=down; fi
    printf '  %-16s %-6s %-18s %s\n' "$n" "$(field "$r" 2)" "$(field "$r" 3)" "$state"
  done
  echo
  echo "== router: hostapd associations (ubus) =="
  rssh 'for o in $(ubus list "hostapd.*"); do echo "  $o"; ubus call $o get_clients | jsonfilter -e "@.clients" | sed "s/^/    /"; done' \
    || echo "  (ssh failed)"
  echo
  echo "== router: DHCP leases =="
  rssh 'cat /tmp/dhcp.leases' | sed 's/^/  /'
  echo
  echo "== router: neighbours on br-lan =="
  rssh 'ip neigh show dev br-lan' | sed 's/^/  /'
}

associated_macs() { # all station MACs across hostapd objects, one per line
  rssh 'for o in $(ubus list "hostapd.*"); do ubus call $o get_clients | jsonfilter -e "@.clients" ; done' \
    2>/dev/null | grep -oiE '"([0-9a-f]{2}:){5}[0-9a-f]{2}"' | tr -d '"' | tr 'A-F' 'a-f'
}

cmd_wait() {
  local timeout="${1:-60}" deadline r n mac missing
  deadline=$((SECONDS + timeout))
  while :; do
    missing=()
    local assoc; assoc="$(associated_macs)"
    for r in "${DEVICES[@]}"; do
      [[ "$(field "$r" 2)" == "wifi" ]] || continue
      n="$(field "$r" 1)"; mac="$(field "$r" 3)"
      wifi_is_up "$n" || continue
      grep -qx "$mac" <<< "$assoc" || missing+=("$n")
    done
    (( ${#missing[@]} == 0 )) && { log "all Wi-Fi fakes that are up are associated"; return 0; }
    (( SECONDS < deadline )) || die "not associated after ${timeout}s: ${missing[*]}"
    sleep 2
  done
}

# mac=name pairs of the fakes that are up, per kind:
#   lan  lan DHCP clients; name is empty for dhcp-noname
#   fixed  lan fixed-IP devices; name is empty unless named on the router
#   wifi   Wi-Fi stations
cmd_expect() {
  local kind="$1" r n a name out=()
  for r in "${DEVICES[@]}"; do
    n="$(field "$r" 1)"; name="$n"
    case "$(field "$r" 2)" in
      wifi) [[ "$kind" == wifi ]] || continue ;;
      lan)
        a="$(addressing_of "$n")"
        if [[ "$a" == fixed-ip* ]]; then [[ "$kind" == fixed ]] || continue
        else [[ "$kind" == lan ]] || continue
        fi
        [[ "$a" == dhcp-noname || "$a" == fixed-ip ]] && name=""
        ;;
    esac
    dev_is_up "$n" && out+=("$(field "$r" 3)=$name")
  done
  local IFS=,; echo "${out[*]}"
}

cmd_churn() {
  local interval="${1:-30}" rounds="${2:-0}" i=0 mobiles=() r n
  for r in "${DEVICES[@]}"; do
    [[ "$(field "$r" 4)" == "mobile" ]] && mobiles+=("$(field "$r" 1)")
  done
  (( ${#mobiles[@]} )) || die "no devices with role 'mobile'"
  log "churn: ${#mobiles[@]} mobile devices, every ${interval}s, rounds=${rounds:-forever}"
  trap 'log "churn stopped"; exit 0' INT TERM
  while (( rounds == 0 || i < rounds )); do
    n="${mobiles[RANDOM % ${#mobiles[@]}]}"
    if dev_is_up "$n"; then
      # lan devices also fall asleep; of the rest, half of the departures
      # are "hard" so both fast and slow expiry get exercised
      if [[ "$(field "$(record_of "$n")" 2)" == lan ]] && (( RANDOM % 3 == 0 )); then
        dev_sleep "$n"
      else
        dev_down "$n" $((RANDOM % 2))
      fi
    else
      dev_up "$n"
    fi
    i=$((i + 1))
    sleep "$interval"
  done
}

cmd_cleanup() {
  local r n
  for r in "${DEVICES[@]}"; do
    n="$(field "$r" 1)"
    [[ "$(field "$r" 2)" == "lan" ]] && lan_down "$n" 1 >/dev/null
  done
  local script=""
  for r in "${DEVICES[@]}"; do
    n="$(field "$r" 1)"
    [[ "$(field "$r" 5)" == fixed-ip-named* ]] && script+="uci -q delete dhcp.$(uci_name "$n");"
  done
  rssh "$script uci commit dhcp; service dnsmasq reload" && log "router: Hostnames entries removed"
  script=""
  for r in "${DEVICES[@]}"; do
    [[ "$(field "$r" 2)" == "wifi" ]] || continue
    n="$(field "$r" 1)"
    script+="wifi down $(wifi_radio_of "$n") 2>/dev/null; uci -q delete wireless.$(uci_name "$n"); uci set wireless.$(wifi_radio_of "$n").disabled='1';"
  done
  rssh "$script uci commit wireless; wifi" && log "router: Wi-Fi fakes removed"
  rm -rf "$STATE_DIR"
  log "cleanup done"
}

main() {
  local cmd="${1:-}"; shift || true
  case "$cmd" in
    list) cmd_list; return ;;
    expect)
      [[ "${1:-}" =~ ^(lan|fixed|wifi)$ ]] || die "usage: expect <lan|fixed|wifi>"
      cmd_expect "$1"; return ;;
    ""|-h|--help) sed -n '2,24p' "$0"; return ;;
  esac

  need_root
  mkdir -p "$STATE_DIR"
  write_udhcpc_script
  ip link show "$BRIDGE" >/dev/null 2>&1 || die "bridge $BRIDGE not found"

  local hard=0 a args=()
  for a in "$@"; do [[ "$a" == "--hard" ]] && hard=1 || args+=("$a"); done

  case "$cmd" in
    setup)   wifi_setup ;;
    up)      for n in $(select_names "${args[0]:-all}"); do dev_up "$n"; done ;;
    down)    for n in $(select_names "${args[0]:-all}"); do dev_down "$n" "$hard"; done ;;
    sleep)   for n in $(select_names "${args[0]:-lan}"); do dev_sleep "$n"; done ;;
    wait)    cmd_wait "${args[0]:-60}" ;;
    churn)   cmd_churn "${args[0]:-30}" "${args[1]:-0}" ;;
    status)  cmd_status ;;
    cleanup) cmd_cleanup ;;
    *) die "unknown command: $cmd" ;;
  esac
}

main "$@"
