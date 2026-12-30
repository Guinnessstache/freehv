#!/usr/bin/env bash
# Two real FreeHV hosts on one Linux machine, for testing migration.
#
#   sudo ./lab.sh up        hosts at https://10.77.0.1:5443 and https://10.77.0.2:5443
#   sudo ./lab.sh down
#   sudo ./lab.sh exec a virsh list --all
#
# Each host gets its own namespaces, libvirtd, sshd and FreeHV daemon. Guests
# run in software emulation unless FREEHV_DOMAIN_TYPE=kvm. The admin password
# is "labpass". SHARED_DISKS=/some/dir gives both hosts the same disk pool.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAB=${FREEHV_LAB:-/tmp/freehv-lab}
PY=${PYTHON:-/usr/bin/python3}

down(){
  for n in a b; do
    [[ -f $LAB/$n.pid ]] && kill -9 "$(cat "$LAB/$n.pid")" 2>/dev/null || true
    ip link del "fhv$n" 2>/dev/null || true
    ip netns del "fhv-$n" 2>/dev/null || true
  done
  ip link del fhvbr0 2>/dev/null || true
  sleep 1
  rm -rf "$LAB"
}

case ${1:-} in
up)
  down; mkdir -p "$LAB"
  ip link add fhvbr0 type bridge; ip addr add 10.77.0.254/24 dev fhvbr0; ip link set fhvbr0 up
  i=1
  for n in a b; do
    ip netns add "fhv-$n"
    ip link add "fhv$n" type veth peer name eth0 netns "fhv-$n"
    ip link set "fhv$n" master fhvbr0 up
    ip -n "fhv-$n" link set lo up
    ip -n "fhv-$n" addr add "10.77.0.$i/24" dev eth0
    ip -n "fhv-$n" link set eth0 up
    ip -n "fhv-$n" route add default via 10.77.0.254
    mkdir -p "$LAB/$n"
    setsid ip netns exec "fhv-$n" unshare --mount --uts --ipc --pid --fork --mount-proc \
      bash "$HERE/node.sh" "host-$n" "$LAB/$n" "$HERE/../freehv-manager" "$PY" \
      >"$LAB/$n.log" 2>&1 </dev/null &
    for _ in $(seq 50); do
      P=$(pgrep -f "^bash $HERE/node.sh host-$n" | while read -r p; do
        [[ $(ip netns identify "$p") == "fhv-$n" ]] && echo "$p"; done | head -1 || true)
      if [[ -n $P ]]; then break; fi; sleep .1
    done
    echo "$P" >"$LAB/$n.pid"
    i=$((i+1))
  done
  for ip in 10.77.0.1 10.77.0.2; do
    for _ in $(seq 60); do curl --noproxy "*" -kso /dev/null "https://$ip:5443/login" && break; sleep .5; done
    curl --noproxy "*" -ksfo /dev/null "https://$ip:5443/login" || { echo "$ip didn't start; see $LAB/*.log" >&2; exit 1; }
  done
  echo "up: https://10.77.0.1:5443  https://10.77.0.2:5443" ;;
down) down ;;
exec) n=$2; shift 2; exec nsenter -t "$(cat "$LAB/$n.pid")" -m -u -i -n -p "$@" ;;
*) sed -n '2,12p' "$0"; exit 1 ;;
esac
