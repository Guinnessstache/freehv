"""Backend contract for FreeHV.

Any hypervisor backend (real libvirt/KVM, or the in-memory mock used for
UI development) implements this interface. The Flask app talks only to this
abstraction, so the UI and API are identical whether you're on a real KVM
host or developing on your laptop.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict
from typing import List


@dataclass
class VM:
    name: str
    state: str            # "running" | "stopped" | "paused" | "unknown"
    vcpus: int
    memory_mb: int
    disk_gb: int | None = None
    vnc_port: int | None = None
    has_cdrom: bool = False    # True if install media is currently attached
    snapshots: int = 0
    autostart: bool = False    # start when the host boots
    cpu_mode: str = "host"     # "host" | "compatible" | "pinned" (see set_cpu_mode)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ConsoleInfo:
    host: str             # where the VNC server listens (proxied via daemon)
    port: int             # the live VNC TCP port for this VM

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StoragePool:
    name: str
    path: str
    capacity_gb: float
    available_gb: float
    active: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StorageVolume:
    name: str
    path: str
    pool: str
    size_gb: float

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Network:
    name: str
    active: bool
    bridge: str | None = None
    forward: str | None = None   # nat | route | bridge | isolated

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class HostInfo:
    mode: str             # "kvm" | "mock"
    hypervisor: str
    hostname: str
    cpus: int
    memory_mb: int
    memory_free_mb: int
    vm_count: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Snapshot:
    name: str
    description: str
    created: int          # unix time
    with_memory: bool     # taken while running; reverting resumes the VM
    parent: str | None = None
    current: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class MigrationCheck:
    level: str            # "ok" | "warn" | "block"
    text: str
    fix: str | None = None   # "eject-iso" | "cpu-host" | "cpu-compatible"


@dataclass
class MigrationPlan:
    mode: str             # "live" | "cold"
    ok: bool
    shared_storage: bool
    checks: List[MigrationCheck]
    # Totals, so several moves can be checked together.
    memory_mb: int = 0
    free_memory_mb: int = 0
    copy_bytes: int = 0
    free_bytes: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


class Backend(ABC):
    """Operations the management daemon needs from a hypervisor."""

    @abstractmethod
    def host_info(self) -> HostInfo: ...

    @abstractmethod
    def list_vms(self) -> List[VM]: ...

    @abstractmethod
    def create_vm(self, name: str, memory_mb: int, vcpus: int,
                  disk_gb: int, iso_path: str | None,
                  pool: str | None = None, network: str | None = None,
                  cpu_mode: str = "host") -> VM: ...

    @abstractmethod
    def start_vm(self, name: str) -> None: ...

    @abstractmethod
    def shutdown_vm(self, name: str) -> None:
        """Graceful ACPI shutdown."""

    @abstractmethod
    def force_off_vm(self, name: str) -> None:
        """Pull the virtual power cord."""

    @abstractmethod
    def delete_vm(self, name: str, delete_disk: bool = True) -> None: ...

    @abstractmethod
    def console_info(self, name: str) -> "ConsoleInfo":
        """Return the live VNC endpoint for a running VM.

        Raises BackendError if the VM isn't running or has no graphics."""

    # --- storage & networking (Track B4) ---------------------------------
    @abstractmethod
    def list_pools(self) -> "List[StoragePool]": ...

    @abstractmethod
    def list_isos(self) -> "List[StorageVolume]":
        """ISO images available to attach as install media."""

    @abstractmethod
    def list_networks(self) -> "List[Network]": ...

    @abstractmethod
    def ensure_default_network(self) -> None:
        """Make sure the libvirt 'default' NAT network is up & autostarting,
        so new VMs get connectivity without manual setup."""

    # --- ISO media management (Track B) ----------------------------------
    @abstractmethod
    def iso_dir(self) -> str:
        """Absolute path to the ISO pool directory (for uploads)."""

    @abstractmethod
    def fetch_iso(self, url: str, filename: str | None = None) -> str:
        """Download an ISO from a URL into the ISO pool. Returns the filename."""

    @abstractmethod
    def delete_iso(self, filename: str) -> None:
        """Remove an ISO from the ISO pool."""

    @abstractmethod
    def finalize_iso(self, filename: str) -> None:
        """Fix ownership/permissions after an upload so libvirt can read it,
        and refresh the pool."""

    @abstractmethod
    def eject_iso(self, name: str) -> None:
        """Detach install media from a VM and set it to boot from disk.
        Lets a freshly-installed guest boot the OS instead of the installer."""

    @abstractmethod
    def set_cpu_mode(self, name: str, mode: str) -> bool:
        """Choose the CPU the guest sees. "host" exposes this host's CPU;
        "compatible" a baseline any recent Intel/AMD host can provide.
        Returns True if the VM must be powered off and on to pick it up."""

    @abstractmethod
    def set_autostart(self, name: str, on: bool) -> None:
        """Start this VM automatically when the host boots."""

    # --- snapshots -------------------------------------------------------
    # `job` is a jobs.Job, used to report progress. The slow calls below run
    # on a job thread and return a one-line result.
    @abstractmethod
    def list_snapshots(self, name: str) -> "List[Snapshot]": ...

    @abstractmethod
    def create_snapshot(self, name: str, snap: str, description: str,
                        job) -> str: ...

    @abstractmethod
    def revert_snapshot(self, name: str, snap: str, job) -> str: ...

    @abstractmethod
    def delete_snapshot(self, name: str, snap: str, job) -> str: ...

    # --- hosts & migration -----------------------------------------------
    @abstractmethod
    def host_id(self) -> str:
        """UUID that identifies this host to others."""

    @abstractmethod
    def peer_status(self, address: str, uri: str) -> dict: ...

    @abstractmethod
    def plan_migration(self, name: str, address: str,
                       uri: str) -> "MigrationPlan":
        """Check, without changing anything, whether a VM can move."""

    @abstractmethod
    def migrate_vm(self, name: str, address: str, uri: str, job) -> str: ...

    # --- troubleshooting -------------------------------------------------
    @abstractmethod
    def vm_details(self, name: str) -> str:
        """Readable dump of a VM's state and configuration, no secrets."""

    @abstractmethod
    def screenshot(self, name: str) -> bytes:
        """What a running VM's display shows, as PNG."""

    @abstractmethod
    def start_network(self, name: str) -> None: ...

    @abstractmethod
    def start_pool(self, name: str) -> None: ...

    @abstractmethod
    def fix_storage_permissions(self) -> None:
        """Let the QEMU user into FreeHV's disk and ISO folders."""

    @abstractmethod
    def create_lan_network(self) -> str:
        """Create a network that puts VMs directly on the physical LAN."""


class BackendError(Exception):
    """Raised for any backend-level failure; carries a user-facing message."""
