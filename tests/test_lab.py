#!/usr/bin/env python3
"""End-to-end snapshot and migration test against the two hosts from lab.sh.

    sudo ./lab.sh up && sudo python3 test_lab.py cirros-disk.img

Drives the public HTTP API only (plus virsh to look at results), with a real
CirrOS guest that keeps a counter in memory. Needs sshpass.
"""
import http.cookiejar, json, os, re, shutil, ssl, subprocess, sys, time
import urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
LAB = os.environ.get("FREEHV_LAB", "/tmp/freehv-lab")
IMG = sys.argv[1]
passed = 0


def check(label, cond, detail=""):
    global passed
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail else ""), flush=True)
    if not cond:
        sys.exit(1)
    passed += 1


class Host:
    def __init__(self, n, ip):
        self.n, self.ip = n, ip
        self.o = urllib.request.build_opener(urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl._create_unverified_context()),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar(
                policy=http.cookiejar.DefaultCookiePolicy(strict_ns_domain=0))))
        assert self("POST", "/api/login", password="labpass")[0] == 200

    def __call__(self, method, path, /, **body):
        req = urllib.request.Request(f"https://{self.ip}:5443{path}", method=method,
            data=json.dumps(body).encode() if method == "POST" else None,
            headers={"Content-Type": "application/json"})
        try:
            with self.o.open(req, timeout=90) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def job(self, method, path, /, **body):
        code, j = self(method, path, **body)
        if code != 202:
            return {"status": "refused", "message": j.get("error")}
        while True:
            cur = next(x for x in self("GET", "/api/jobs")[1] if x["id"] == j["id"])
            if cur["status"] != "running":
                return cur
            time.sleep(.3)

    def sh(self, *cmd, ok=True):
        r = subprocess.run([f"{HERE}/lab.sh", "exec", self.n, *cmd], capture_output=True, text=True)
        if ok and r.returncode:
            raise RuntimeError(f"{cmd}: {r.stderr}")
        return r.stdout.strip()

    def vm(self, name):
        return next((v for v in self("GET", "/api/vms")[1] if v["name"] == name), None)

    def disk(self, name):
        return os.path.exists(f"{LAB}/{self.n}/var/lib/freehv/disks/{name}.qcow2")

    def guest(self, ip, cmd):
        return self.sh("sshpass", "-p", "gocubsgo", "ssh", "-o", "StrictHostKeyChecking=no", "-o",
            "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5",
            f"cirros@{ip}", cmd, ok=False)

    def wait_guest(self, ip, cmd, secs=240):
        end = time.time() + secs
        while time.time() < end:
            out = self.guest(ip, cmd)
            if out:
                return out
            time.sleep(2)
        return ""


a, b = Host("a", "10.77.0.1"), Host("b", "10.77.0.2")

# --- pairing ---
check("pairing with a wrong password is refused",
      "incorrect" in a("POST", "/api/cluster/peers", address=b.ip, password="nope")[1]["error"])
code, r = a("POST", "/api/cluster/peers", address=b.ip, password="labpass")
check("hosts pair", code == 200, r)
pb = a("GET", "/api/cluster")[1]["peers"][0]
check("peer shows online", pb["online"] is True, pb)
b("GET", "/api/cluster"); time.sleep(3)
pa = b("GET", "/api/cluster")[1]["peers"][0]
check("pairing works in both directions", pa["online"] is True, pa.get("error"))
key = ["-i", "/var/lib/freehv/cluster/id_ed25519", "-o", "BatchMode=yes"]
out = a.sh("timeout", "5", "ssh", *key, f"root@{b.ip}", "id", ok=False)
check("peer key can't run commands", "uid=" not in out)

# --- snapshots, running ---
check("bad VM name refused", a("POST", "/api/vms", name="../x")[0] == 400)
code, r = a("POST", "/api/vms", name="t1", memory_mb=128, vcpus=1, disk_gb=1)
check("VM created", code == 201, r)
shutil.copyfile(IMG, f"{LAB}/a/var/lib/freehv/disks/t1.qcow2")
check("VM starts", a("POST", "/api/vms/t1/start")[0] == 200)
ip = ""
for _ in range(120):
    m = re.search(r"(192\.168\.122\.\d+)", a.sh("virsh", "net-dhcp-leases", "default"))
    if m:
        ip = m[1]; break
    time.sleep(2)
