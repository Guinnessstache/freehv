#!/usr/bin/env python3
"""FreeHV management daemon.

A thin REST API + web console over a hypervisor backend (real KVM via
libvirt, or mock for development). This is the "brain" of the FreeHV
appliance.

New in v3 (Track B3): an in-browser VNC console. QEMU exposes each guest's
screen as raw RFB (VNC) over a TCP socket; browsers can't open raw TCP, so
this daemon bridges a WebSocket to that TCP port. The noVNC client (vendored
under static/novnc) renders it. No external websockify needed.

Run:  python3 app.py           (auto-detects KVM, falls back to mock)
      FREEHV_BACKEND=mock python3 app.py   (force mock for UI dev)
Open: https://localhost:5443
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlparse

from flask import (Flask, jsonify, redirect, render_template, request,
                   session)
from flask_sock import Sock
from simple_websocket import Client as WebSocketClient

import diag
from assistant import Assistant
from auth import Auth, config_dir
from backends import get_backend, BackendError
from backends.mock_backend import MockBackend
from cluster import Cluster, ensure_hosts_entry
from jobs import JobManager
from maintenance import Maintenance
import serve
import updater

app = Flask(__name__)
app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": 25}
sock = Sock(app)
backend = get_backend()
if not isinstance(backend, MockBackend):
    # Before anything asks libvirt for the hostname: every host_info() does.
    try:
        ensure_hosts_entry(socket.gethostname())
    except OSError as e:
        print(f"[freehv] could not update /etc/hosts: {e}", file=sys.stderr)

auth = Auth()
app.secret_key = auth.secret_key
jobs = JobManager()
_tls = serve.tls_files(config_dir())
cluster = Cluster(
    config_dir(), backend.host_id,
    cert=open(_tls[0], encoding="utf-8").read() if _tls else None,
    port=serve.HTTPS_PORT if _tls else serve.HTTP_PORT)
maintenance = Maintenance(backend, cluster, jobs, config_dir())

# VM and snapshot names end up in file names, XML and URLs.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",   # blunts CSRF on the cookie-auth'd API
    SESSION_COOKIE_SECURE=bool(_tls),
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,  # 12h
    MAX_CONTENT_LENGTH=None,            # allow multi-GB ISO uploads
)

# --- simple per-IP login throttle (anti-brute-force) -----------------------
_LOGIN_FAILS: dict[str, list] = {}
_LOGIN_LOCK = threading.Lock()
_MAX_FAILS, _LOCK_SECONDS = 5, 60


def _login_locked(ip: str) -> int:
    with _LOGIN_LOCK:
        fails = _LOGIN_FAILS.get(ip, [])
        fails = [t for t in fails if time.time() - t < _LOCK_SECONDS]
        _LOGIN_FAILS[ip] = fails
        if len(fails) >= _MAX_FAILS:
            return int(_LOCK_SECONDS - (time.time() - fails[0]))
        return 0


def _login_fail(ip: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS.setdefault(ip, []).append(time.time())


def _login_reset(ip: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(ip, None)


def _err(message: str, code: int = 400):
    return jsonify({"error": message}), code


@app.errorhandler(BackendError)
def _backend_error(e):
    return _err(str(e))


@app.errorhandler(500)
def _server_error(e):
    # The UI expects JSON. Flask has already logged the traceback.
    if request.path.startswith("/api/"):
        cause = getattr(e, "original_exception", None) or e
        return _err(f"Internal error: {cause}", 500)
    return e


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _require_in_service() -> None:
    if maintenance.active():
        raise BackendError("This host is in maintenance mode. End it first.")


def _require_idle(name: str) -> None:
    """Refuse to touch a VM that a migration or snapshot is working on."""
    job = jobs.busy(name)
    if job:
        raise BackendError(f"'{name}' is busy: {job.title}. "
                           "Wait for it to finish or cancel it.")


@app.before_request
def _gate():
    """Require a logged-in session for everything except the login flow and
    static assets. The WebSocket console is checked inside its handler."""
    if not auth.enabled:
        return
    # Set only by api_cluster_call after checking a paired host's signature.
    # It's a WSGI variable, so nothing sent over the network can set it.
    if request.environ.get("freehv.peer"):
        return
    # The api_cluster_* ones are called by other hosts and do their own checks:
    # the admin password for pairing, a signature for calls.
    open_endpoints = {"login_page", "api_login", "static", "api_cluster_pair",
                      "api_cluster_nonce", "api_cluster_call"}
    if request.endpoint in open_endpoints or request.endpoint == "ws_console":
        return
    if not session.get("authed"):
        if request.path.startswith("/api/"):
            return _err("Unauthorized.", 401)
        return redirect("/login")


# --- auth routes -----------------------------------------------------------
@app.route("/login")
def login_page():
    if not auth.enabled or session.get("authed"):
        return redirect("/")
    return render_template("login.html")


@app.route("/api/login", methods=["POST"])
def api_login():
    ip = request.remote_addr or "?"
    wait = _login_locked(ip)
    if wait > 0:
        return _err(f"Too many attempts. Try again in {wait}s.", 429)
    data = _body()
    if auth.verify(str(data.get("password", ""))):
        code = str(data.get("code") or "")
        if auth.totp_enabled and not code:
            return jsonify({"error": "Enter your two-factor code.",
                            "code_required": True}), 401
        if auth.verify_code(code):
            _login_reset(ip)
            session["authed"] = True
            session.permanent = True
            return jsonify({"ok": True})
        _login_fail(ip)
        return jsonify({"error": "That code didn't work. Codes change every "
                        "30 seconds and work once.",
                        "code_required": True}), 401
    _login_fail(ip)
    return _err("Incorrect password.", 401)


@app.route("/api/2fa")
def api_2fa():
    return jsonify({"enabled": auth.totp_enabled})


def _confirm_password(data: dict) -> None:
    """For security changes: a borrowed, logged-in browser isn't enough."""
    ip = request.remote_addr or "?"
    wait = _login_locked(ip)
    if wait > 0:
        raise BackendError(f"Too many attempts. Try again in {wait}s.")
    if not auth.verify(str(data.get("password", ""))):
        _login_fail(ip)
        raise BackendError("Incorrect password.")


