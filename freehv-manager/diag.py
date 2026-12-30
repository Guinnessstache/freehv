"""Read-only facts about this host, for troubleshooting.

Output goes to an AI model, possibly in the cloud, so everything passes
through redact() first.
"""

from __future__ import annotations

import os
import re
import struct
import subprocess
import zlib
from pathlib import Path

_MAX = 20_000           # characters per answer

_SECRET = re.compile(
    r"(?i)((?:password|passwd|passphrase|secret|token|ticket|api[-_ ]?key|"
    r"authorization|credential)s?[\"']?\s*(?:is|[:=])\s*(?:bearer\s+)?[\"']?)"
    r"[^\s\"',;&]+")
_KEYLIKE = re.compile(r"\b(?:sk-[\w-]{12,}|gh[pousr]_\w{20,}|AKIA\w{16})\b"
                      r"|-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END[^-]*-----|\Z)",
                      re.S)


def redact(text: str) -> str:
    return _KEYLIKE.sub("[removed]", _SECRET.sub(r"\1[removed]", text))


def _clip(text: str) -> str:
    text = redact(text)
    # Newest lines are at the end, and matter most.
    return text if len(text) <= _MAX else "[older lines cut]\n" + text[-_MAX:]


def _cmd(*cmd: str) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                           errors="replace")
        return (r.stdout or r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"({cmd[0]} unavailable: {e})"


_LOGS = {
    "freehv": ["-u", "freehv-manager"],
    "libvirt": ["-u", "libvirtd", "-u", "virtqemud", "-u", "virtlogd"],
    "kernel": ["-k", "-p", "warning"],
    "errors": ["-p", "err", "-b"],
}


def logs(source: str, lines: int) -> str:
    if source not in _LOGS:
        return f"Unknown log. Choose from: {', '.join(_LOGS)}."
    return _clip(_cmd("journalctl", "--no-pager", "-o", "short-iso", "-n",
                      str(max(1, min(lines, 400))), *_LOGS[source])) or "(empty)"


def vm_log(name: str) -> str:
    """QEMU's own log for a VM. Caller has checked the VM exists."""
    path = Path("/var/log/libvirt/qemu") / f"{name}.log"
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 2 * _MAX))
            return _clip(f.read().decode(errors="replace"))
    except OSError as e:
        return f"(no log: {e.strerror})"


def health() -> str:
    parts = {
        "Load average, CPUs": f"{_read('/proc/loadavg')} ({os.cpu_count()} CPUs)",
        "Memory": _cmd("free", "-m"),
        "Disk space": _cmd("df", "-h", "-x", "tmpfs", "-x", "devtmpfs"),
        "KVM available": "yes" if os.path.exists("/dev/kvm") else
                         "NO: /dev/kvm is missing. VT-x/AMD-V may be off in the BIOS.",
        "Failed services": _cmd("systemctl", "--failed", "--no-legend",
                                "--plain") or "none",
        "Services": _cmd("systemctl", "is-active", "libvirtd", "ssh",
                         "freehv-manager"),
        "Clock synchronised": _cmd("timedatectl", "show", "-p",
                                   "NTPSynchronized", "--value"),
        "Uptime": _cmd("uptime", "-p"),
        "Network interfaces": _cmd("ip", "-br", "addr"),
    }
    return _clip("\n\n".join(f"## {k}\n{v}" for k, v in parts.items()))


def _read(path: str) -> str:
    try:
        return Path(path).read_text().strip()
    except OSError as e:
        return str(e)


def ppm_to_png(data: bytes) -> bytes:
    """libvirt screenshots are PPM; models want PNG. Halved in size until
    1280 wide or less, by dropping pixels: text stays readable."""
    m = re.match(rb"P6\s+(?:#[^\n]*\s+)*(\d+)\s+(\d+)\s+255\s", data)
    if not m:
        raise ValueError("unexpected screenshot format")
    w, h = int(m[1]), int(m[2])
    px, step = data[m.end():], 1
    while w // step > 1280:
        step *= 2
    rows = []
    for y in range(0, h - h % step, step):
        row = px[y * w * 3:(y + 1) * w * 3]
        if step > 1:
            row = b"".join(row[x * 3:x * 3 + 3]
                           for x in range(0, w - w % step, step))
        rows.append(b"\0" + row)

    def chunk(kind, body):
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body)))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w // step, h // step,
                                         8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows)))
            + chunk(b"IEND", b""))
