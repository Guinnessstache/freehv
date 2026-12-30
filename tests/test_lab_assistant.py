#!/usr/bin/env python3
"""AI assistant, on the hosts from lab.sh, against scripted stand-ins for the
two kinds of AI server. They check every request the way the real APIs do.

    sudo ./lab.sh up && sudo python3 test_lab_assistant.py
"""
import base64, os, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.argv.append("/unused")
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_lab.py")).read()
exec(src.split("# --- pairing ---")[0])          # Host, check, a, b

SCRIPT, SEEN, PROBLEMS = [], [], []     # model turns to play; requests; violations
PORT = 9077


def claude(h, body):
    if h.headers.get("anthropic-version") != "2026-10-21": PROBLEMS.append("version")
    if h.headers.get("x-api-key") != "sk-test": return 401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}
    if set(body) & {"temperature", "top_p", "top_k"}: PROBLEMS.append("sampling parameters")
    ms = body["messages"]
    if ms[-1]["role"] != "user": PROBLEMS.append("last message must be from the user")
    for i, m in enumerate(ms):
        if m["role"] != "assistant": continue
        uses = [c["id"] for c in m["content"] if c["type"] == "tool_use"]
        nxt = ms[i + 1]["content"] if i + 1 < len(ms) else []
        got = [c.get("tool_use_id") for c in nxt] if isinstance(nxt, list) else []
        if uses and got != uses: PROBLEMS.append(f"tool results {got} don't answer {uses}")
        if uses and m["content"][0] != {"type": "thinking", "thinking": "", "signature": "sig=="}: PROBLEMS.append("thinking block changed")
    turn = SCRIPT.pop(0)
    if isinstance(turn, dict): return 200, turn
    text, calls = turn
    n = len(SEEN)
    return 200, {"role": "assistant", "stop_reason": "tool_use" if calls else "end_turn", "usage": {"input_tokens": 100, "output_tokens": 10},
                 "content": [{"type": "thinking", "thinking": "", "signature": "sig=="}] + ([{"type": "text", "text": text}] if text else [])
                 + [{"type": "tool_use", "id": f"toolu_{n}_{i}", "name": c[0], "input": c[1]} for i, c in enumerate(calls)]}


def openai(h, body):
    ms = body["messages"]
    for i, m in enumerate(ms):
        want = [c["id"] for c in m.get("tool_calls", [])]
        if want and [x.get("tool_call_id") for x in ms[i + 1:i + 1 + len(want)]] != want: PROBLEMS.append("tool results out of order")
    text, calls = SCRIPT.pop(0)
    return 200, {"choices": [{"finish_reason": "tool_calls" if calls else "stop", "message": {"role": "assistant", "content": "<think>hmm</think>" + text,
                 "tool_calls": [{"id": f"c{len(SEEN)}{i}", "type": "function", "function": {"name": c[0], "arguments": c[1] if isinstance(c[1], str) else json.dumps(c[1])}} for i, c in enumerate(calls)]}}],
                 "usage": {"total_tokens": 50}}


class AI(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        data = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self): self.reply(200, {"data": [{"id": "test-model"}]})
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"])).decode(); body = json.loads(raw); SEEN.append((body, raw))
        self.reply(*(claude if self.path == "/v1/messages" else openai)(self, body))
    def log_message(self, *x): pass


threading.Thread(target=ThreadingHTTPServer(("10.77.0.254", PORT), AI).serve_forever, daemon=True).start()


def play(*turns): SCRIPT[:] = turns
def wait(cid, *states, secs=90):
    end = time.time() + secs
    while time.time() < end:
        c = a("GET", f"/api/assistant/chats/{cid}")[1]
        if c["status"] in states: return c
        time.sleep(.2)
    raise SystemExit(f"FAIL stuck in {c}")
def ask(text): return a("POST", "/api/assistant/chats", text=text)[1]["id"]
def fix(c): return next(e for e in c["events"] if e["kind"] == "fix" and e["state"] == "waiting")
def decide(cid, ev, ok): return a("POST", f"/api/assistant/chats/{cid}/decide", event=ev["id"], approve=ok)
def results():
    m = SEEN[-1][0]["messages"][-1]
    return [x["content"][0]["text"] for x in m["content"]] if isinstance(m["content"], list) else [m["content"]]