@app.route("/api/2fa/setup", methods=["POST"])
def api_2fa_setup():
    _confirm_password(_body())
    if auth.totp_enabled:
        return _err("Two-factor login is already on.")
    secret = auth.begin_totp()
    label = quote(f"FreeHV:{backend.host_info().hostname}")
    return jsonify({"secret": secret, "uri":
                    f"otpauth://totp/{label}?secret={secret}&issuer=FreeHV"})


@app.route("/api/2fa/enable", methods=["POST"])
def api_2fa_enable():
    codes = auth.enable_totp(str(_body().get("code", "")))
    if not codes:
        return _err("That code didn't match. Check that this host's clock and "
                    "your phone's are right, then try the next code.")
    return jsonify({"recovery": codes})


@app.route("/api/2fa/disable", methods=["POST"])
def api_2fa_disable():
    data = _body()
    _confirm_password(data)
    if not auth.verify_code(str(data.get("code", ""))):
        _login_fail(request.remote_addr or "?")
        return _err("That code didn't work.")
    auth.disable_totp()
    return jsonify({"ok": True})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/change-password", methods=["POST"])
def api_change_password():
    data = request.get_json(silent=True) or {}
    if not auth.verify(data.get("current", "")):
        return _err("Current password is incorrect.", 403)
    new = data.get("new", "")
    if len(new) < 8:
        return _err("New password must be at least 8 characters.")
    auth.set_password(new)
    return jsonify({"ok": True})


# --- pages -----------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/console/<name>")
def console_page(name):
    return render_template("console.html", vm_name=name,
                           host_id=request.args.get("host", ""))


# --- host + VM REST --------------------------------------------------------
@app.route("/api/host")
def api_host():
    return jsonify(backend.host_info().to_dict())


@app.route("/api/vms")
def api_list_vms():
    return jsonify([vm.to_dict() for vm in backend.list_vms()])


@app.route("/api/vms", methods=["POST"])
def api_create_vm():
    _require_in_service()
    data = request.get_json(silent=True) or {}
    try:
        name = str(data.get("name", "")).strip()
        memory_mb = int(data.get("memory_mb", 2048))
        vcpus = int(data.get("vcpus", 2))
        disk_gb = int(data.get("disk_gb", 20))
        iso_path = data.get("iso_path") or None
        pool = data.get("pool") or None
        network = data.get("network") or None
        cpu_mode = data.get("cpu_mode") or "host"
    except (TypeError, ValueError):
        return _err("Invalid VM parameters.")

    if not name:
        return _err("VM name is required.")
    if not _NAME_RE.match(name):
        return _err("VM names can use letters, numbers, dots, dashes and "
                    "underscores (63 max).")
    if memory_mb < 128:
        return _err("Memory must be at least 128 MB.")
    if not (1 <= vcpus <= 256):
        return _err("vCPUs must be between 1 and 256.")

    try:
        vm = backend.create_vm(name, memory_mb, vcpus, disk_gb, iso_path,
                               pool=pool, network=network, cpu_mode=cpu_mode)
    except BackendError as e:
        return _err(str(e))
    return jsonify(vm.to_dict()), 201


@app.route("/api/vms/<name>/start", methods=["POST"])
def api_start(name):
    _require_in_service()
    _require_idle(name)
    try:
        backend.start_vm(name)
    except BackendError as e:
        return _err(str(e))
    return jsonify({"ok": True})


