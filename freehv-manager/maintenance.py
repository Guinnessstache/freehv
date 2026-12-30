"""Maintenance mode: empty this host, optionally update and reboot it, then
bring its VMs back.

Progress is saved to <config>/maintenance.json before each phase, because the
job has to survive the reboot it causes. Phases:

  evacuating -> updating -> rebooting -> returning -> (file removed)
             \\-> holding    nothing to update or reboot; waits for the user
  any failure -> stopped    VMs stay where they are; waits for the user

Powered-off VMs aren't moved: rebooting under them is harmless.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import updater
from backends import BackendError
from jobs import JobCancelled

HOST = "(host)"          # job key; can't collide with a VM name
_SHUTDOWN_WAIT = 180
_RETURN_TRIES = 8        # networks and pools may still be coming up at boot
_RETURN_PAUSE = 15


def _boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


class Maintenance:
    def __init__(self, backend, cluster, jobs, config_dir: Path) -> None:
        self._b, self._c, self._jobs = backend, cluster, jobs
        self._file = Path(config_dir) / "maintenance.json"
        self._lock = threading.Lock()

    # --- saved state -----------------------------------------------------
    def state(self) -> dict | None:
        try:
            return json.loads(self._file.read_text())
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as e:
            raise BackendError(f"Could not read maintenance state: {e}")

    def _save(self, st: dict) -> None:
        tmp = self._file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2)
            f.flush()
            os.fsync(f.fileno())        # a reboot may be moments away
        tmp.replace(self._file)

    def active(self) -> bool:
        return self.state() is not None

    # --- plan ------------------------------------------------------------
    def plan(self, peer_id: str) -> dict:
        """Which running VMs can move to this peer, and do they fit together?"""
        peer = self._c.peer(peer_id)
        uri = self._c.libvirt_uri(peer)
        vms, memory, disk, free_mem, free_disk = [], 0, 0, None, None
        for vm in self._b.list_vms():
            if vm.state == "stopped":
                continue
            p = self._b.plan_migration(vm.name, peer["address"], uri)
            blocks = [c.text for c in p.checks if c.level == "block"]
            vms.append({"name": vm.name, "ok": p.ok, "reasons": blocks,
                        "warnings": [c.text for c in p.checks
                                     if c.level == "warn"]})
            if p.ok:
                memory += p.memory_mb
                disk += p.copy_bytes
                free_mem, free_disk = p.free_memory_mb, p.free_bytes
        problem = None
        if free_mem is not None and memory > free_mem:
            problem = (f"These VMs need {memory} MB of memory together; "
                       f"'{peer['name']}' has {free_mem} MB available.")
        elif free_disk is not None and disk > free_disk:
            problem = (f"These VMs need {disk / 1e9:.1f} GB of disk together; "
                       f"'{peer['name']}' has {free_disk / 1e9:.1f} GB free.")
        return {"vms": vms, "problem": problem}

    # --- entering --------------------------------------------------------
    def start(self, peer_id: str, update: bool, reboot: bool,
              shutdown_blocked: bool):
        peer = self._c.peer(peer_id)
        with self._lock:
            if self.active():
                raise BackendError("This host is already in maintenance mode.")
            other = self._jobs.any_running()
            if other:
                raise BackendError(f"Wait for this to finish: {other.title}.")
            if self._c.call(peer, "info")["maintenance"]:
                raise BackendError(f"'{peer['name']}' is in maintenance mode "
                                   "itself.")
            plan = self.plan(peer_id)
            if plan["problem"]:
                raise BackendError(plan["problem"])
            blocked = [v["name"] for v in plan["vms"] if not v["ok"]]
            if blocked and not shutdown_blocked:
                raise BackendError("These VMs can't move while running: "
                                   + ", ".join(blocked))
            st = {"phase": "evacuating", "peer_id": peer_id,
                  "peer_name": peer["name"], "update": update,
                  "reboot": reboot, "moved": [], "shut_down": [],
                  "note": "", "started": int(time.time())}
            self._save(st)
            move = [v["name"] for v in plan["vms"] if v["ok"]]
            try:
                return self._jobs.start(
                    "maintenance", HOST, "Maintenance mode",
                    lambda job: self._guard(
                        st, job,
                        lambda: self._enter(st, peer, move, blocked, job)),
                    cancellable=True)
            except BackendError:
                self._file.unlink(missing_ok=True)
                raise

    def _guard(self, st: dict, job, fn) -> str:
        """Any failure parks the host in 'stopped' with the reason saved."""
        try:
            return fn()
        except BaseException as e:
            st["phase"] = "stopped"
            st["note"] = ("Cancelled." if isinstance(e, JobCancelled)
                          else str(e))
            self._save(st)
            if isinstance(e, JobCancelled):
                raise JobCancelled("cancelled — VMs already moved are still "
                                   f"on {st['peer_name']}")
            raise

    def _enter(self, st, peer, move, blocked, job) -> str:
        steps = max(1, len(move) + len(blocked))
        for i, name in enumerate(move):
            job.check_cancelled()
            job.update(f"moving {name} to {peer['name']} ({i + 1} of "
                       f"{len(move)})", 100 * i / steps)
            # Saved first: if we die mid-move, 'return' copes with a VM that
            # never left, but could not know about one we forgot to record.
            st["moved"].append(name)
            self._save(st)
            self._move(name, peer, job)
        for i, name in enumerate(blocked):
            job.check_cancelled()
            job.update(f"shutting down {name}",
                       100 * (len(move) + i) / steps)
            st["shut_down"].append(name)
            self._save(st)
            self._shut_down(name, job)

        job.commit()
        if st["update"]:
            self._phase(st, "updating")
            job.update("updating OS packages — this can take several minutes")
            r = updater.system_update()
            if not r.get("ok"):
                raise BackendError(f"OS update failed: {r.get('error')}")
            self._wait_for_libvirt()    # the update may have restarted it
        if st["reboot"]:
            still = [v.name for v in self._b.list_vms() if v.state != "stopped"]
            if still:
                raise BackendError("Not rebooting, because these VMs are "
                                   f"running here: {', '.join(still)}")
            st["boot_id"] = _boot_id()
            self._phase(st, "rebooting")
            job.update("rebooting — this page reconnects when the host is back")
            try:
                subprocess.run(["systemctl", "reboot"], check=True,
                               capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.SubprocessError) as e:
                raise BackendError("Could not reboot: "
                                   f"{getattr(e, 'stderr', None) or e}")
            time.sleep(300)             # normally killed long before this
            raise BackendError("The host didn't reboot.")
        if st["update"]:
            return self._return(st, job)
        self._phase(st, "holding")
        return "no VMs are running here — safe to work on this host"

    def _phase(self, st, phase) -> None:
        st["phase"] = phase
        self._save(st)

    def _move(self, name, peer, job) -> None:
        uri = self._c.libvirt_uri(peer)
        child = self._jobs.start(
            "migrate", name, f"Migrate {name} → {peer['name']}",
            lambda j: self._b.migrate_vm(name, peer["address"], uri, j),
            cancellable=True)
        while child.status == "running":
            if job.cancelled and child.cancellable and not child.cancelled:
                child.cancel()
            time.sleep(0.5)
        if child.status == "cancelled":
            job.cancel()                # cancelling one move stops the lot
            job.check_cancelled()
        if child.status != "done":
            raise BackendError(f"{name}: {child.message}")

    def _shut_down(self, name, job) -> None:
        self._b.shutdown_vm(name)
        end = time.time() + _SHUTDOWN_WAIT
        while self._vm_state(name) != "stopped":
            if time.time() > end:
                raise BackendError(
                    f"'{name}' ignored the shutdown request for "
                    f"{_SHUTDOWN_WAIT // 60} minutes. Shut it down yourself, "
                    "then try again.")
            job.check_cancelled()
            time.sleep(1)

    def _wait_for_libvirt(self) -> None:
        for attempt in range(30):
            try:
                self._b.list_vms()
                return
            except Exception:  # noqa: BLE001
                if attempt == 29:
                    raise
                time.sleep(2)

    def _vm_state(self, name) -> str | None:
        return next((v.state for v in self._b.list_vms() if v.name == name),
                    None)

    # --- leaving ---------------------------------------------------------
    def bring_back(self):
        with self._lock:
            st = self.state()
            if not st:
                raise BackendError("This host isn't in maintenance mode.")
            return self._start_return(st)

    def _start_return(self, st):
        return self._jobs.start(
            "maintenance", HOST, "Bringing VMs back",
            lambda job: self._guard(st, job, lambda: self._return(st, job)))

    def _return(self, st, job) -> str:
        self._phase(st, "returning")
        problems = []
        moved = list(st["moved"])
        peer = self._c.peer(st["peer_id"]) if moved else None
        for i, name in enumerate(moved):
            job.update(f"bringing back {name} ({i + 1} of {len(moved)})",
                       100 * i / len(moved))
            if self._vm_state(name) is None:
                err = self._fetch(name, peer, job)
                if err:
                    problems.append(f"{name}: {err}")
                    continue
            st["moved"].remove(name)
            self._save(st)
        for name in list(st["shut_down"]):
            job.update(f"starting {name}")
            try:
                if self._vm_state(name) == "stopped":
                    self._b.start_vm(name)
                st["shut_down"].remove(name)
                self._save(st)
            except BackendError as e:
                problems.append(f"{name}: {e}")
        if problems:
            raise BackendError("Some VMs didn't come back. "
                               + " ".join(problems))
        self._file.unlink(missing_ok=True)
        return "maintenance finished — all VMs are back"

    def _fetch(self, name, peer, job) -> str | None:
        """Have the peer send one VM back. Returns an error, or None."""
        err = ""
        for attempt in range(_RETURN_TRIES):
            if attempt:
                job.update(f"{name}: {err} Retrying…")
                time.sleep(_RETURN_PAUSE)
            try:
                rid = self._c.call(peer, "send_vm", name=name)["job"]
                while True:
                    r = self._c.call(peer, "job", id=rid)
                    if r["status"] != "running":
                        break
                    job.update(f"bringing back {name} — {r['message']}")
                    time.sleep(1)
                err = r["message"]
            except BackendError as e:
                err = str(e)
            # Believe our own libvirt, not the reply.
            if self._vm_state(name) is not None:
                return None
        return err

    def end(self) -> None:
        """Leave maintenance mode without moving anything."""
        with self._lock:
            if self._jobs.busy(HOST):
                raise BackendError("Maintenance is still working. Wait for it "
                                   "to finish or cancel it.")
            self._file.unlink(missing_ok=True)

    # --- after a restart -------------------------------------------------
    def resume(self) -> None:
        """Called once at daemon start."""
        st = self.state()
        if not st:
            return
        if st["phase"] == "rebooting":
            if st.get("boot_id") == _boot_id():
                return                  # daemon restarted; reboot still coming
            print("[freehv] back from maintenance reboot; returning VMs",
                  file=sys.stderr)
            self._start_return(st)
        elif st["phase"] in ("evacuating", "updating", "returning"):
            st["phase"] = "stopped"
            st["note"] = "FreeHV restarted partway through."
            self._save(st)
