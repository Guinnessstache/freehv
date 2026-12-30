#!/usr/bin/env python3
"""Cluster console, HTTPS and two-factor login, on the hosts from lab.sh.

    sudo ./lab.sh up && sudo python3 test_lab_cluster.py cirros-disk.img
"""
import base64, hashlib, hmac, os, socket, struct, sys, threading
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_lab.py")).read()
exec(src.split("# --- pairing ---")[0])          # Host, check, a, b
from simple_websocket import Client


def wait_for(cond, secs=60):
    end = time.time() + secs
    while time.time() < end:
        try:
            if cond(): return True
        except Exception: pass
        time.sleep(.5)
    return False


def on_b(method, path, /, **body): return a(method, f"/api/peer/{pb}{path}", **body)
def on_b_job(method, path, /, **body):
    code, j = on_b(method, path, **body)
    if code != 202: return {"status": "refused", "message": j}
    while (cur := next(x for x in on_b("GET", "/jobs")[1] if x["id"] == j["id"]))["status"] == "running": time.sleep(.3)
    return cur
def view(i): return a("GET", "/api/overview")[1]["hosts"][i]
def cookie(h): return "; ".join(f"{c.name}={c.value}" for p in h.o.handlers if hasattr(p, "cookiejar") for c in p.cookiejar)
def raw(ip, path, headers={}):
    r = urllib.request.Request(f"https://{ip}:5443{path}", headers=headers)
    try: return urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ssl._create_unverified_context())).open(r, timeout=10).status
    except urllib.error.HTTPError as e: return e.code


# --- HTTPS ---
import http.client
c = http.client.HTTPConnection(a.ip, 5050, timeout=5); c.request("GET", "/console/x")
check("old http port redirects", c.getresponse().getheader("Location") == f"https://{a.ip}:5443/")
c = http.client.HTTPConnection(a.ip, 5050, timeout=5); c.request("GET", "/", headers={"Host": "evil/x"})
check("…but not to a forged address", c.getresponse().status == 400)
a("GET", "/api/host")      # libvirt probes QEMU once, slowly, on first use
stall = [socket.create_connection((a.ip, 5443)) for _ in range(5)]
t = time.time(); a("GET", "/api/host")
check("silent connections don't freeze the console", time.time() - t < 3); [s.close() for s in stall]
check("private key is private", os.stat(f"{LAB}/a/var/lib/freehv/tls/key.pem").st_mode & 0o77 == 0)

for path in ("/", "/console/x", "/login"):
    check(f"page renders: {path}", a.o.open(f"https://{a.ip}:5443{path}").status == 200)

# --- pairing from an old bookmark ---
code, r = a("POST", "/api/cluster/peers", address=f"http://{b.ip}:5050/", password="labpass")
check("pairs using an old http address", code == 200, r)
pb = view(1)["id"]

# --- managing b from a ---
check("both hosts in one view", [h["name"] for h in a("GET", "/api/overview")[1]["hosts"]] == ["host-a", "host-b"] and view(1)["online"])
code, r = on_b("POST", "/vms", name="far", memory_mb=128, vcpus=1, disk_gb=1)
check("create a VM on b from a", code == 201 and b.vm("far") is not None, r)
check("shows up immediately", any(v["name"] == "far" for v in view(1)["vms"]))
shutil.copyfile(IMG, f"{LAB}/b/var/lib/freehv/disks/far.qcow2")
check("start it from a", on_b("POST", "/vms/far/start")[0] == 200 and b.vm("far")["state"] == "running")
check("errors come through as errors", on_b("POST", "/vms/nope/start") == (400, {"error": "No VM named 'nope'."}))
check("autostart from a", on_b("POST", "/vms/far/autostart", on=True)[0] == 200 and b.vm("far")["autostart"])
j = on_b_job("POST", "/vms/far/snapshots", name="s1"); check("snapshot from a", j["status"] == "done", j)
check("list and delete it from a", [s["name"] for s in on_b("GET", "/vms/far/snapshots")[1]] == ["s1"] and on_b_job("DELETE", "/vms/far/snapshots/s1")["status"] == "done")

# --- screen of a VM on b, through a ---
nossl = ssl._create_unverified_context()
sys.path.insert(0, os.path.join(HERE, "../freehv-manager")); import serve
def screen(h, path, **headers): return Client(f"ws://127.0.0.1:{serve.tls_forward(h.ip, 5443, nossl)}{path}", headers=headers, receive_bytes=65536)
def banner(ws):
    try: return bytes(ws.receive(timeout=10) or b"")
    except Exception as e: return repr(e).encode()
ws = screen(a, f"/ws/console/far?host={pb}", Cookie=cookie(a))
check("VNC reaches b's VM through a", banner(ws).startswith(b"RFB 003"))
ws.send(b"RFB 003.008\n"); check("…both ways", banner(ws)[:1] == b"\x01"); ws.close()
codes = []
for i in range(40):
    w = screen(a, f"/ws/console/far?host={pb}", Cookie=cookie(a)); got = banner(w); threading.Thread(target=w.close).start()
    codes.append((got[:3], a("GET", "/api/host")[0], raw(b.ip, "/login")))