@app.route("/api/vms/<name>/shutdown", methods=["POST"])
def api_shutdown(name):
    _require_idle(name)
    try:
        backend.shutdown_vm(name)
    except BackendError as e:
        return _err(str(e))
    return jsonify({"ok": True})


@app.route("/api/vms/<name>/force-off", methods=["POST"])
def api_force_off(name):
    _require_idle(name)
    try:
        backend.force_off_vm(name)
    except BackendError as e:
        return _err(str(e))
    return jsonify({"ok": True})


@app.route("/api/vms/<name>", methods=["DELETE"])
def api_delete(name):
    delete_disk = request.args.get("delete_disk", "true").lower() != "false"
    _require_idle(name)
    try:
        backend.delete_vm(name, delete_disk=delete_disk)
    except BackendError as e:
        return _err(str(e))
    return jsonify({"ok": True})


@app.route("/api/pools")
def api_pools():
    return jsonify([p.to_dict() for p in backend.list_pools()])


@app.route("/api/isos")
def api_isos():
    return jsonify([i.to_dict() for i in backend.list_isos()])


@app.route("/api/networks")
def api_networks():
    return jsonify([n.to_dict() for n in backend.list_networks()])


@app.route("/api/networks/default/ensure", methods=["POST"])
def api_ensure_default_net():
    try:
        backend.ensure_default_network()
    except BackendError as e:
        return _err(str(e))
    return jsonify({"ok": True})


@app.route("/api/isos/fetch", methods=["POST"])
def api_fetch_iso():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return _err("Please provide a valid http(s) URL.")
    filename = data.get("filename") or None
    what = filename or os.path.basename(urlparse(url).path) or "ISO"
    job = jobs.start("iso", f"iso:{what}", f"Download {what}",
                     lambda j: "downloaded " + backend.fetch_iso(url, filename))
    return jsonify(job.to_dict()), 202


@app.route("/api/isos/upload", methods=["POST"])
def api_upload_iso():
    # Stream the uploaded file straight to the ISO pool dir, chunk by chunk,
    # so a multi-GB ISO never has to fit in memory.
    f = request.files.get("file")
    if not f or not f.filename:
        return _err("No file provided.")
    fname = os.path.basename(f.filename)
    if not fname.lower().endswith(".iso"):
        return _err("File must be a .iso image.")
    dest = os.path.join(backend.iso_dir(), fname)
    if os.path.exists(dest):
        return _err(f"An ISO named '{fname}' already exists.")
    try:
        f.save(dest)              # werkzeug streams to disk
        backend.finalize_iso(fname)
    except (OSError, BackendError) as e:
        try:
            if os.path.exists(dest):
                os.remove(dest)
        except OSError:
            pass
        return _err(f"Upload failed: {e}")
    return jsonify({"ok": True, "filename": fname})


@app.route("/api/isos/<filename>", methods=["DELETE"])
def api_delete_iso(filename):
    try:
        backend.delete_iso(filename)
    except BackendError as e:
        return _err(str(e))
    return jsonify({"ok": True})


@app.route("/api/update/check")
def api_update_check():
    return jsonify(updater.check())


@app.route("/api/update/apply", methods=["POST"])
def api_update_apply():
    running = jobs.any_running()
    if running:
        return _err(f"Can't restart FreeHV yet: {running.title} is running.")
    result = updater.apply_update()
    if not result.get("ok"):
        return jsonify(result), 400
    # Schedule a service restart shortly after responding, so the client gets
    # confirmation before the daemon goes down and systemd brings it back up.
    def _restart():
        time.sleep(1.5)
        try:
            subprocess.Popen(["systemctl", "restart", "freehv-manager"])
        except Exception:
            os._exit(0)  # fallback: exit; systemd Restart=on-failure recovers
    threading.Thread(target=_restart, daemon=True).start()
    return jsonify(result)


@app.route("/api/update/system", methods=["POST"])
def api_update_system():
    running = jobs.any_running()
    if running:
        return _err(f"Can't update packages yet: {running.title} is running.")
    result = updater.system_update()
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/vms/<name>/eject-iso", methods=["POST"])
def api_eject_iso(name):
    _require_idle(name)
    try:
        backend.eject_iso(name)
    except BackendError as e:
        return _err(str(e))
    return jsonify({"ok": True})


@app.route("/api/vms/<name>/cpu", methods=["POST"])
def api_set_cpu(name):
    _require_idle(name)
    restart = backend.set_cpu_mode(name, str(_body().get("mode", "")))
    return jsonify({"ok": True, "restart_required": restart})


@app.route("/api/vms/<name>/autostart", methods=["POST"])
def api_set_autostart(name):
    _require_idle(name)
    backend.set_autostart(name, _body().get("on") is True)
    return jsonify({"ok": True})


@app.route("/api/networks/lan", methods=["POST"])
def api_create_lan_net():
    return jsonify({"ok": True, "name": backend.create_lan_network()})