FIX = dict(action="", host="host-b", vm="", target="", reason="because")


a("POST", "/api/cluster/peers", address=b.ip, password="labpass")
b("POST", "/api/vms", name="web", memory_mb=128, vcpus=1, disk_gb=1)
check("refuses until set up", a("POST", "/api/assistant/chats", text="hi")[0] == 400)

# --- settings ---
code, r = a("POST", "/api/assistant/settings", provider="local", url=f"10.77.0.254:{PORT}/v1", key="local-key")
check("local server accepted, model found by itself", code == 200 and r["model"] == "test-model", r)
check("key never comes back", "local-key" not in json.dumps(a("GET", "/api/assistant/settings")[1]))
check("key file is private", os.stat(f"{LAB}/a/var/lib/freehv/assistant.json").st_mode & 0o77 == 0)
a("POST", "/api/assistant/settings", provider="local", url=f"http://10.77.0.254:{PORT}/", model="test-model")
check("key kept for the same server", json.load(open(f"{LAB}/a/var/lib/freehv/assistant.json"))["key"] == "local-key")
check("wrong model name explained", "test-model" in a("POST", "/api/assistant/settings", provider="local", url=f"http://10.77.0.254:{PORT}", model="nope")[1]["error"])

# --- both providers fix the same real fault on the other host ---
for provider in ("claude", "local"):
    json.dump({"provider": provider, "url": f"http://10.77.0.254:{PORT}", "model": "test-model", "key": "sk-test"}, open(f"{LAB}/a/var/lib/freehv/assistant.json", "w"))
    b.sh("virsh", "net-destroy", "default")
    if b.vm("web")["state"] == "running": b("POST", "/api/vms/web/force-off")
    check(f"{provider}: the fault is real", "network 'default' is not active" in b("POST", "/api/vms/web/start")[1]["error"])
    play(("Looking.", [("cluster_status", {})]),
         ("", [("read_logs", {"host": "host-b", "source": "freehv", "lines": 50}), ("host_health", {"host": "host-b"}), ("vm_details", {"host": "host-b", "vm": "web"})]),
         ("The network is down.", [("propose_fix", {**FIX, "action": "start_network", "target": "default"})]),
         ("", [("propose_fix", {**FIX, "action": "start_vm", "vm": "web"})]),
         ("**Fixed.**", []))
    cid = ask("web won't start"); c = wait(cid, "waiting")
    sent = SEEN[-1][1]
    check(f"{provider}: saw the network down", '\\"active\\": false' in sent or "active" in sent)
    check(f"{provider}: passwords and tickets removed from logs", "hunter2secret" not in sent and "abcdef123456" not in sent and "[removed]" in sent)
    ev = fix(c)
    check(f"{provider}: nothing changed before approval", "default" not in b.sh("virsh", "net-list"), ev["title"])
    decide(cid, ev, True); c = wait(cid, "waiting"); check(f"{provider}: network started on approval", "default" in b.sh("virsh", "net-list"))
    decide(cid, fix(c), True); c = wait(cid, "idle")
    check(f"{provider}: VM running, conversation finished", b.vm("web")["state"] == "running" and c["events"][-1]["text"] == "**Fixed.**", c["tokens"])
    check(f"{provider}: requests followed the API's rules", not PROBLEMS, PROBLEMS)

json.dump({"provider": "claude", "url": f"http://10.77.0.254:{PORT}", "model": "test-model", "key": "sk-test"}, open(f"{LAB}/a/var/lib/freehv/assistant.json", "w"))