check("opening and closing 40 screens disturbs nothing", set(codes) == {(b"RFB", 200, 200)}, set(codes))
check("needs a login", not banner(screen(a, f"/ws/console/far?host={pb}")).startswith(b"RFB"))
check("made-up ticket refused", not banner(screen(b, "/ws/console/far?ticket=abc")).startswith(b"RFB"))

# --- what a paired host may not do ---
for verb, path in (("POST", "/change-password"), ("POST", "/2fa/disable"), ("POST", "/cluster/peers"), ("POST", "/host/hostname"),
                   ("POST", "/update/apply"), ("GET", f"/peer/{pb}/vms"), ("GET", "/vms/..%2F..%2Fupdate/check")):
    check(f"refused from a peer: {path}", on_b(verb, path)[0] in (400, 403, 404))
check("internal marker can't be sent as a header", raw(b.ip, "/api/vms", {"freehv.peer": "x", "Freehv-Peer": "x", "HTTP_FREEHV_PEER": "x"}) == 401)

# --- move b -> a, driven from a ---
pid_a = view(1)["peers"][0]["id"]
j = on_b_job("POST", f"/vms/far/migrate/{pid_a}")
check("migrate b→a from a's console", j["status"] == "done" and a.vm("far")["state"] == "running", j["message"])
check("view agrees", wait_for(lambda: not view(1)["vms"] and view(0)["vms"][0]["name"] == "far"))
a("DELETE", "/api/vms/far")

# --- a hung host ---
pid = b.sh("pgrep", "-f", "app.py").split()[-1]
b.sh("kill", "-STOP", pid)
slow = 0
def gone():
    global slow
    t = time.time(); on = view(1)["online"]; slow = max(slow, time.time() - t)
    return on is False
check("hung host goes offline", wait_for(gone, 40), view(1)["error"])
check("…and never slows the page", slow < 2, f"{slow:.2f}s")
b.sh("kill", "-CONT", pid)
check("…and comes back", wait_for(lambda: view(1)["online"]))

# --- certificate pinning ---
os.unlink(f"{LAB}/b/var/lib/freehv/tls/cert.pem"); b.sh("pkill", "-9", "-f", "app.py", ok=False)
check("a different certificate is refused", wait_for(lambda: "certificate" in (view(1)["error"] or "")), view(1)["error"])
b = Host("b", b.ip)
a("DELETE", f"/api/cluster/peers/{pb}")

# --- two-factor ---
def totp(secret, step=0):
    m = hmac.new(base64.b32decode(secret), struct.pack(">Q", int(time.time() // 30) + step), hashlib.sha1).digest()
    p = m[-1] & 15
    return f"{(int.from_bytes(m[p:p + 4], 'big') & 0x7fffffff) % 10**6:06d}"
def login(**kw):
    req = urllib.request.Request(f"https://{b.ip}:5443/api/login", data=json.dumps(kw).encode(), headers={"Content-Type": "application/json"})
    try: return urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=nossl)).open(req).status, {}
    except urllib.error.HTTPError as e: return e.code, json.load(e)
os.environ["FREEHV_CONFIG_DIR"] = "/tmp/freehv-lab/unit"
import auth as authmod
key = base64.b32encode(b"12345678901234567890").decode()
check("TOTP matches the RFC 6238 test values", [authmod._totp(key, t // 30) for t in (59, 1111111109, 20000000000)] == ["287082", "081804", "353130"])
check("setup needs the password", b("POST", "/api/2fa/setup", password="x")[0] == 400)
sec = b("POST", "/api/2fa/setup", password="labpass")[1]["secret"]
check("wrong first code doesn't enable it", b("POST", "/api/2fa/enable", code="000000")[0] == 400 and not b("GET", "/api/2fa")[1]["enabled"])
used = totp(sec); code, r = b("POST", "/api/2fa/enable", code=used); rec = r["recovery"]
check("enabled, with 8 recovery codes", code == 200 and len(set(rec)) == 8)
check("password alone isn't enough", login(password="labpass")[1].get("code_required") is True)
check("a used code is refused", login(password="labpass", code=used)[0] == 401)
check("the next code works", login(password="labpass", code=totp(sec, 1))[0] == 200)
check("recovery code works", login(password="labpass", code=rec[0].upper())[0] == 200)
check("…once", login(password="labpass", code=rec[0])[0] == 401)
check("wrong password doesn't reveal 2FA", "code_required" not in login(password="bad", code="")[1])
r = a("POST", "/api/cluster/peers", address=b.ip, password="labpass")
check("pairing asks for the code too", r[0] == 400 and "two-factor" in r[1]["error"], r)
r = a("POST", "/api/cluster/peers", address=b.ip, password="labpass", code=rec[1]); check("…and accepts one", r[0] == 200, r)
for _ in range(6): last = login(password="labpass", code="000000")
check("guessing codes gets locked out", last[0] == 429, last)
out = b.sh("env", "FREEHV_CONFIG_DIR=/var/lib/freehv", sys.executable, os.path.join(HERE, "../freehv-manager/auth.py"), "reset-2fa")
check("reset from the host works without a restart", not b("GET", "/api/2fa")[1]["enabled"], out)
print(f"\n{passed} checks passed")