# --- background jobs -------------------------------------------------------
@app.route("/api/jobs")
def api_jobs():
    return jsonify(jobs.list())


@app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
def api_cancel_job(job_id):
    jobs.cancel(job_id)
    return jsonify({"ok": True})


# --- snapshots -------------------------------------------------------------
@app.route("/api/vms/<name>/snapshots")
def api_list_snapshots(name):
    return jsonify([s.to_dict() for s in backend.list_snapshots(name)])


@app.route("/api/vms/<name>/snapshots", methods=["POST"])
def api_create_snapshot(name):
    data = _body()
    snap = str(data.get("name", "")).strip()
    description = str(data.get("description", "")).strip()[:500]
    if not _NAME_RE.match(snap):
        return _err("Snapshot names can use letters, numbers, dots, dashes "
                    "and underscores (63 max).")
    if any(ord(c) < 32 and c not in "\n\t" for c in description):
        return _err("The description contains invalid characters.")
    job = jobs.start("snapshot", name, f"Snapshot {name} → {snap}",
                     lambda j: backend.create_snapshot(name, snap,
                                                       description, j))
    return jsonify(job.to_dict()), 202


@app.route("/api/vms/<name>/snapshots/<snap>/revert", methods=["POST"])
def api_revert_snapshot(name, snap):
    job = jobs.start("revert", name, f"Revert {name} to {snap}",
                     lambda j: backend.revert_snapshot(name, snap, j))
    return jsonify(job.to_dict()), 202


@app.route("/api/vms/<name>/snapshots/<snap>", methods=["DELETE"])
def api_delete_snapshot(name, snap):
    job = jobs.start("snapshot-delete", name,
                     f"Delete snapshot {snap} of {name}",
                     lambda j: backend.delete_snapshot(name, snap, j))
    return jsonify(job.to_dict()), 202


# --- hosts (pairing) -------------------------------------------------------
def _identity() -> dict:
    return cluster.identity(backend.host_id(), backend.host_info().hostname)


def _overview() -> dict:
    """Everything the console shows about this host, in one reply."""
    return {
        "host": backend.host_info().to_dict(),
        "vms": [v.to_dict() for v in backend.list_vms()],
        "pools": [p.to_dict() for p in backend.list_pools()],
        "networks": [n.to_dict() for n in backend.list_networks()],
        "isos": [i.to_dict() for i in backend.list_isos()],
        "jobs": jobs.list(),
        "maintenance": maintenance.state(),
        "version": updater.current_version(),
        # Who this host can send VMs to. Pairing is between two hosts, so the
        # answer differs from host to host.
        "peers": [{"id": p["id"], "name": p["name"]} for p in cluster.peers()],
    }


_peer_status: dict[str, dict] = {}      # id -> last overview + online, at
_peer_checking: set[str] = set()
_peer_lock = threading.Lock()


def _refresh_peer(peer: dict) -> None:
    try:
        st = {**cluster.call(peer, "overview"), "online": True, "error": None}
    except Exception as e:  # noqa: BLE001
        st = {"online": False, "error": str(e)}
    with _peer_lock:
        # Offline hosts keep showing what they last had.
        _peer_status[peer["id"]] = {**_peer_status.get(peer["id"], {}), **st,
                                    "at": time.time()}
        _peer_checking.discard(peer["id"])


def _peers_with_status() -> list[tuple[dict, dict]]:
    """Paired hosts with their last known state. Checks run in the background
    so one dead host can't stall the page."""
    out = []
    for p in cluster.peers():
        with _peer_lock:
            st = dict(_peer_status.get(p["id"], {}))
            working = any(j["status"] == "running" for j in st.get("jobs", []))
            due = (time.time() - st.pop("at", 0) > (0.8 if working else 4)
                   and p["id"] not in _peer_checking)
            if due:
                _peer_checking.add(p["id"])
        if due:
            threading.Thread(target=_refresh_peer, args=(p,),
                             daemon=True).start()
        out.append((p, {"online": None, "error": None, **st}))
    return out


@app.route("/api/overview")
def api_overview():
    """The whole cluster, this host first."""
    try:
        me = {**_overview(), "online": True, "error": None}
    except Exception as e:  # noqa: BLE001 -- still show the other hosts
        me = {"online": False, "error": str(e), "jobs": jobs.list(),
              "maintenance": maintenance.state(), "peers": []}
    hosts = [{**me, "id": "", "local": True,
              "name": socket.gethostname(), "address": None, "url": None}]
    for p, st in _peers_with_status():
        hosts.append({**st, "id": p["id"], "local": False, "name": p["name"],
                      "address": p["address"], "url": p["url"]})
    return jsonify({"hosts": hosts, "id": cluster.own_id()})


