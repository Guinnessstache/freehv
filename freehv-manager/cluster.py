"""Pairing FreeHV hosts so VMs can move between them.

Pairing exchanges SSH public keys. After that, all host-to-host control
traffic is libvirt over SSH, authenticated with those keys:

- Each host has its own ed25519 key in <config>/cluster/.
- A paired host's key goes in root's authorized_keys, locked to that host's IP
  and to a single forced command (libvirt's virt-ssh-helper). It can't open a
  shell or forward ports. Control of libvirt is still effectively control of
  the box, so only pair hosts you administer.
- The peer's SSH host keys are pinned at pairing time.

The peer's admin password authorises the pairing. It is sent once and never
stored. Certificates are exchanged at the same time and pinned, so every later
connection is authenticated both ways. The pairing request itself has nothing
to check the certificate against (like a first SSH connection), so pair over a
network you trust.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from backends import BackendError

_KEY_RE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) "
                     r"[A-Za-z0-9+/]+={0,3}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
_ID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")
_HELPER = "/usr/bin/virt-ssh-helper"


def _clean_key(raw) -> str:
    """'type base64' only. Anything else (options, newlines) is rejected, since
    this text ends up in authorized_keys and known_hosts."""
    key = " ".join(str(raw).strip(" \n").split(" ")[:2])
    if not _KEY_RE.match(key):
        raise BackendError("The other host sent an invalid SSH key.")
    return key


def ensure_hosts_entry(name: str, old: str | None = None,
                       path: Path = Path("/etc/hosts")) -> None:
    """Make this host's own name resolve locally.

    libvirt looks it up whenever it's asked for the hostname, and during a
    migration's switchover. If that has to time out in DNS, the console hangs
    and a migrating guest stays paused for the whole wait (12 s when measured).
    """
    lines = path.read_text().splitlines()
    out, found = [], False
    for ln in lines:
        fields = ln.split("#")[0].split()
        if fields and name in fields[1:]:
            found = True
        elif old and fields and fields[0] == "127.0.1.1" and old in fields[1:]:
            ln, found = f"127.0.1.1\t{name}", True
        out.append(ln)
    if not found:
        out.append(f"127.0.1.1\t{name}")
    if out != lines:
        path.write_text("\n".join(out) + "\n")


class Cluster:
    def __init__(self, config_dir: Path, own_id, cert: str | None = None,
                 port: int = 5443, ssh_dir: Path | None = None) -> None:
        self.own_id = own_id            # callable: this host's UUID
        self._cert, self._port = cert, port     # what this host serves
        self._dir = Path(config_dir) / "cluster"
        self._peers_file = self._dir / "peers.json"
        self._ssh = ssh_dir or Path("/root/.ssh")
        self._lock = threading.Lock()
        self._nonces: dict[str, float] = {}

    @property
    def key_path(self) -> Path:
        return self._dir / "id_ed25519"

    # --- peers -----------------------------------------------------------
    def peers(self) -> list[dict]:
        try:
            return json.loads(self._peers_file.read_text())
        except FileNotFoundError:
            return []
        except (OSError, json.JSONDecodeError) as e:
            raise BackendError(f"Could not read the paired-host list: {e}")

    def peer(self, peer_id: str) -> dict:
        for p in self.peers():
            if p["id"] == peer_id:
                return p
        raise BackendError("That host isn't paired with this one.")

    def _save(self, peers: list[dict]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._peers_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(peers, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self._peers_file)

    # --- identity --------------------------------------------------------
    def identity(self, host_id: str, hostname: str) -> dict:
        """What this host tells a peer about itself."""
        if not self.key_path.exists():
            self._dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self._dir, 0o700)
            try:
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                                "-C", "freehv", "-f", str(self.key_path)],
                               check=True, capture_output=True, text=True)
            except (OSError, subprocess.CalledProcessError) as e:
                raise BackendError(f"Could not create this host's key: {e}")
        host_keys = [_clean_key(p.read_text())
                     for p in sorted(Path("/etc/ssh").glob("ssh_host_*_key.pub"))
                     if not p.name.startswith("ssh_host_dsa")]
        if not host_keys or not Path(_HELPER).exists():
            raise BackendError(
                f"'{hostname}' is missing its SSH server or {_HELPER}. "
                "Install openssh-server and libvirt-daemon on it.")
        return {"id": host_id, "name": hostname, "host_keys": host_keys,
                "cert": self._cert, "port": self._port,
                "public_key": _clean_key(
                    self.key_path.with_suffix(".pub").read_text())}

    # --- pairing ---------------------------------------------------------
    def request_pairing(self, url: str, password: str, code: str,
                        me: dict) -> dict:
        """Initiator side: introduce ourselves to `url` and trust its reply."""
        url = url.strip()
        u = urlparse(url if "://" in url else "https://" + url)
        try:
            port = u.port
        except ValueError:
            raise BackendError("That address has an invalid port.")
        if u.scheme not in ("http", "https") or not u.hostname:
            raise BackendError("Enter the other host's address, "
                               "like 192.168.1.62.")
        try:
            addr = socket.getaddrinfo(u.hostname, None, socket.AF_INET,
                                      socket.SOCK_STREAM)[0][4][0]
        except OSError:
            raise BackendError(f"Can't resolve '{u.hostname}'.")
        if u.scheme == "http" and not self._redirects(addr, port or 5050):
            base = f"http://{addr}:{port or 5050}"      # it has TLS turned off
        else:
            # 5050 is only a redirect; people paste it from old bookmarks.
            base = f"https://{addr}:{5443 if port in (None, 5050) else port}"
        reply = self._post(base, "/api/cluster/pair",
                           {"password": password, "code": code, "host": me})
        return self.trust(reply.get("host") or {}, addr, me)

    @staticmethod
    def _redirects(addr: str, port: int) -> bool:
        """Does this HTTP port just point at HTTPS? Asked before the password
        is sent, so it never crosses the network in the clear needlessly."""
        conn = http.client.HTTPConnection(addr, port, timeout=5)
        try:
            conn.request("GET", "/")
            return (conn.getresponse().getheader("Location") or "").startswith(
                "https://")
        except (OSError, http.client.HTTPException):
            return True
        finally:
            conn.close()

    @staticmethod
    def tls_context(cert: str | None) -> ssl.SSLContext:
        """Accept exactly `cert`, or anything while pairing (cert=None)."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False      # the pinned certificate is the identity
        if cert:
            ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
            ctx.load_verify_locations(cadata=cert)
        else:
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _post(self, base: str, path: str, body: dict,
              cert: str | None = None, timeout: int = 60) -> dict:
        req = urllib.request.Request(
            base + path, method="POST", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            # The peer is on the LAN; never go through a configured proxy.
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=self.tls_context(cert)))
            with opener.open(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                msg = json.load(e).get("error")
            except Exception:  # noqa: BLE001
                msg = None
            if e.code in (404, 405) or (e.code == 401 and msg == "Unauthorized."):
                msg = "it's running an older FreeHV. Update it first."
            raise BackendError(f"The other host refused: {msg or e}")
        except (OSError, ValueError, http.client.HTTPException) as e:
            why = getattr(e, "reason", e)
            if isinstance(why, ssl.SSLCertVerificationError):
                why = ("its certificate isn't the one it had when you paired. "
                       "If you reinstalled it or changed its certificate, "
                       "unpair and pair again.")
            raise BackendError(f"Couldn't reach FreeHV at {base}: {why}")

    # --- signed calls between paired hosts --------------------------------
    # Used for the few things libvirt can't express, like "send that VM back".
    # The caller signs with the SSH key exchanged at pairing. A one-time nonce
    # from the receiver stops replays without relying on synced clocks.
    _NS = "freehv-peer-call"

    @staticmethod
    def _message(to: str, frm: str, nonce: str, method: str,
                 params: dict) -> bytes:
        return json.dumps([to, frm, nonce, method, params],
                          sort_keys=True).encode()

    def new_nonce(self) -> str:
        now, nonce = time.time(), secrets.token_hex(16)
        with self._lock:
            self._nonces = {n: t for n, t in self._nonces.items()
                            if now - t < 60}
            if len(self._nonces) >= 1000:
                raise BackendError("Too many requests.")
            self._nonces[nonce] = now
        return nonce

    def call(self, peer: dict, method: str, **params) -> dict:
        # Status checks run constantly and mustn't wait long on a hung host.
        timeout = 10 if method == "overview" else 60
        me = self.own_id()
        nonce = str(self._post(peer["url"], "/api/cluster/nonce", {},
                               peer["cert"], 10)["nonce"])
        try:
            sig = subprocess.run(
                ["ssh-keygen", "-q", "-Y", "sign", "-f", str(self.key_path),
                 "-n", self._NS],
                input=self._message(peer["id"], me, nonce, method, params),
                check=True, capture_output=True).stdout.decode()
        except (OSError, subprocess.CalledProcessError) as e:
            raise BackendError(f"Could not sign the request: {e}")
        return self._post(peer["url"], "/api/cluster/call", {
            "from": me, "nonce": nonce, "method": method, "params": params,
            "signature": sig}, peer["cert"], timeout)

    def verify_call(self, data: dict) -> tuple[dict, str, dict]:
        """-> (peer, method, params), or raises."""
        denied = BackendError("Request not signed by a paired host.")
        nonce, method = str(data.get("nonce")), str(data.get("method"))
        params = data.get("params")
        with self._lock:
            issued = self._nonces.pop(nonce, 0)
        if time.time() - issued > 60 or not isinstance(params, dict):
            raise denied
        try:
            peer = self.peer(str(data.get("from")))
        except BackendError:
            raise denied
        with tempfile.TemporaryDirectory() as d:
            signers, sig = Path(d) / "signers", Path(d) / "sig"
            signers.write_text(f"peer {peer['public_key']}\n")
            sig.write_text(str(data.get("signature")))
            r = subprocess.run(
                ["ssh-keygen", "-q", "-Y", "verify", "-f", str(signers), "-I",
                 "peer", "-n", self._NS, "-s", str(sig)],
                input=self._message(self.own_id(), peer["id"], nonce, method,
                                    params), capture_output=True)
        if r.returncode:
            raise denied
        return peer, method, params

    def trust(self, them: dict, addr: str, me: dict) -> dict:
        """Record a peer: pin its host keys and let its key drive libvirt."""
        addr = str(ipaddress.ip_address(addr))
        pid, name = str(them.get("id", "")), str(them.get("name", ""))
        if not _ID_RE.match(pid) or not _NAME_RE.match(name):
            raise BackendError("The other host sent invalid details.")
        pub = _clean_key(them.get("public_key", ""))
        host_keys = [_clean_key(k) for k in list(them.get("host_keys") or [])[:8]]
        if not host_keys:
            raise BackendError("The other host sent no SSH host keys.")
        cert, port = them.get("cert"), them.get("port")
        if not isinstance(port, int) or not 0 < port < 65536:
            raise BackendError("The other host sent invalid details.")
        if cert is not None:
            try:
                self.tls_context(str(cert))
            except (ssl.SSLError, ValueError):
                raise BackendError("The other host sent a bad certificate.")
        url = f"{'https' if cert else 'http'}://{addr}:{port}"
        if pub == me["public_key"]:
            raise BackendError("That's this host. Enter a different one.")
        # libvirt refuses to migrate between hosts it can't tell apart.
        if name.split(".")[0].lower() == me["name"].split(".")[0].lower():
            raise BackendError(
                f"Both hosts are named '{name}', and libvirt won't migrate "
                "between hosts with the same name. Rename one (Hosts → Rename), "
                "then pair again.")
        if pid.lower() == me["id"].lower():
            raise BackendError(
                "Both hosts report the same hardware ID (common on some "
                "consumer motherboards). On one of them set host_uuid_source = "
                "\"machine-id\" in /etc/libvirt/libvirtd.conf and reboot it.")

        with self._lock:
            peers = [p for p in self.peers()
                     if p["id"] != pid and p["address"] != addr]
            for stale in (p for p in self.peers() if p not in peers):
                self._forget_ssh(stale)
            peer = {"id": pid, "name": name, "address": addr, "url": url,
                    "public_key": pub, "cert": cert}
            self._forget_ssh(peer)
            self._append("authorized_keys",
                         f'from="{addr}",restrict,command="{_HELPER} '
                         f'qemu:///system" {pub} freehv-peer-{pid}\n')
            self._append("known_hosts", "".join(
                f"{addr} {k} freehv-peer-{pid}\n" for k in host_keys))
            self._save(peers + [peer])
        return peer

    def unpair(self, peer_id: str) -> None:
        with self._lock:
            peer = self.peer(peer_id)
            self._forget_ssh(peer)
            self._save([p for p in self.peers() if p["id"] != peer_id])

    # --- ssh files -------------------------------------------------------
    def _append(self, name: str, text: str) -> None:
        self._ssh.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._ssh / name
        old = path.read_text() if path.exists() else ""
        if old and not old.endswith("\n"):
            old += "\n"
        self._replace(path, old + text)

    def _forget_ssh(self, peer: dict) -> None:
        tag = f"freehv-peer-{peer['id']}"
        for name in ("authorized_keys", "known_hosts"):
            path = self._ssh / name
            if not path.exists():
                continue
            lines = path.read_text().splitlines(keepends=True)
            keep = [ln for ln in lines if not ln.rstrip().endswith(tag)]
            if name == "known_hosts":
                # A reinstalled box has new host keys; drop unhashed old ones.
                keep = [ln for ln in keep
                        if ln.split(" ")[0] != peer["address"]]
            if keep != lines:
                self._replace(path, "".join(keep))

    @staticmethod
    def _replace(path: Path, text: str) -> None:
        tmp = path.with_name(path.name + ".freehv-tmp")
        tmp.write_text(text)
        os.chmod(tmp, 0o600)
        tmp.replace(path)

    # --- connecting ------------------------------------------------------
    def libvirt_uri(self, peer: dict) -> str:
        return (f"qemu+ssh://root@{peer['address']}/system?"
                f"keyfile={self.key_path}&no_tty=1&proxy=native")
