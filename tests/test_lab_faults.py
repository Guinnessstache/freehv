#!/usr/bin/env python3
"""Cases where a mistake would lose a disk. Needs a fresh lab:

    sudo ./lab.sh up && sudo python3 test_lab_faults.py disk.img
    sudo mkdir -p /tmp/shared && sudo SHARED_DISKS=/tmp/shared ./lab.sh up \\
        && sudo python3 test_lab_faults.py disk.img /tmp/shared
"""
import os, shutil, subprocess, sys, time
img = sys.argv[1]
shared = sys.argv[2] if len(sys.argv) > 2 else None
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_lab.py")).read()
exec(src.split("# --- pairing ---")[0])          # Host, check, a, b

a("POST", "/api/cluster/peers", address=b.ip, password="labpass")
pb = a("GET", "/api/cluster")[1]["peers"][0]
path = f"{shared or LAB + '/a/var/lib/freehv/disks'}/t1.qcow2"
a("POST", "/api/vms", name="t1", memory_mb=128, vcpus=1, disk_gb=1)
shutil.copyfile(img, path)
url = f"/api/vms/t1/migrate/{pb['id']}"

if shared:
    ino = os.stat(path).st_ino
    check("shared storage detected", a("GET", url)[1]["shared_storage"])
    j = a.job("POST", url)
    check("cold move on shared storage", j["status"] == "done", j["message"])
    check("the only disk was NOT deleted", os.stat(path).st_ino == ino)
    b("GET", "/api/cluster")
    pa = b("GET", "/api/cluster")[1]["peers"][0]
    b("POST", "/api/vms/t1/start"); time.sleep(5)
    j = b.job("POST", f"/api/vms/t1/migrate/{pa['id']}")
    # The lab fakes sharing with a bind mount. libvirt only accepts real network
    # filesystems (NFS etc.) for live moves, and FreeHV doesn't override that.
    check("live move refused on a non-network filesystem", j["status"] == "failed", j["message"])
    check("VM still running", b.vm("t1")["state"] == "running")
    check("the only disk was NOT deleted", os.stat(path).st_ino == ino)
    check("no probe files left", not [f for f in os.listdir(shared) if "probe" in f])
else:
    a("POST", "/api/vms/t1/start"); time.sleep(20)
    a.sh("virsh", "migrate-setspeed", "t1", "2")
    code, j = a("POST", url); time.sleep(4)
    b.sh("pkill", "-9", "libvirtd")
    while (cur := next(x for x in a("GET", "/api/jobs")[1] if x["id"] == j["id"]))["status"] == "running":
        time.sleep(1)
    check("destination dying mid-move fails cleanly", cur["status"] == "failed", cur["message"])
    check("VM still running here, disk intact", a.vm("t1")["state"] == "running" and os.path.exists(path))
    check("VM not locked afterwards", a("POST", "/api/vms/t1/force-off")[0] == 200)
print(f"\n{passed} checks passed")