@app.route("/api/cluster")
def api_cluster():
    return jsonify({
        "hostname": backend.host_info().hostname,
        "maintenance": maintenance.state(),
        "peers": [{"id": p["id"], "name": p["name"], "address": p["address"],
                   "url": p["url"], "online": st["online"],
                   "error": st["error"],
                   "maintenance": bool(st.get("maintenance"))}
                  for p, st in _peers_with_status()]})


# What a paired host may do here on behalf of its logged-in admin: manage VMs
# and what they run on. Not passwords, 2FA, pairing, renaming or app updates.
_PEER_API = re.compile(
    r"^/api/(vms|isos|networks|jobs|maintenance|diag|repair)(/[^?]*)?(\?.*)?$")


@app.route("/api/peer/<peer_id>/<path:sub>",
           methods=["GET", "POST", "DELETE"])
def api_on_peer(peer_id, sub):
    """Run an API call on a paired host."""
    if request.environ.get("freehv.peer"):
        return _err("Calls can't be passed along a second time.", 403)
    path = "/api/" + quote(sub)
    if request.query_string:
        path += "?" + request.query_string.decode()
    status, body = _call_host(peer_id, request.method, path, _body())
    return jsonify(body), status


def _call_host(peer_id: str, verb: str, path: str, body: dict):
    """Run one of our API calls on any host ("" is this one).
    -> (HTTP status, reply)"""
    if not peer_id:
        return _call_self(verb, path, body, "self")
    peer = cluster.peer(peer_id)
    r = cluster.call(peer, "api", verb=verb, path=path, body=body)
    if verb != "GET":
        _refresh_peer(peer)         # so the page shows the change right away
    return r["status"], r["body"]


def _call_self(verb: str, path: str, body: dict, caller: str):
    # Through our own routes, so every check they make still applies.
    with app.test_client() as c:
        r = c.open(path, method=verb, json=body or {},
                   environ_overrides={"freehv.peer": caller})
    reply = r.get_json(silent=True)
    if reply is None:
        reply = {"error": f"HTTP {r.status_code}"}
    return r.status_code, reply


@app.route("/api/cluster/nonce", methods=["POST"])
def api_cluster_nonce():
    return jsonify({"nonce": cluster.new_nonce()})


@app.route("/api/cluster/call", methods=["POST"])
def api_cluster_call():
    """A signed request from a paired host."""
    try:
        peer, method, params = cluster.verify_call(_body())
    except BackendError as e:
        return _err(str(e), 403)
    if method == "info":
        return jsonify({"maintenance": maintenance.active()})
    if method == "overview":
        return jsonify(_overview())
    if method == "job":
        return jsonify(jobs.get(str(params.get("id"))))
    if method == "send_vm":
        return jsonify({"job": _start_migration(str(params.get("name")),
                                                peer).id})
    if method == "console_ticket":
        return jsonify({"ticket": _new_ticket(str(params.get("name")))})
    if method == "api":
        verb, path = str(params.get("verb")), str(params.get("path"))
        if (verb not in ("GET", "POST", "DELETE") or not _PEER_API.match(path)
                or ".." in path):
            return _err("Paired hosts can't do that.", 403)
        status, body = _call_self(verb, path, params.get("body"), peer["id"])
        return jsonify({"status": status, "body": body})
    return _err("Unknown request. Are both hosts on the same version?")


@app.route("/api/cluster/pair", methods=["POST"])
def api_cluster_pair():
    """Receiving side: another FreeHV host, holding our admin password, asks
    to be trusted. Same brute-force throttle as the login form."""
    ip = request.remote_addr or "?"
    wait = _login_locked(ip)
    if wait > 0:
        return _err(f"Too many attempts. Try again in {wait}s.", 429)
    data = _body()
    if not auth.verify(str(data.get("password", ""))):
        _login_fail(ip)
        return _err("incorrect admin password.", 403)
    if not auth.verify_code(str(data.get("code") or "")):
        _login_fail(ip)
        return _err("it uses two-factor login. Enter a current code from its "
                    "authenticator entry.", 403)
    _login_reset(ip)
    them = data.get("host")
    if not isinstance(them, dict):
        return _err("malformed pairing request.")
    me = _identity()
    cluster.trust(them, ip, me)
    return jsonify({"host": me})


@app.route("/api/cluster/peers", methods=["POST"])
def api_add_peer():
    data = _body()
    address = str(data.get("address", "")).strip()
    if not address:
        return _err("Enter the other host's address.")
    peer = cluster.request_pairing(address, str(data.get("password", "")),
                                   str(data.get("code") or ""), _identity())
    try:
        # Both channels: libvirt over SSH, and signed calls.
        backend.peer_status(peer["address"], cluster.libvirt_uri(peer))
        cluster.call(peer, "info")
    except BackendError as e:
        cluster.unpair(peer["id"])
        return _err("Paired, but this host couldn't then log in to the other "
                    f"one, so it was removed again. {e}")
    _refresh_peer(peer)
    return jsonify({"ok": True, "name": peer["name"]})


