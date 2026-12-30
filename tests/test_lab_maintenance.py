#!/usr/bin/env python3
"""Maintenance mode, auto-start and libvirt restarts, on the hosts from lab.sh.

    sudo ./lab.sh up && sudo python3 test_lab_maintenance.py cirros-disk.img
"""
import os, sys
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_lab.py")).read()
exec(src.split("# --- pairing ---")[0])          # Host, check, a, b


def lease(h, name):
    mac = re.search(r"52:54:00:\S+", h.sh("virsh", "domiflist", name))[0]
    for _ in range(120):
        m = re.search(mac + r".*?(192\.168\.122\.\d+)", h.sh("virsh", "net-dhcp-leases", "default"))
        if m: return m[1]
        time.sleep(2)


def maint(h=None): return (h or a)("GET", "/api/cluster")[1]["maintenance"]
def actions(): return open(f"{LAB}/a/actions").read().split("\n")[:-1] if os.path.exists(f"{LAB}/a/actions") else []


def wait_for(cond, secs=240):
    end = time.time() + secs
    while time.time() < end:
        try:
            if cond(): return True
        except Exception: pass
        time.sleep(1)
    return False


a("POST", "/api/cluster/peers", address=b.ip, password="labpass")
pb = a("GET", "/api/cluster")[1]["peers"][0]
for n in ("mover", "stuck", "off"):
    a("POST", "/api/vms", name=n, memory_mb=128, vcpus=1, disk_gb=1)
    shutil.copyfile(IMG, f"{LAB}/a/var/lib/freehv/disks/{n}.qcow2")
a("POST", "/api/vms/mover/start"); a("POST", "/api/vms/stuck/start")
check("auto-start set", a("POST", "/api/vms/off/autostart", on=True)[0] == 200 and a.vm("off")["autostart"])

# --- libvirt restart under a running console ---
a.sh("/bin/bash", "-c", "pkill -9 -x libvirtd; sleep 1; rm -f /run/libvirtd.pid; /usr/sbin/libvirtd -d; sleep 4")
check("console survives a libvirt restart", a.vm("mover")["state"] == "running")

ip, ip2 = lease(a, "mover"), lease(a, "stuck")
check("guests up", bool(a.wait_guest(ip, "uname")) and bool(a.wait_guest(ip2, "uname")), (ip, ip2))
a.guest(ip, "nohup sh -c 'i=0; while :; do i=$((i+1)); echo $i >/tmp/n; sleep 1; done' >/dev/null 2>&1 &")
check("snapshot pins the second VM", a.job("POST", "/api/vms/stuck/snapshots", name="s")["status"] == "done")

# --- signed calls ---
def post(path, **d): return a("POST", path, **d)
n = b("POST", "/api/cluster/nonce")[1]["nonce"]
check("unsigned call refused", b("POST", "/api/cluster/call", **{"from": pb["id"], "nonce": n, "method": "info", "params": {}, "signature": "x"})[0] == 403)
sign = f"""
import sys, json; sys.path.insert(0, '.')
from cluster import Cluster; from pathlib import Path
import cluster as c, urllib.request
me = json.loads(sys.argv[1]); cl = Cluster(Path('/var/lib/freehv'), lambda: me)
sent = []; real = Cluster._post
Cluster._post = staticmethod(lambda base, path, body, cert, *t: (sent.append((base, path, body)), real(cl, base, path, body, cert))[1])
p = cl.peers()[0]; print(cl.call(p, 'info'))
def again(change):
    base, path, body = sent[-1]
    try: real(cl, base, path, {{**body, **change}}, p['cert']); print('ACCEPTED')
    except Exception as e: print('refused')
again({{}})
fresh = real(cl, p['url'], '/api/cluster/nonce', {{}}, p['cert'])['nonce']; again({{'nonce': fresh}})
"""
hid = json.loads(open(f"{LAB}/b/var/lib/freehv/cluster/peers.json").read())[0]["id"]
out = a.sh(sys.executable, "-c", f"import os; os.chdir({os.path.join(HERE, '../freehv-manager')!r})\n" + sign, json.dumps(hid))
check("signed call works; replay and altered nonce refused", out.split("\n") == ["{'maintenance': False}", "refused", "refused"], out)

