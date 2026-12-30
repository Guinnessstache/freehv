#!/usr/bin/env bash
# Runs inside one lab host's namespaces. Started by lab.sh, not by hand.
set -e
NAME=$1 DIR=$2 SRC=$3 PY=$4
mount --make-rprivate /
hostname "$NAME"
for d in /run /var/lib/libvirt /var/lib/freehv /var/cache/libvirt \
         /var/log/libvirt /etc/libvirt /etc/ssh /root/.ssh; do
  mkdir -p "$DIR$d" "$d"
  case $d in /etc/*) [[ -e $DIR$d/.init ]] || { cp -a $d/. "$DIR$d/"; touch "$DIR$d/.init"; } ;; esac
  mount --bind "$DIR$d" "$d"
done
[[ -d ${SHARED_DISKS:-} ]] && mkdir -p /var/lib/freehv/disks && mount --bind "$SHARED_DISKS" /var/lib/freehv/disks
rm -rf /run/*; mkdir -p /run/sshd /run/libvirt /run/lock
rm -f /etc/ssh/ssh_host_*; ssh-keygen -A >/dev/null
[[ -s $DIR/machine-id ]] || tr -d - </proc/sys/kernel/random/uuid >"$DIR/machine-id"
mount --bind "$DIR/machine-id" /etc/machine-id
cp /etc/hosts "$DIR/hosts"; mount --bind "$DIR/hosts" /etc/hosts
echo 'host_uuid_source = "machine-id"' >/etc/libvirt/libvirtd.conf
printf 'user = "root"\ngroup = "root"\nsecurity_driver = "none"\ncgroup_controllers = []\n' >/etc/libvirt/qemu.conf
# CirrOS polls a cloud metadata address before starting SSH; make it fail fast.
ip addr add 169.254.169.254/32 dev lo
/usr/sbin/sshd
/usr/sbin/virtlogd -d
/usr/sbin/libvirtd -d
for _ in $(seq 60); do virsh uri >/dev/null 2>&1 && break; sleep .5; done
virsh net-define /usr/share/libvirt/networks/default.xml >/dev/null 2>&1 || true
cd "$SRC"
# Stand-ins so tests can "reboot" and "update" a host without touching the real
# machine. A reboot kills everything a real one would and changes the boot ID.
mkdir -p "$DIR/bin"
cat >"$DIR/bin/systemctl" <<SH
#!/bin/bash
if [[ \$1 == restart ]]; then
  pkill -9 -x libvirtd; sleep 1; rm -f /run/libvirtd.pid; /usr/sbin/libvirtd -d; exit
fi
[[ \$1 == reboot ]] || exit 0
touch "$DIR/rebooting"
(sleep 1; pkill -9 qemu-system; pkill -9 -x libvirtd; pkill -9 dnsmasq; pkill -9 virtlogd
 cat /proc/sys/kernel/random/uuid >"$DIR/boot_id"; rm -rf /run/libvirt /run/libvirtd.pid
 ip link del virbr0 2>/dev/null; echo reboot >>"$DIR/actions"; pkill -9 -f "app.py") >/dev/null 2>&1 &
SH
cat >"$DIR/bin/apt-get" <<SH
#!/bin/bash
echo "apt-get \$1" >>"$DIR/actions"
[[ -e $DIR/apt-fails ]] && { echo "simulated failure" >&2; exit 1; }
[[ \$1 == upgrade ]] && { pkill -9 -x libvirtd; sleep 1; rm -f /run/libvirtd.pid; /usr/sbin/libvirtd -d; }
exit 0
SH
cat >"$DIR/bin/journalctl" <<SH
#!/bin/bash
echo "2026-12-30 freehv[1]: Initial admin password:  hunter2secret"
echo "2026-12-30 freehv[1]: GET /ws/console/x?ticket=abcdef123456"
tail -n 50 "$DIR.log"
SH
chmod +x "$DIR"/bin/*; export PATH="$DIR/bin:$PATH"
cat /proc/sys/kernel/random/uuid >"$DIR/boot_id"
mount --bind "$DIR/boot_id" /proc/sys/kernel/random/boot_id

# Restart loop, like systemd. Also keeps bash as PID 1, which has to reap the
# processes libvirt daemonizes.
while :; do
if [[ -e $DIR/rebooting ]]; then
  sleep 3; rm -f /run/virtlogd.pid; mkdir -p /run/libvirt; /usr/sbin/virtlogd -d; /usr/sbin/libvirtd -d
  for _ in $(seq 60); do virsh uri >/dev/null 2>&1 && break; sleep .5; done
  rm -f "$DIR/rebooting"
fi
env FREEHV_BACKEND=kvm FREEHV_DOMAIN_TYPE="${FREEHV_DOMAIN_TYPE:-qemu}" \
  FREEHV_ADMIN_PASSWORD=labpass "$PY" app.py || true
sleep 1
done