@app.route("/api/cluster/peers/<peer_id>", methods=["DELETE"])
def api_remove_peer(peer_id):
    running = jobs.any_running()
    if running and running.kind in ("migrate", "maintenance"):
        return _err(f"Wait for this to finish first: {running.title}.")
    st = maintenance.state()
    if st and st["peer_id"] == peer_id:
        return _err("Maintenance mode is using that host. End it first.")
    cluster.unpair(peer_id)
    return jsonify({"ok": True})


@app.route("/api/host/hostname", methods=["POST"])
def api_set_hostname():
    name = str(_body().get("name", "")).strip()
    if not _HOSTNAME_RE.match(name):
        return _err("Host names can use letters, numbers and dashes (63 max).")
    if cluster.peers():
        return _err("Remove the paired hosts first, then rename and pair "
                    "again.")
    if backend.host_info().mode == "mock":
        return _err("Renaming needs a real FreeHV host.")
    try:
        old = socket.gethostname()
        subprocess.run(["hostnamectl", "set-hostname", name], check=True,
                       capture_output=True, text=True, timeout=20)
        ensure_hosts_entry(name, old)
    except (OSError, subprocess.SubprocessError) as e:
        return _err(f"Could not rename: {getattr(e, 'stderr', None) or e}")
    return jsonify({"ok": True, "name": name})


# --- migration -------------------------------------------------------------
def _start_migration(name: str, peer: dict):
    return jobs.start(
        "migrate", name, f"Migrate {name} → {peer['name']}",
        lambda j: backend.migrate_vm(name, peer["address"],
                                     cluster.libvirt_uri(peer), j),
        cancellable=True)


def _open_peer(peer_id: str) -> dict:
    """A peer that's accepting VMs."""
    peer = cluster.peer(peer_id)
    if cluster.call(peer, "info")["maintenance"]:
        raise BackendError(f"'{peer['name']}' is in maintenance mode.")
    return peer


@app.route("/api/vms/<name>/migrate/<peer_id>")
def api_plan_migration(name, peer_id):
    _require_idle(name)
    peer = _open_peer(peer_id)
    plan = backend.plan_migration(name, peer["address"],
                                  cluster.libvirt_uri(peer))
    return jsonify(plan.to_dict())


@app.route("/api/vms/<name>/migrate/<peer_id>", methods=["POST"])
def api_migrate(name, peer_id):
    return jsonify(_start_migration(name, _open_peer(peer_id)).to_dict()), 202


# --- troubleshooting: reading ----------------------------------------------
@app.route("/api/diag/health")
def api_diag_health():
    return jsonify({"text": diag.health()})


@app.route("/api/diag/logs/<source>")
def api_diag_logs(source):
    lines = request.args.get("lines", 100, type=int)
    return jsonify({"text": diag.logs(source, lines)})


@app.route("/api/vms/<name>/details")
def api_vm_details(name):
    details = backend.vm_details(name)      # raises if there's no such VM
    return jsonify({"text": diag.redact(
        f"{details}\n\nQEMU log:\n{diag.vm_log(name)}")})


@app.route("/api/vms/<name>/screen")
def api_vm_screen(name):
    return jsonify({"png": base64.b64encode(
        backend.screenshot(name)).decode()})


# --- troubleshooting: repairs -----------------------------------------------
@app.route("/api/repair/network/<name>", methods=["POST"])
def api_repair_network(name):
    backend.start_network(name)
    return jsonify({"ok": True})


@app.route("/api/repair/pool/<name>", methods=["POST"])
def api_repair_pool(name):
    backend.start_pool(name)
    return jsonify({"ok": True})


@app.route("/api/repair/storage-permissions", methods=["POST"])
def api_repair_permissions():
    backend.fix_storage_permissions()
    return jsonify({"ok": True})


@app.route("/api/repair/libvirt", methods=["POST"])
def api_repair_libvirt():
    running = jobs.any_running()
    if running:
        return _err(f"Can't restart libvirt yet: {running.title} is running.")
    try:
        subprocess.run(["systemctl", "restart", "libvirtd"], check=True,
                       capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.SubprocessError) as e:
        return _err(f"Restart failed: {getattr(e, 'stderr', None) or e}")
    for _ in range(20):
        try:
            backend.list_vms()
            return jsonify({"ok": True})
        except Exception:  # noqa: BLE001
            time.sleep(1)
    return _err("libvirt was restarted but isn't answering.")