# --- full cycle ---
plan = a("GET", f"/api/maintenance/plan/{pb['id']}")[1]
check("plan: one can move, one can't", {v["name"]: v["ok"] for v in plan["vms"]} == {"mover": True, "stuck": False} and not plan["problem"], plan)
check("won't start without consent to shut down", a("POST", "/api/maintenance", peer_id=pb["id"], update=True, reboot=True)[0] == 400 and maint() is None)
n0 = int(a.guest(ip, "cat /tmp/n"))
code, j = a("POST", "/api/maintenance", peer_id=pb["id"], update=True, reboot=True, shutdown_blocked=True)
check("maintenance starts", code == 202, j)
check("VMs can't be started meanwhile", a("POST", "/api/vms/off/start")[0] == 400)
check("host updated, then rebooted", wait_for(lambda: actions() == ["apt-get update", "apt-get upgrade", "reboot"]), actions())
check("moved VM is on b during the reboot", b.vm("mover")["state"] == "running")
check("maintenance finishes by itself", wait_for(lambda: maint() is None and a.vm("mover")), None)
check("moved VM is back and running", a.vm("mover")["state"] == "running" and b.vm("mover") is None)
n1 = int(a.wait_guest(ip, "cat /tmp/n", 60) or 0)
check("…and never rebooted", n1 > n0, (n0, n1))
check("shut-down VM was started again, snapshot kept", a.vm("stuck")["state"] == "running" and a.vm("stuck")["snapshots"] == 1)
check("auto-start VM came up with the host", a.vm("off")["state"] == "running")

# --- update failure ---
a("POST", "/api/vms/stuck/force-off"); a("POST", "/api/vms/off/force-off")
open(f"{LAB}/a/apt-fails", "w").close(); before = actions().count("reboot")
a("POST", "/api/maintenance", peer_id=pb["id"], update=True, reboot=True)
check("failed update stops and waits", wait_for(lambda: maint()["phase"] == "stopped"), maint())
check("…without rebooting", actions().count("reboot") == before)
check("…with the VM safe on b", b.vm("mover")["state"] == "running")
r = b("GET", f"/api/vms/mover/migrate/{hid}")
check("b won't send VMs to a host in maintenance", r[0] == 400 and "maintenance" in r[1]["error"], r)
os.unlink(f"{LAB}/a/apt-fails")
check("bring VMs back", a.job("POST", "/api/maintenance/return")["status"] == "done" and a.vm("mover")["state"] == "running" and maint() is None)

# --- hold, and peer trouble on return ---
j = a.job("POST", "/api/maintenance", peer_id=pb["id"], update=False, reboot=False)
check("hold mode empties the host", j["status"] == "done" and maint()["phase"] == "holding" and a.vm("mover") is None, j["message"])
a.sh("pkill", "-9", "-f", "app.py", ok=False)
check("hold survives a FreeHV restart", wait_for(lambda: Host("a", a.ip) and True) and True)
a = Host("a", a.ip)
check("…state intact", maint()["phase"] == "holding" and maint()["moved"] == ["mover"])
check("brought back", a.job("POST", "/api/maintenance/return")["status"] == "done")
n2 = int(a.wait_guest(ip, "cat /tmp/n", 60) or 0)
check("same guest run after all those moves", n2 > n1, (n1, n2))

# --- cancel ---
a.sh("virsh", "migrate-setspeed", "mover", "2")
code, j = a("POST", "/api/maintenance", peer_id=pb["id"], update=True, reboot=True)
time.sleep(3); a("POST", f"/api/jobs/{j['id']}/cancel")
check("cancel stops it", wait_for(lambda: maint()["phase"] == "stopped", 60), maint())
check("VM still here", a.vm("mover")["state"] == "running")
check("end without moving", a("DELETE", "/api/maintenance")[0] == 200 and maint() is None)
print(f"\n{passed} checks passed")