check("guest got an address", bool(ip), ip)
check("guest reachable", bool(a.wait_guest(ip, "uname -r")))
a.guest(ip, "nohup sh -c 'i=0; while :; do i=$((i+1)); echo $i >/tmp/n; sleep 1; done' >/dev/null 2>&1 &")
a.guest(ip, "echo before >~/f; sync")
time.sleep(3)

j = a.job("POST", "/api/vms/t1/snapshots", name="live1", description="a <b> & c")
check("snapshot of running VM", j["status"] == "done", j["message"])
snap = a("GET", "/api/vms/t1/snapshots")[1][0]
check("snapshot listed with memory", snap["with_memory"] and snap["description"] == "a <b> & c", snap)
n_snap = int(a.wait_guest(ip, "cat /tmp/n"))
a.guest(ip, "echo after >~/f; sync"); time.sleep(8)
n_late = int(a.guest(ip, "cat /tmp/n"))
j = a.job("POST", "/api/vms/t1/snapshots/live1/revert")
check("revert running VM", j["status"] == "done", j["message"])
n_back = int(a.wait_guest(ip, "cat /tmp/n"))
check("memory went back in time and kept running", n_back < n_late and n_back >= n_snap - 3, (n_snap, n_late, n_back))
check("disk went back in time", a.guest(ip, "cat ~/f") == "before")

# --- live migration ---
plan = a("GET", f"/api/vms/t1/migrate/{pb['id']}")[1]
check("live move blocked by snapshot", not plan["ok"] and any("snapshot" in c["text"] for c in plan["checks"]))
check("snapshot deleted", a.job("DELETE", "/api/vms/t1/snapshots/live1")["status"] == "done")
plan = a("GET", f"/api/vms/t1/migrate/{pb['id']}")[1]
for c in plan["checks"]:
    print("     ", c["level"], c["text"])
check("preflight passes", plan["ok"] and plan["mode"] == "live" and not plan["shared_storage"])
n0 = int(a.guest(ip, "cat /tmp/n"))
a.guest(ip, "echo moved >~/f; sync")

code, j = a("POST", f"/api/vms/t1/migrate/{pb['id']}")
check("busy VM can't be powered off", a("POST", "/api/vms/t1/force-off")[0] == 400)
check("cancel accepted", a("POST", f"/api/jobs/{j['id']}/cancel")[0] == 200)
while True:
    cur = next(x for x in a("GET", "/api/jobs")[1] if x["id"] == j["id"])
    if cur["status"] != "running": break
    time.sleep(.2)
check("cancelled move leaves VM here", cur["status"] == "cancelled" and a.vm("t1")["state"] == "running", cur["message"])
check("nothing left on destination", not b.disk("t1") and b.vm("t1") is None)

j = a.job("POST", f"/api/vms/t1/migrate/{pb['id']}")
check("live migration a→b", j["status"] == "done", j["message"])
check("gone from a, with its disk", a.vm("t1") is None and not a.disk("t1"))
check("running on b, with its disk", b.vm("t1")["state"] == "running" and b.disk("t1"))
n1 = int(b.wait_guest(ip, "cat /tmp/n", 60) or 0)
check("guest never rebooted", n1 > n0, (n0, n1))
check("disk writes came along", b.guest(ip, "cat ~/f") == "moved")
check("console available on b", b("GET", "/api/vms/t1/console-info")[1]["available"])
j = b.job("POST", f"/api/vms/t1/migrate/{pa['id']}")
check("live migration back b→a", j["status"] == "done", j["message"])
n2 = int(a.wait_guest(ip, "cat /tmp/n", 60) or 0)
check("guest still the same run", n2 > n1, (n1, n2))