# --- AI assistant -----------------------------------------------------------
class _AssistantAccess:
    """Everything the assistant can reach, for every host in the cluster."""

    @staticmethod
    def _host_id(name: str) -> str:
        if name == socket.gethostname():
            return ""
        peers = {p["name"]: p["id"] for p in cluster.peers()}
        if name not in peers:
            raise BackendError(f"No host named '{name}'. Hosts: " + ", ".join(
                [socket.gethostname(), *peers]))
        return peers[name]

    def _call(self, host: str, verb: str, path: str, body=None) -> dict:
        status, reply = _call_host(self._host_id(host), verb, "/api" + path,
                                   body or {})
        if status >= 400:
            raise BackendError(str(reply.get("error")))
        return reply

    def get(self, host: str, path: str) -> dict:
        return self._call(host, "GET", path)

    def status(self) -> str:
        for p in cluster.peers():
            _refresh_peer(p)
        hosts = []
        try:
            me = {**_overview(), "online": True}
        except Exception as e:  # noqa: BLE001
            me = {"online": False, "error": str(e), "jobs": jobs.list()}
        for name, h in [(socket.gethostname(), me)] + [
                (p["name"], st) for p, st in _peers_with_status()]:
            hosts.append({"name": name, **{k: v for k, v in h.items()
                                           if k not in ("peers",)}})
        return diag.redact(json.dumps(hosts, indent=1))[:60_000]

    def prepare(self, action: str, host: str, vm: str, target: str):
        """Check a proposed change and return the function that makes it."""
        view = self._call(host, "GET", "/vms")
        at = f"/vms/{quote(vm, safe='')}"
        if vm and vm not in [v["name"] for v in view]:
            raise BackendError(f"There's no VM '{vm}' on {host}.")
        dest = quote(target, safe="")
        if action == "migrate_vm":
            hid = self._host_id(host)
            peers = (cluster.peers() if not hid else
                     _peer_status.get(hid, {}).get("peers", []))
            dest = next((p["id"] for p in peers if p["name"] == target), None)
            if not dest:
                raise BackendError(f"{host} isn't paired with '{target}'.")
            plan = self._call(host, "GET", f"{at}/migrate/{dest}")
            if not plan["ok"]:
                raise BackendError("That can't move now: " + " ".join(
                    c["text"] for c in plan["checks"]
                    if c["level"] == "block"))
        path, body = {
            "start_vm": (f"{at}/start", {}),
            "shutdown_vm": (f"{at}/shutdown", {}),
            "force_off_vm": (f"{at}/force-off", {}),
            "eject_iso": (f"{at}/eject-iso", {}),
            "set_cpu_host": (f"{at}/cpu", {"mode": "host"}),
            "set_cpu_compatible": (f"{at}/cpu", {"mode": "compatible"}),
            "take_snapshot": (f"{at}/snapshots", {
                "name": time.strftime("assistant-%Y%m%d-%H%M%S"),
                "description": "Taken by the assistant"}),
            "migrate_vm": (f"{at}/migrate/{dest}", {}),
            "start_network": (f"/repair/network/{dest}", {}),
            "start_pool": (f"/repair/pool/{dest}", {}),
            "fix_storage_permissions": ("/repair/storage-permissions", {}),
            "restart_libvirt": ("/repair/libvirt", {}),
        }[action]
        return lambda: self._do(host, path, body)

    def _do(self, host: str, path: str, body: dict) -> str:
        r = self._call(host, "POST", path, body)
        if "id" not in r:               # done already
            return ("Accepted. The VM must be shut down and started to use it."
                    if r.get("restart_required") else "OK")
        while r["status"] == "running":
            time.sleep(1)
            r = next((j for j in self._call(host, "GET", "/jobs")
                      if j["id"] == r["id"]), {"status": "lost",
                                               "message": "task disappeared"})
        if r["status"] != "done":
            raise BackendError(r["message"])
        return r["message"]


assistant = Assistant(config_dir(), _AssistantAccess())


@app.route("/api/assistant/settings", methods=["GET", "POST", "DELETE"])
def api_assistant_settings():
    if request.method == "DELETE":
        assistant.settings.clear()
    if request.method != "POST":
        return jsonify(assistant.settings.public())
    d = _body()
    return jsonify(assistant.settings.save(*(
        str(d.get(k) or "") for k in ("provider", "url", "model", "key"))))


def _message() -> str:
    text = str(_body().get("text", "")).strip()[:8000]
    if not text:
        raise BackendError("Type a message.")
    return text


@app.route("/api/assistant/chats", methods=["POST"])
def api_assistant_new():
    return jsonify(assistant.start(_message()).to_dict()), 201


@app.route("/api/assistant/chats/<cid>")
def api_assistant_chat(cid):
    return jsonify(assistant.get(cid).to_dict())


@app.route("/api/assistant/chats/<cid>/<what>", methods=["POST"])
def api_assistant_act(cid, what):
    chat = assistant.get(cid)
    if what == "say":
        chat.say(_message())
    elif what == "stop":
        chat.stop()
    elif what == "decide":
        d = _body()
        chat.decide(d.get("event"), d.get("approve") is True)
    else:
        return _err("Not found.", 404)
    return jsonify(chat.to_dict())