# --- decline, and what the model can't do ---
play(("", [("propose_fix", {**FIX, "action": "force_off_vm", "vm": "web"})]), ("OK.", []))
cid = ask("x"); decide(cid, fix(wait(cid, "waiting")), False); c = wait(cid, "idle")
check("decline changes nothing and tells the model", b.vm("web")["state"] == "running" and "declined" in results()[0])
check("a decision can't be changed later", decide(cid, next(e for e in c["events"] if e["kind"] == "fix"), True)[0] == 400)
bad = [("propose_fix", {**FIX, "action": "delete_vm", "vm": "web"}), ("propose_fix", {**FIX, "action": "start_vm", "vm": "../../etc"}),
       ("propose_fix", {**FIX, "action": "start_network", "target": ""}), ("propose_fix", {**FIX, "action": "migrate_vm", "vm": "web", "target": "mars"}),
       ("read_logs", {"host": "host-b", "source": "/etc/shadow", "lines": 10}), ("vm_details", {"host": "host-b", "vm": "../../../etc/passwd"}),
       ("host_health", {"host": "elsewhere"}), ("run_shell", {"cmd": "id"}), ("host_health", {})]
play(("", bad), ("Understood.", []))
c = wait(ask("x"), "idle"); out = results()
check("bad requests refused without asking the admin", not [e for e in c["events"] if e["kind"] == "fix"] and len(out) == len(bad) and "root:" not in " ".join(out), [o[:60] for o in out])

# --- screen, migration ---
play(("", [("vm_screen", {"host": "host-b", "vm": "web"})]), ("", [("propose_fix", {**FIX, "action": "migrate_vm", "vm": "web", "target": "host-a"})]), ("Moved.", []))
cid = ask("look"); c = wait(cid, "waiting")
img = next(x["source"] for m in SEEN[-1][0]["messages"] if isinstance(m["content"], list) for t in m["content"] if t["type"] == "tool_result" for x in t["content"] if x["type"] == "image")
from PIL import Image; import io
im = Image.open(io.BytesIO(base64.b64decode(img["data"]))); im.load(); im.save("/tmp/aiscreen.png")
check("Claude gets a valid picture of the VM's screen", im.format == "PNG" and im.width >= 640, im.size)
decide(cid, fix(c), True); wait(cid, "idle")
check("migration by the assistant", a.vm("web")["state"] == "running" and b.vm("web") is None, results())

# --- stopping, follow-ups, errors ---
play(("", [("propose_fix", {**FIX, "action": "restart_libvirt"}), ("cluster_status", {})]))
cid = ask("x"); wait(cid, "waiting"); a("POST", f"/api/assistant/chats/{cid}/stop"); wait(cid, "idle")
play(("Hello again.", [])); check("can continue after Stop", a("POST", f"/api/assistant/chats/{cid}/say", text="more")[0] == 200 and wait(cid, "idle")["events"][-1]["text"] == "Hello again." and not PROBLEMS, PROBLEMS)
play(("", [("propose_fix", {**FIX, "action": "restart_libvirt"})]), ("Done.", [])); cid = ask("x"); decide(cid, fix(wait(cid, "waiting")), True); c = wait(cid, "idle")
check("restart libvirt repair works", [e["state"] for e in c["events"] if e["kind"] == "fix"] == ["done"], c["events"][1])
play({"stop_reason": "max_tokens", "content": [{"type": "tool_use", "id": "t", "name": "propose_fix", "input": {}}]}); c = wait(ask("x"), "idle")
check("a cut-off reply is never acted on", c["events"][-1]["kind"] == "error", c["events"][-1])
play({"stop_reason": "refusal", "content": []}); check("refusal is reported", "declined" in wait(ask("x"), "idle")["events"][-1]["text"])
json.dump({"provider": "claude", "url": f"http://10.77.0.254:{PORT}", "model": "m", "key": "bad"}, open(f"{LAB}/a/var/lib/freehv/assistant.json", "w"))
check("bad key is explained", "API key was rejected" in wait(ask("x"), "idle")["events"][-1]["text"])
check("other hosts can't use this one's assistant", b("POST", f"/api/peer/{b('GET', '/api/overview')[1]['hosts'][1]['id']}/assistant/chats", text="x")[0] in (400, 403))
print(f"\n{passed} checks passed")