# --- cold migration with snapshots ---
check("snapshot again", a.job("POST", "/api/vms/t1/snapshots", name="live2")["status"] == "done")
a("POST", "/api/vms/t1/force-off")
j = a.job("POST", "/api/vms/t1/snapshots", name="off1")
check("snapshot of powered-off VM", j["status"] == "done", j["message"])
sha = lambda h: subprocess.check_output(["sha256sum", f"{LAB}/{h}/var/lib/freehv/disks/t1.qcow2"]).split()[0]
before, snaps = sha("a"), a("GET", "/api/vms/t1/snapshots")[1]
j = a.job("POST", f"/api/vms/t1/migrate/{pb['id']}")
check("cold migration a→b", j["status"] == "done", j["message"])
check("disk copied byte for byte", sha("b") == before)
check("snapshots came along", b("GET", "/api/vms/t1/snapshots")[1] == snaps, (snaps, b("GET", "/api/vms/t1/snapshots")[1]))
check("source cleaned up", a.vm("t1") is None and not a.disk("t1"))
j = b.job("POST", "/api/vms/t1/snapshots/live2/revert")
check("memory snapshot from a resumes on b", j["status"] == "done", j["message"])
n3 = int(b.wait_guest(ip, "cat /tmp/n", 60) or 0)
check("…as the same guest run", n3 >= n2, (n2, n3))

# --- refusals ---
open(f"{LAB}/a/var/lib/freehv/disks/t1.qcow2", "w").write("someone else's file")
for s in ("off1", "live2"):
    b.job("DELETE", f"/api/vms/t1/snapshots/{s}")
j = b.job("POST", f"/api/vms/t1/migrate/{pa['id']}")
check("won't overwrite an existing disk", j["status"] == "failed" and "already has a disk" in j["message"], j["message"])
check("…and leaves it alone", open(f"{LAB}/a/var/lib/freehv/disks/t1.qcow2").read() == "someone else's file")
os.unlink(f"{LAB}/a/var/lib/freehv/disks/t1.qcow2")

b.job("POST", "/api/vms/t1/snapshots", name="x")
check("delete VM that has snapshots", b("DELETE", "/api/vms/t1")[0] == 200 and not b.disk("t1") and b.vm("t1") is None)

# --- eject + v0.1 CPU upgrade ---
iso = f"{LAB}/a/var/lib/freehv/isos/i.iso"; open(iso, "wb").write(b"\0" * 1048576)
a("POST", "/api/vms", name="t2", memory_mb=128, vcpus=1, disk_gb=1, iso_path="/var/lib/freehv/isos/i.iso", cpu_mode="compatible")
check("compatible CPU recorded", a.vm("t2")["cpu_mode"] == "compatible")
a("POST", "/api/vms/t2/start")
plan = a("GET", f"/api/vms/t2/migrate/{pb['id']}")[1]
check("attached ISO blocks with a fix", any(c["fix"] == "eject-iso" for c in plan["checks"]))
code, r = a("POST", "/api/vms/t2/eject-iso")
check("eject works on a running VM", code == 200 and not a.vm("t2")["has_cdrom"], r)
a("POST", "/api/vms/t2/force-off")
check("…and sticks after power-off", not a.vm("t2")["has_cdrom"] and a.vm("t2")["cpu_mode"] == "compatible")
xml = a.sh("virsh", "dumpxml", "t2", "--inactive")
xml = re.sub(r"<cpu .*?</cpu>", "<cpu mode='host-passthrough' check='none' migratable='off'/>", xml, flags=re.S).replace("type='qemu'", "type='kvm'", 1)
open(f"{LAB}/a/var/lib/freehv/t.xml", "w").write(xml)
subprocess.run([f"{HERE}/lab.sh", "exec", "a", "virsh", "define", "--file", "/var/lib/freehv/t.xml"], capture_output=True)
mode = a.vm("t2")["cpu_mode"]
if mode == "pinned":
    check("v0.1 CPU detected", True)
    a("POST", "/api/vms/t2/cpu", mode="host")
    check("v0.1 CPU upgraded", a.vm("t2")["cpu_mode"] == "host")
else:
    print("SKIP v0.1 CPU upgrade (this machine has no KVM to define it with)")
a("DELETE", "/api/vms/t2")

a("DELETE", f"/api/cluster/peers/{pb['id']}")
check("unpairing removes the peer's key", "freehv-peer" not in open(f"{LAB}/a/root/.ssh/authorized_keys").read())
print(f"\n{passed} checks passed")