# --- maintenance mode ------------------------------------------------------
@app.route("/api/maintenance/plan/<peer_id>")
def api_maintenance_plan(peer_id):
    return jsonify(maintenance.plan(peer_id))


@app.route("/api/maintenance", methods=["POST"])
def api_maintenance_start():
    if backend.host_info().mode != "kvm":
        return _err("Maintenance mode needs a real FreeHV host.")
    data = _body()
    job = maintenance.start(str(data.get("peer_id")),
                            update=data.get("update") is True,
                            reboot=data.get("reboot") is True,
                            shutdown_blocked=data.get("shutdown_blocked") is True)
    return jsonify(job.to_dict()), 202


@app.route("/api/maintenance/return", methods=["POST"])
def api_maintenance_return():
    return jsonify(maintenance.bring_back().to_dict()), 202


@app.route("/api/maintenance", methods=["DELETE"])
def api_maintenance_end():
    maintenance.end()
    return jsonify({"ok": True})


@app.route("/api/vms/<name>/console-info")
def api_console_info(name):
    """Tell the UI whether a live console is available (without exposing the
    raw VNC endpoint to the browser — the browser only ever talks to our
    WebSocket proxy)."""
    try:
        backend.console_info(name)
    except BackendError as e:
        return jsonify({"available": False, "reason": str(e)}), 200
    return jsonify({"available": True, "ws_path": f"/ws/console/{name}"})


# --- the VNC WebSocket <-> TCP proxy --------------------------------------
_tickets: dict[str, tuple[str, float]] = {}
_ticket_lock = threading.Lock()


def _new_ticket(name: str) -> str:
    """One-time, 30-second pass for a paired host to open a VM's screen."""
    ticket, now = secrets.token_urlsafe(32), time.time()
    with _ticket_lock:
        for t in [t for t, (_, exp) in _tickets.items() if exp < now]:
            del _tickets[t]
        _tickets[ticket] = (name, now + 30)
    return ticket


def _ticket_ok(name: str) -> bool:
    with _ticket_lock:
        vm, expires = _tickets.pop(request.args.get("ticket", ""), ("", 0))
    return vm == name and time.time() < expires


def _open_screen(name: str, peer_id: str):
    """-> (receive, send, close) for a VM's VNC stream, here or on a peer."""
    if peer_id:
        peer = cluster.peer(peer_id)
        ticket = cluster.call(peer, "console_ticket", name=name)["ticket"]
        base = peer["url"].replace("http", "ws", 1)
        if peer["cert"]:
            u = urlparse(peer["url"])
            base = "ws://127.0.0.1:%d" % serve.tls_forward(
                u.hostname, u.port, cluster.tls_context(peer["cert"]))
        far = WebSocketClient(
            f"{base}/ws/console/{quote(name)}?ticket={ticket}",
            receive_bytes=65536)
        return far.receive, far.send, far.close
    ci = backend.console_info(name)
    tcp = socket.create_connection((ci.host, ci.port), timeout=5)
    tcp.settimeout(None)

    def close():
        try:
            tcp.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        tcp.close()
    return lambda: tcp.recv(65536), tcp.sendall, close


@sock.route("/ws/console/<name>")
def ws_console(ws, name):
    """Bridge one browser WebSocket to one guest's VNC stream.

    Two pumps run concurrently: the background thread copies guest->browser,
    the main loop copies browser->guest. Either side closing tears down both.
    """
    by_ticket = "ticket" in request.args
    if not (_ticket_ok(name) if by_ticket
            else not auth.enabled or session.get("authed")):
        print(f"[freehv] rejected unauthenticated console request for '{name}'",
              file=sys.stderr)
        return  # close without proxying

    try:
        # A ticket is only for this host's VMs; it can't hop onward.
        receive, send, close = _open_screen(
            name, "" if by_ticket else request.args.get("host", ""))
    except Exception as e:  # noqa: BLE001
        print(f"[freehv] console for '{name}' failed: {e}", file=sys.stderr)
        return  # returning closes the WebSocket

    stop = threading.Event()

    def guest_to_browser():
        try:
            while not stop.is_set():
                data = receive()
                if not data:
                    break
                ws.send(data)               # binary RFB frame to noVNC
        except Exception:
            pass
        finally:
            stop.set()
            try:
                ws.close()                  # unblocks the loop below
            except Exception:
                pass

    pump = threading.Thread(target=guest_to_browser, daemon=True)
    pump.start()

    try:
        while not stop.is_set():
            msg = ws.receive()              # blocks; None on browser close
            if msg is None:
                break
            if isinstance(msg, str):
                msg = msg.encode()
            send(msg)                       # browser keystrokes/clicks to guest
    except Exception:
        pass
    finally:
        stop.set()
        try:
            close()
        except Exception:
            pass


if __name__ == "__main__":
    maintenance.resume()        # finish what a maintenance reboot interrupted
    serve.run(app, _tls)
