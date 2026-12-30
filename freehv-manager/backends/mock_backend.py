"""Mock backend — lets you develop the UI/API with no KVM hardware.

State persists to a JSON file so restarts keep your test VMs. This is what
runs on your Windows/WSL laptop; the real libvirt backend takes over
automatically on an actual KVM host.
"""

from __future__ import annotations

import json
import os
import random
import time
import uuid
from pathlib import Path
from typing import List

from .base import (Backend, BackendError, ConsoleInfo, HostInfo, MigrationCheck,
                   MigrationPlan, Network, Snapshot, StoragePool,
                   StorageVolume, VM)

STATE_FILE = Path(os.environ.get("FREEHV_MOCK_STATE", "/tmp/freehv_mock.json"))


class MockBackend(Backend):
    def __init__(self) -> None:
        self._vms: dict[str, dict] = {}
        self._snaps: dict[str, list[dict]] = {}   # in memory only
        self._lan = False
        self._load()

    # --- persistence -----------------------------------------------------
    def _load(self) -> None:
        if STATE_FILE.exists():
            try:
                self._vms = json.loads(STATE_FILE.read_text())
            except (json.JSONDecodeError, OSError):
                self._vms = {}

    def _save(self) -> None:
        try:
            STATE_FILE.write_text(json.dumps(self._vms, indent=2))
        except OSError:
            pass  # mock state is best-effort

    # --- interface -------------------------------------------------------
    def host_info(self) -> HostInfo:
        return HostInfo(
            mode="mock",
            hypervisor="FreeHV (mock — no KVM detected)",
            hostname="dev-workstation",
            cpus=os.cpu_count() or 4,
            memory_mb=32768,
            memory_free_mb=32768 - sum(v["memory_mb"] for v in self._vms.values()
                                       if v["state"] == "running"),
            vm_count=len(self._vms),
        )

    def list_vms(self) -> List[VM]:
        return [VM(**{**v, "snapshots": len(self._snaps.get(n, []))})
                for n, v in self._vms.items()]

    def create_vm(self, name, memory_mb, vcpus, disk_gb, iso_path,
                  pool=None, network=None, cpu_mode="host") -> VM:
        if name in self._vms:
            raise BackendError(f"A VM named '{name}' already exists.")
        if not name.strip():
            raise BackendError("VM name cannot be empty.")
        vm = VM(name=name, state="stopped", vcpus=vcpus, memory_mb=memory_mb,
                disk_gb=disk_gb, vnc_port=5900 + random.randint(1, 99),
                has_cdrom=bool(iso_path), cpu_mode=cpu_mode)
        self._vms[name] = vm.to_dict()
        self._save()
        return vm

    def _require(self, name: str) -> dict:
        if name not in self._vms:
            raise BackendError(f"No VM named '{name}'.")
        return self._vms[name]

    def start_vm(self, name) -> None:
        self._require(name)["state"] = "running"
        self._save()

    def shutdown_vm(self, name) -> None:
        self._require(name)["state"] = "stopped"
        self._save()

    def force_off_vm(self, name) -> None:
        self._require(name)["state"] = "stopped"
        self._save()

    def delete_vm(self, name, delete_disk=True) -> None:
        self._require(name)
        del self._vms[name]
        self._snaps.pop(name, None)
        self._save()

    def console_info(self, name) -> ConsoleInfo:
        vm = self._require(name)
        if vm["state"] != "running":
            raise BackendError(f"'{name}' is not running.")
        # Dev convenience: point the mock console at a real VNC server you're
        # running locally, so you can build the console UI without KVM.
        dev_port = os.environ.get("FREEHV_MOCK_VNC_PORT")
        if dev_port:
            return ConsoleInfo(host="127.0.0.1", port=int(dev_port))
        raise BackendError(
            "Console requires the KVM backend. For UI development, set "
            "FREEHV_MOCK_VNC_PORT to a running VNC server's port."
        )

    # --- storage & networking (simulated) --------------------------------
    def list_pools(self):
        used = sum(v.get("disk_gb") or 0 for v in self._vms.values())
        return [
            StoragePool("freehv-disks", "/var/lib/freehv/disks",
                        capacity_gb=500.0, available_gb=max(0, 500.0 - used),
                        active=True),
            StoragePool("freehv-isos", "/var/lib/freehv/isos",
                        capacity_gb=500.0, available_gb=476.0, active=True),
        ]

    def list_isos(self):
        # Pretend a couple of install ISOs are sitting in the ISO pool.
        return [
            StorageVolume("ubuntu-24.04.2-live-server-amd64.iso",
                          "/var/lib/freehv/isos/ubuntu-24.04.2-live-server-amd64.iso",
                          "freehv-isos", 2.7),
            StorageVolume("debian-12.5.0-amd64-netinst.iso",
                          "/var/lib/freehv/isos/debian-12.5.0-amd64-netinst.iso",
                          "freehv-isos", 0.65),
            StorageVolume("Win11_24H2_English_x64.iso",
                          "/var/lib/freehv/isos/Win11_24H2_English_x64.iso",
                          "freehv-isos", 5.8),
        ]

    def list_networks(self):
        return [
            Network("default", active=True, bridge="virbr0", forward="nat"),
            Network("isolated", active=False, bridge="virbr1", forward="isolated"),
        ] + ([Network("lan", active=True, forward="bridge")] if self._lan else [])

    def ensure_default_network(self) -> None:
        pass  # always "up" in mock

    # --- ISO media management (simulated) --------------------------------
    def iso_dir(self) -> str:
        return "/var/lib/freehv/isos"

    def fetch_iso(self, url, filename=None):
        import os as _os
        from urllib.parse import urlparse
        name = filename or _os.path.basename(urlparse(url).path) or "download.iso"
        if not name.lower().endswith(".iso"):
            name += ".iso"
        self._isos = getattr(self, "_isos", [])
        self._isos.append(name)
        return name

    def delete_iso(self, filename):
        self._isos = [i for i in getattr(self, "_isos", []) if i != filename]

    def finalize_iso(self, filename):
        self._isos = getattr(self, "_isos", [])
        if filename not in self._isos:
            self._isos.append(filename)

    def eject_iso(self, name):
        vm = self._require(name)
        vm["has_cdrom"] = False
        self._save()

    def set_cpu_mode(self, name, mode):
        vm = self._require(name)
        vm["cpu_mode"] = mode
        self._save()
        return vm["state"] == "running"

    def set_autostart(self, name, on):
        self._require(name)["autostart"] = on
        self._save()

    def create_lan_network(self):
        if self._lan:
            raise BackendError("Network 'lan' already exists.")
        self._lan = True
        return "lan"

    def vm_details(self, name):
        return json.dumps(self._require(name), indent=2)

    def screenshot(self, name):
        raise BackendError("Screens need a real FreeHV host.")

    def start_network(self, name):
        pass

    def start_pool(self, name):
        pass

    def fix_storage_permissions(self):
        pass

    # --- snapshots (simulated) -------------------------------------------
    def list_snapshots(self, name):
        self._require(name)
        return [Snapshot(**{k: v for k, v in s.items() if k != "state"})
                for s in self._snaps.get(name, [])]

    def _snap(self, name, snap):
        for s in self._snaps.get(name, []):
            if s["name"] == snap:
                return s
        raise BackendError(f"'{name}' has no snapshot named '{snap}'.")

    def _set_current(self, name, snap):
        for s in self._snaps.get(name, []):
            s["current"] = s["name"] == snap

    def create_snapshot(self, name, snap, description, job):
        vm = self._require(name)
        snaps = self._snaps.setdefault(name, [])
        if any(s["name"] == snap for s in snaps):
            raise BackendError(f"'{name}' already has a snapshot named '{snap}'.")
        job.update("saving (simulated)")
        time.sleep(1)
        parent = next((s["name"] for s in snaps if s["current"]), None)
        snaps.append({"name": snap, "description": description,
                      "created": int(time.time()),
                      "with_memory": vm["state"] == "running",
                      "parent": parent, "current": True, "state": vm["state"]})
        self._set_current(name, snap)
        return f"snapshot '{snap}' created"

    def revert_snapshot(self, name, snap, job):
        s = self._snap(name, snap)
        job.update("reverting (simulated)")
        time.sleep(1)
        self._require(name)["state"] = s["state"]
        self._set_current(name, snap)
        self._save()
        return f"reverted to '{snap}'"

    def delete_snapshot(self, name, snap, job):
        s = self._snap(name, snap)
        for child in self._snaps[name]:
            if child["parent"] == snap:
                child["parent"] = s["parent"]
        self._snaps[name].remove(s)
        if s["current"] and s["parent"]:
            self._set_current(name, s["parent"])
        return f"snapshot '{snap}' deleted"

    # --- hosts & migration (simulated) -----------------------------------
    def host_id(self):
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, "dev-workstation"))

    def peer_status(self, address, uri):
        return {"cpus": 8, "memory_mb": 65536, "memory_free_mb": 48000,
                "vm_count": 2, "hostname": "mock-peer"}

    def plan_migration(self, name, address, uri):
        vm = self._require(name)
        live = vm["state"] == "running"
        checks = [MigrationCheck("ok", "Storage: 4.2 GB to copy, 310.0 GB free "
                                       "on the destination.")]
        if live:
            checks.append(MigrationCheck(
                "warn", "Network 'default' is NAT, which is private to each "
                "host: the VM keeps running but its open connections will "
                "drop. Use a LAN network for an uninterrupted move."))
            if vm.get("has_cdrom"):
                checks.append(MigrationCheck(
                    "block", "An ISO is attached and isn't on the "
                    "destination. Eject it first.", "eject-iso"))
            if self._snaps.get(name):
                checks.append(MigrationCheck(
                    "block", "The VM has snapshots, which can't move while "
                    "it's running."))
        return MigrationPlan("live" if live else "cold",
                             all(c.level != "block" for c in checks), False,
                             checks)

    def migrate_vm(self, name, address, uri, job):
        for i in range(20):
            job.check_cancelled()
            job.update(f"copying — {i * 0.21:.1f} GB of 4.2 GB", i * 5)
            time.sleep(0.4)
        job.commit()
        self.delete_vm(name)
        return "now running on mock-peer, paused for 41 ms"
