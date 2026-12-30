"""FreeHV authentication.

Single-admin auth suitable for an appliance: one hashed password plus a
persisted Flask secret key. On first run, the password comes from
FREEHV_ADMIN_PASSWORD, or a strong random one is generated and printed to the
console (the appliance prints its initial login on first boot). The password
is stored only as a salted PBKDF2 hash.

Two-factor login (TOTP, any authenticator app) is optional and turned on in the
UI. Locked out? On the host itself:

    sudo python3 /opt/freehv/freehv-manager/auth.py reset-2fa

Set FREEHV_AUTH=off to disable auth entirely — DEV ONLY, never on a network.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import sys
import threading
import time
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash


def config_dir() -> Path:
    candidate = Path(os.environ.get("FREEHV_CONFIG_DIR", "/var/lib/freehv"))
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        probe = candidate / ".write-test"
        probe.write_text("ok")
        probe.unlink()
        return candidate
    except OSError:
        fallback = Path.home() / ".freehv"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _totp(secret: str, step: int) -> str:
    """RFC 6238: 6 digits, 30 seconds, SHA-1 (what every app supports)."""
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", step),
                   hashlib.sha1).digest()
    pos = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[pos:pos + 4])[0] & 0x7FFFFFFF) % 10**6:06d}"


def _hash_recovery(code: str) -> str:
    # 50 random bits each and rate-limited, so a fast hash is enough.
    return hashlib.sha256(code.replace("-", "").lower().encode()).hexdigest()


class Auth:
    def __init__(self) -> None:
        self.enabled = os.environ.get("FREEHV_AUTH", "on").lower() not in (
            "off", "0", "false", "no")
        self._path = config_dir() / "auth.json"
        self._lock = threading.RLock()
        self._pending: str | None = None    # 2FA secret awaiting confirmation
        self._data = self._load_or_init()

    def _load_or_init(self) -> dict:
        if self._path.exists():
            try:
                return json.loads(self._path.read_text())
            except (json.JSONDecodeError, OSError):
                pass  # corrupt — re-init below

        password = os.environ.get("FREEHV_ADMIN_PASSWORD")
        generated = password is None
        if generated:
            password = secrets.token_urlsafe(12)

        data = {
            "secret_key": secrets.token_hex(32),
            "password_hash": generate_password_hash(password),
        }
        self._write(data)

        if generated:
            line = "=" * 64
            print(f"\n{line}", file=sys.stderr)
            print(f"[freehv] Initial admin password:  {password}", file=sys.stderr)
            print(f"[freehv] Stored hashed at {self._path}. Change it in the UI.",
                  file=sys.stderr)
            print(f"{line}\n", file=sys.stderr)
        return data

    def _write(self, data: dict) -> None:
        tmp = self._path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data))
        tmp.replace(self._path)
        self._data = data

    @property
    def secret_key(self) -> str:
        return self._data["secret_key"]

    def verify(self, password: str | None) -> bool:
        return check_password_hash(self._data["password_hash"], password or "")

    def set_password(self, new_password: str) -> None:
        data = dict(self._data)
        data["password_hash"] = generate_password_hash(new_password)
        self._write(data)

    # --- two-factor ------------------------------------------------------
    def _reload(self) -> None:
        """Pick up a reset-2fa run from the command line."""
        try:
            self._data = json.loads(self._path.read_text())
        except (OSError, json.JSONDecodeError):
            pass

    @property
    def totp_enabled(self) -> bool:
        self._reload()
        return bool(self._data.get("totp"))

    def begin_totp(self) -> str:
        self._pending = base64.b32encode(secrets.token_bytes(20)).decode()
        return self._pending

    def _match(self, secret: str, code: str, after: int) -> int | None:
        """The time step `code` is valid for (one step of clock drift either
        way), ignoring steps already used so a code works only once."""
        now = int(time.time() // 30)
        for step in (now, now - 1, now + 1):
            if step > after and hmac.compare_digest(_totp(secret, step), code):
                return step
        return None

    def enable_totp(self, code: str) -> list[str] | None:
        """Turn 2FA on once the app proves it works. Returns recovery codes."""
        with self._lock:
            code = code.replace(" ", "")
            step = self._pending and self._match(self._pending, code, 0)
            if not step:
                return None
            codes = [f"{r[:5]}-{r[5:]}" for r in (
                base64.b32encode(secrets.token_bytes(7)).decode()[:10].lower()
                for _ in range(8))]
            self._write({**self._data, "totp": {
                "secret": self._pending, "last": step,
                "recovery": [_hash_recovery(c) for c in codes]}})
            self._pending = None
            return codes

    def verify_code(self, code: str | None) -> bool:
        """A current app code or an unused recovery code. True if 2FA is off."""
        with self._lock:
            if not self.totp_enabled:
                return True
            t = dict(self._data["totp"])
            code = (code or "").replace(" ", "")
            step = self._match(t["secret"], code, t["last"])
            if step:
                t["last"] = step
            elif _hash_recovery(code) in t["recovery"]:
                t["recovery"] = [h for h in t["recovery"]
                                 if h != _hash_recovery(code)]
            else:
                return False
            self._write({**self._data, "totp": t})
            return True

    def disable_totp(self) -> None:
        with self._lock:
            self._reload()
            self._write({k: v for k, v in self._data.items() if k != "totp"})


if __name__ == "__main__":
    if sys.argv[1:] != ["reset-2fa"]:
        sys.exit("usage: auth.py reset-2fa")
    Auth().disable_totp()
    print("Two-factor login is off. Sign in with just the password.")
