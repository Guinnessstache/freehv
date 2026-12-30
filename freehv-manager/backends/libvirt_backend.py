"""Real KVM backend via libvirt.

This is the production path. It talks to the system libvirt daemon
(qemu:///system), creates qcow2 disks with qemu-img, generates domain XML,
and drives the VM lifecycle. Requires: libvirt, qemu-kvm, and the
libvirt-python bindings, on a host with VT-x/AMD-V.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List

from .base import (Backend, BackendError, ConsoleInfo, HostInfo, Network,
                   StoragePool, StorageVolume, VM)

from diag import ppm_to_png

try:
    import libvirt  # type: ignore
    from .libvirt_migration import MigrationMixin
    from .libvirt_snapshots import SnapshotMixin
    LIBVIRT_AVAILABLE = True
except ImportError:
    LIBVIRT_AVAILABLE = False

    class MigrationMixin: ...   # noqa: E701 -- never instantiated without libvirt

    class SnapshotMixin: ...    # noqa: E701

# Where guest disks and ISOs live. Override with FREEHV_DISK_DIR / FREEHV_ISO_DIR.
DISK_DIR = Path(os.environ.get("FREEHV_DISK_DIR", "/var/lib/freehv/disks"))
ISO_DIR = Path(os.environ.get("FREEHV_ISO_DIR", "/var/lib/freehv/isos"))
DISK_POOL = "freehv-disks"
ISO_POOL = "freehv-isos"
LAN_NETWORK = "lan"

# "qemu" runs guests in slow software emulation, for testing FreeHV on
# machines without /dev/kvm. Production is always "kvm".
DOMAIN_TYPE = os.environ.get("FREEHV_DOMAIN_TYPE", "kvm")

# What CPU a guest sees. Neither includes the non-migratable TSC flag that
# v0.1 VMs got from host-passthrough/migratable=off, which makes QEMU refuse
# both live migration and memory snapshots.
_CPU_XML = {
    # This host's CPU, named precisely enough for another host to check.
    "host": "<cpu mode='host-model' check='partial'/>",
    # Baseline met by Intel since 2010 and AMD since 2011. Guests on it can
    # move between dissimilar hosts of the same CPU vendor.
    "compatible": "<cpu mode='custom' match='exact' check='partial'>"
                  "<model fallback='forbid'>Westmere</model></cpu>",
}

# libvirt domain state code -> our vocabulary
_STATE_MAP = {
    0: "unknown", 1: "running", 2: "running", 3: "paused",
    4: "stopped", 5: "stopped", 6: "stopped", 7: "unknown",
}

_DOMAIN_XML = """\
<domain type='{domain_type}'>
  <name>{name}</name>
  <memory unit='MiB'>{memory_mb}</memory>
  <vcpu>{vcpus}</vcpu>
  <os>
    <type arch='x86_64' machine='q35'>hvm</type>
    <boot dev='cdrom'/>
    <boot dev='hd'/>
  </os>
  <features><acpi/><apic/></features>
  {cpu}
  <clock offset='utc'/>
  <on_poweroff>destroy</on_poweroff>
  <on_reboot>restart</on_reboot>
  <devices>
    <emulator>/usr/bin/qemu-system-x86_64</emulator>
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2'/>
      <source file='{disk_path}'/>
      <target dev='vda' bus='virtio'/>
    </disk>
    {cdrom}
    <interface type='network'>
      <source network='{network}'/>
      <model type='virtio'/>
    </interface>
    <graphics type='vnc' port='-1' listen='127.0.0.1'/>
    <video><model type='virtio'/></video>
    <console type='pty'/>
  </devices>
</domain>
"""

_CDROM_XML = """\
<disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <source file='{iso_path}'/>
      <target dev='sda' bus='sata'/>
      <readonly/>
    </disk>"""


_POOL_XML = """\
<pool type='dir'>
  <name>{name}</name>
  <target><path>{path}</path></target>
</pool>
"""


class LibvirtBackend(SnapshotMixin, MigrationMixin, Backend):
    def __init__(self, uri: str = "qemu:///system") -> None:
        if not LIBVIRT_AVAILABLE:
            raise BackendError("libvirt-python is not installed.")
        self._uri = uri
        self._live_conn = None
        self._conn_lock = threading.Lock()
        self._conn                      # connect now, so a failure is loud
        DISK_DIR.mkdir(parents=True, exist_ok=True)
        ISO_DIR.mkdir(parents=True, exist_ok=True)
        # Best-effort turnkey setup; never let it block startup.
        try:
            self._ensure_pool(DISK_POOL, DISK_DIR)
            self._ensure_pool(ISO_POOL, ISO_DIR)
        except Exception as e:  # noqa: BLE001
            print(f"[freehv] storage pool setup skipped: {e}", file=sys.stderr)
        try:
            self.ensure_default_network()
        except Exception as e:  # noqa: BLE001
            print(f"[freehv] default network setup skipped: {e}", file=sys.stderr)

    @property
    def _conn(self):
        """The libvirt connection, reopened if libvirtd restarted (which
        happens whenever a package update touches it)."""
        with self._conn_lock:
            try:
                if self._live_conn is not None:
                    # A real round trip. isAlive() keeps saying yes after
                    # libvirtd dies, until some other call has failed.
                    self._live_conn.getLibVersion()
                    return self._live_conn
            except libvirt.libvirtError:
                pass
            try:
                self._live_conn = libvirt.open(self._uri)
            except libvirt.libvirtError as e:
                self._live_conn = None
                raise BackendError(f"libvirt isn't responding: {e}")
            return self._live_conn

    # --- storage helpers -------------------------------------------------
    def _ensure_pool(self, name: str, path: Path):
        try:
            pool = self._conn.storagePoolLookupByName(name)
        except libvirt.libvirtError:
            pool = self._conn.storagePoolDefineXML(
                _POOL_XML.format(name=name, path=path), 0)
            try:
                pool.build(0)
            except libvirt.libvirtError:
                pass  # dir may already exist
            pool.setAutostart(True)
        if not pool.isActive():
            pool.create(0)
        return pool

    def _pool_path(self, name: str) -> Path:
        pool = self._conn.storagePoolLookupByName(name)
        root = ET.fromstring(pool.XMLDesc(0))
        p = root.findtext("./target/path")
        if not p:
            raise BackendError(f"Pool '{name}' has no target path.")
        return Path(p)


    # --- helpers ---------------------------------------------------------
    def _vm_from_domain(self, dom) -> VM:
        state = _STATE_MAP.get(dom.state()[0], "unknown")
        info = dom.info()  # [state, maxMem(KiB), mem(KiB), nrVirtCpu, cpuTime]
        # Detect whether a cdrom device currently has install media in it.
        has_cdrom = False
        try:
            root = ET.fromstring(dom.XMLDesc(0))
            for disk in root.findall("./devices/disk[@device='cdrom']"):
                src = disk.find("source")
                if src is not None and (src.get("file") or src.get("dev")):
                    has_cdrom = True
                    break
        except ET.ParseError:
            pass
        return VM(
            name=dom.name(),
            state=state,
            vcpus=info[3],
            memory_mb=info[1] // 1024,
            has_cdrom=has_cdrom,
            snapshots=dom.snapshotNum(0),
            autostart=bool(dom.autostart()),
            cpu_mode=self._cpu_mode(dom),
        )

    @staticmethod
    def _cpu_pinned(dom) -> bool:
        """True if the CPU this guest is using right now can't be saved or
        moved (VMs created by v0.1)."""
        cpu = ET.fromstring(dom.XMLDesc(0)).find("./cpu")
        return (cpu is not None and cpu.get("mode") == "host-passthrough"
                and cpu.get("migratable") == "off")

    @staticmethod
    def _cpu_pinned_message(name: str) -> str:
        return (f"'{name}' was created with a CPU setting that blocks live "
                "migration and memory snapshots. Change its CPU type, then "
                "shut it down and start it again (a reboot isn't enough).")

    def _cpu_mode(self, dom) -> str:
        if self._cpu_pinned(dom):
            return "pinned"
        cpu = ET.fromstring(
            dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).find("./cpu")
        return ("compatible" if cpu is not None
                and cpu.get("mode") == "custom" else "host")

    def set_cpu_mode(self, name: str, mode: str) -> bool:
        if mode not in _CPU_XML:
            raise BackendError("Unknown CPU type.")
        dom = self._lookup(name)
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE
                                         | libvirt.VIR_DOMAIN_XML_SECURE))
        new, old = ET.fromstring(_CPU_XML[mode]), root.find("./cpu")
        if old is None:
            root.append(new)
        else:
            topology = old.find("topology")
            if topology is not None:
                new.append(topology)
            root[list(root).index(old)] = new
        try:
            self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        except libvirt.libvirtError as e:
            raise BackendError(f"Could not change CPU type: {e}")
        return bool(dom.isActive())

    def set_autostart(self, name: str, on: bool) -> None:
        try:
            self._lookup(name).setAutostart(1 if on else 0)
        except libvirt.libvirtError as e:
            raise BackendError(f"Could not change auto-start: {e}")

    # --- disks -----------------------------------------------------------
    @staticmethod
    def _disk_paths(dom) -> list[str]:
        root = ET.fromstring(dom.XMLDesc(0))
        return [src.get("file") for src in
                root.findall("./devices/disk[@device='disk']/source")
                if src.get("file")]

    def _disks(self, dom) -> list[dict]:
        disks = []
        for path in self._disk_paths(dom):
            try:
                # -U: read-only peek at an image a running VM has locked.
                info = json.loads(subprocess.run(
                    ["qemu-img", "info", "-U", "--output=json", path],
                    check=True, capture_output=True, text=True).stdout)
            except (OSError, subprocess.CalledProcessError, ValueError) as e:
                raise BackendError(f"Can't read disk {path}: "
                                   f"{getattr(e, 'stderr', None) or e}")
            disks.append({"path": path, "format": info["format"],
                          "capacity": info["virtual-size"],
                          "backing": info.get("backing-filename")})
        return disks

    @staticmethod
    def _pool_for(conn, path: Path):
        """The directory pool on `conn` that holds `path`, if any."""
        for p in conn.listAllStoragePools():
            target = ET.fromstring(p.XMLDesc(0)).findtext("./target/path")
            if target and Path(target) == path.parent:
                return p
        return None

    @staticmethod
    def _free_bytes(path: str) -> int:
        st = os.statvfs(os.path.dirname(path))
        return st.f_bavail * st.f_frsize

    def _refresh_pools(self) -> None:
        for p in self._conn.listAllStoragePools():
            try:
                if p.isActive():
                    p.refresh(0)
            except libvirt.libvirtError:
                pass

    @staticmethod
    def _undefine_flags() -> int:
        return (libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA
                | libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE
                | libvirt.VIR_DOMAIN_UNDEFINE_NVRAM)

    def _lookup(self, name: str):
        try:
            return self._conn.lookupByName(name)
        except libvirt.libvirtError:
            raise BackendError(f"No VM named '{name}'.")

    # --- interface -------------------------------------------------------
    def host_info(self) -> HostInfo:
        info = self._conn.getInfo()  # [model, memMB, cpus, mhz, nodes, ...]
        return HostInfo(
            mode="kvm",
            hypervisor=f"{self._conn.getType()} {self._conn.getVersion()}",
            hostname=self._conn.getHostname(),
            cpus=info[2],
            memory_mb=info[1],
            memory_free_mb=self._available_mb(self._conn),
            vm_count=self._conn.numOfDomains() + self._conn.numOfDefinedDomains(),
        )

    def list_vms(self) -> List[VM]:
        return [self._vm_from_domain(d) for d in self._conn.listAllDomains()]

    def create_vm(self, name, memory_mb, vcpus, disk_gb, iso_path,
                  pool=None, network=None, cpu_mode="host") -> VM:
        if cpu_mode not in _CPU_XML:
            raise BackendError("Unknown CPU type.")
        pool = pool or DISK_POOL
        # Never place a VM disk in the ISO pool — that's for install media only.
        if pool == ISO_POOL:
            pool = DISK_POOL
        network = network or "default"
        try:
            disk_dir = self._pool_path(pool)
        except (libvirt.libvirtError, BackendError):
            raise BackendError(f"Storage pool '{pool}' not found.")

        disk_path = disk_dir / f"{name}.qcow2"
        if disk_path.exists():
            raise BackendError(f"Disk for '{name}' already exists.")
        try:
            subprocess.run(
                ["qemu-img", "create", "-f", "qcow2",
                 str(disk_path), f"{disk_gb}G"],
                check=True, capture_output=True, text=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            raise BackendError(f"Failed to create disk: {e}")

        cdrom = _CDROM_XML.format(iso_path=iso_path) if iso_path else ""
        xml = _DOMAIN_XML.format(
            name=name, memory_mb=memory_mb, vcpus=vcpus,
            disk_path=disk_path, cdrom=cdrom, network=network,
            cpu=_CPU_XML[cpu_mode], domain_type=DOMAIN_TYPE,
        )
        try:
            dom = self._conn.defineXML(xml)
        except libvirt.libvirtError as e:
            disk_path.unlink(missing_ok=True)
            raise BackendError(f"Failed to define VM: {e}")
        # Let the pool notice the new volume.
        try:
            self._conn.storagePoolLookupByName(pool).refresh(0)
        except libvirt.libvirtError:
            pass
        return self._vm_from_domain(dom)

    def start_vm(self, name) -> None:
        try:
            self._lookup(name).create()
        except libvirt.libvirtError as e:
            raise BackendError(str(e))

    def shutdown_vm(self, name) -> None:
        try:
            self._lookup(name).shutdown()
        except libvirt.libvirtError as e:
            raise BackendError(str(e))

    def force_off_vm(self, name) -> None:
        try:
            self._lookup(name).destroy()
        except libvirt.libvirtError as e:
            raise BackendError(str(e))

    def delete_vm(self, name, delete_disk=True) -> None:
        dom = self._lookup(name)
        try:
            if dom.isActive():
                dom.destroy()
        except libvirt.libvirtError:
            pass
        paths = self._disk_paths(dom)
        try:
            dom.undefineFlags(self._undefine_flags())
        except libvirt.libvirtError as e:
            raise BackendError(str(e))
        # Only once the VM is really gone, and only files in its pools.
        if delete_disk:
            for path in paths:
                if self._pool_for(self._conn, Path(path)) is not None:
                    Path(path).unlink(missing_ok=True)
            self._refresh_pools()

    def console_info(self, name) -> ConsoleInfo:
        dom = self._lookup(name)
        if not dom.isActive():
            raise BackendError(f"'{name}' is not running — start it first.")
        # The live XML carries the actual auto-assigned VNC port.
        try:
            root = ET.fromstring(dom.XMLDesc(0))
        except ET.ParseError as e:
            raise BackendError(f"Could not read domain XML: {e}")
        gfx = root.find("./devices/graphics[@type='vnc']")
        if gfx is None:
            raise BackendError(f"'{name}' has no VNC graphics device.")
        port = gfx.get("port", "-1")
        if port in ("-1", None):
            raise BackendError(f"VNC port for '{name}' not yet allocated.")
        # QEMU listens on the host; the daemon proxies to it over loopback.
        listen = gfx.get("listen") or "127.0.0.1"
        host = "127.0.0.1" if listen in ("0.0.0.0", "::") else listen
        return ConsoleInfo(host=host, port=int(port))

    # --- storage & networking --------------------------------------------
    def list_pools(self) -> List[StoragePool]:
        pools = []
        for p in self._conn.listAllStoragePools():
            try:
                active = bool(p.isActive())
                path = ET.fromstring(p.XMLDesc(0)).findtext("./target/path") or ""
                cap = avail = 0
                if active:
                    p.refresh(0)
                    _, cap, _, avail = p.info()
                pools.append(StoragePool(
                    name=p.name(), path=path,
                    capacity_gb=round(cap / 1e9, 1),
                    available_gb=round(avail / 1e9, 1),
                    active=active))
            except libvirt.libvirtError:
                continue
        return pools

    def list_isos(self) -> List[StorageVolume]:
        isos = []
        for p in self._conn.listAllStoragePools():
            if not p.isActive():
                continue
            try:
                p.refresh(0)
                for v in p.listAllVolumes():
                    if v.name().lower().endswith(".iso"):
                        size = v.info()[1]
                        isos.append(StorageVolume(
                            name=v.name(), path=v.path(), pool=p.name(),
                            size_gb=round(size / 1e9, 2)))
            except libvirt.libvirtError:
                continue
        return sorted(isos, key=lambda i: i.name.lower())

    def list_networks(self) -> List[Network]:
        nets = []
        for n in self._conn.listAllNetworks():
            try:
                root = ET.fromstring(n.XMLDesc(0))
                fwd = root.find("./forward")
                bridge = root.find("./bridge")
                nets.append(Network(
                    name=n.name(),
                    active=bool(n.isActive()),
                    bridge=bridge.get("name") if bridge is not None else None,
                    forward=(fwd.get("mode") if fwd is not None else "isolated"),
                ))
            except libvirt.libvirtError:
                continue
        return nets

    def ensure_default_network(self) -> None:
        try:
            net = self._conn.networkLookupByName("default")
        except libvirt.libvirtError:
            return  # no default network defined on this host; nothing to do
        if not net.isActive():
            net.create()
        if not net.autostart():
            net.setAutostart(True)

    # --- troubleshooting -------------------------------------------------
    def vm_details(self, name: str) -> str:
        dom = self._lookup(name)
        state, reason = dom.state()
        out = [f"State: {_STATE_MAP.get(state, state)} (libvirt state {state}, "
               f"reason {reason})", f"Auto-start: {bool(dom.autostart())}"]
        for s in self.list_snapshots(name):
            out.append(f"Snapshot: {s.name}, "
                       f"{'with memory' if s.with_memory else 'disk only'}")
        for path in self._disk_paths(dom):
            try:
                st = os.stat(path)
                out.append(f"Disk {path}: {st.st_size / 1e9:.2f} GB file, "
                           f"owner uid {st.st_uid}, mode {st.st_mode & 0o777:o}")
            except OSError as e:
                out.append(f"Disk {path}: {e.strerror}")
        if dom.isActive():
            try:
                bad = {k: v[2] for k, v in dom.diskErrors().items()}
                out.append(f"Disk I/O errors: {bad or 'none'}")
            except (libvirt.libvirtError, AttributeError, IndexError):
                pass
        # Without VIR_DOMAIN_XML_SECURE libvirt leaves passwords out.
        return "\n".join(out) + "\n\nConfiguration:\n" + dom.XMLDesc(0)

    def screenshot(self, name: str) -> bytes:
        dom = self._lookup(name)
        if not dom.isActive():
            raise BackendError(f"'{name}' is off, so there's no screen to see.")
        data = bytearray()
        try:
            stream = self._conn.newStream(0)
            kind = dom.screenshot(stream, 0, 0)
            stream.recvAll(lambda _s, chunk, _o: data.extend(chunk) or 0, None)
            stream.finish()
        except libvirt.libvirtError as e:
            raise BackendError(f"Couldn't capture the screen: {e}")
        if kind == "image/png":
            return bytes(data)
        try:
            return ppm_to_png(bytes(data))
        except ValueError as e:
            raise BackendError(f"Couldn't capture the screen: {e}")

    def _bring_up(self, what, start) -> None:
        try:
            if not what.isActive():
                start(0)
            what.setAutostart(True)
        except libvirt.libvirtError as e:
            raise BackendError(f"Couldn't start '{what.name()}': {e}")

    def start_network(self, name: str) -> None:
        try:
            net = self._conn.networkLookupByName(name)
        except libvirt.libvirtError:
            raise BackendError(f"No network named '{name}'.")
        self._bring_up(net, lambda _flags: net.create())

    def start_pool(self, name: str) -> None:
        try:
            pool = self._conn.storagePoolLookupByName(name)
        except libvirt.libvirtError:
            raise BackendError(f"No storage pool named '{name}'.")
        self._bring_up(pool, pool.create)

    def fix_storage_permissions(self) -> None:
        owner = self._qemu_owner()
        if not owner:
            raise BackendError("This host has no QEMU user; reinstall libvirt.")
        try:
            os.chmod(DISK_DIR.parent, 0o755)
            for d in (DISK_DIR, ISO_DIR):
                os.chown(d, *owner)
                os.chmod(d, 0o775)
            for iso in ISO_DIR.glob("*.iso"):
                if not iso.is_symlink():
                    os.chmod(iso, 0o644)
        except OSError as e:
            raise BackendError(f"Couldn't change permissions: {e}")

    def create_lan_network(self) -> str:
        """Define a 'lan' network on the interface holding the default route.

        Uses macvtap, so the host's own network config isn't touched. The name
        is the same on every FreeHV host, which is what lets a VM keep its LAN
        address when it migrates. Limitation: a VM and the host it's on can't
        talk to each other directly over it.
        """
        try:
            self._conn.networkLookupByName(LAN_NETWORK)
            raise BackendError(f"Network '{LAN_NETWORK}' already exists.")
        except libvirt.libvirtError:
            pass
        try:
            routes = json.loads(subprocess.run(
                ["ip", "-j", "route", "show", "default"],
                check=True, capture_output=True, text=True).stdout or "[]")
            dev = routes[0]["dev"]
        except (OSError, subprocess.CalledProcessError, ValueError,
                LookupError):
            raise BackendError("Couldn't find this host's LAN interface.")
        sysfs = Path("/sys/class/net") / dev
        if (sysfs / "wireless").exists():
            raise BackendError(f"This host is on Wi-Fi ({dev}), which can't "
                               "carry VM traffic. Use a wired connection.")
        root = ET.Element("network")
        ET.SubElement(root, "name").text = LAN_NETWORK
        fwd = ET.SubElement(root, "forward", mode="bridge")
        if (sysfs / "bridge").exists():
            ET.SubElement(root, "bridge", name=dev)
        else:
            ET.SubElement(fwd, "interface", dev=dev)
        try:
            net = self._conn.networkDefineXML(
                ET.tostring(root, encoding="unicode"))
            net.setAutostart(True)
            net.create()
        except libvirt.libvirtError as e:
            raise BackendError(f"Could not create LAN network: {e}")
        return LAN_NETWORK

    # --- ISO media management --------------------------------------------
    def iso_dir(self) -> str:
        try:
            return str(self._pool_path(ISO_POOL))
        except (libvirt.libvirtError, BackendError):
            return str(ISO_DIR)

    def _qemu_owner(self):
        import pwd
        for name in ("libvirt-qemu", "qemu"):
            try:
                p = pwd.getpwnam(name)
                return p.pw_uid, p.pw_gid
            except KeyError:
                continue
        return None

    def finalize_iso(self, filename: str) -> None:
        target = Path(self.iso_dir()) / Path(filename).name
        if not target.exists():
            raise BackendError(f"ISO '{filename}' not found after transfer.")
        owner = self._qemu_owner()
        try:
            if owner:
                os.chown(target, owner[0], owner[1])
            os.chmod(target, 0o644)
        except OSError as e:
            raise BackendError(f"Could not set ISO permissions: {e}")
        try:
            self._conn.storagePoolLookupByName(ISO_POOL).refresh(0)
        except libvirt.libvirtError:
            pass

    def fetch_iso(self, url: str, filename: str | None = None) -> str:
        from urllib.parse import urlparse
        if not filename:
            filename = os.path.basename(urlparse(url).path) or "download.iso"
        if not filename.lower().endswith(".iso"):
            filename += ".iso"
        filename = os.path.basename(filename)  # strip any path components
        target = Path(self.iso_dir()) / filename
        if target.exists():
            raise BackendError(f"An ISO named '{filename}' already exists.")
        # Stream the download with curl (handles redirects, shows progress in
        # the daemon log). Run as a subprocess so a huge ISO doesn't block in
        # Python memory.
        try:
            subprocess.run(
                ["curl", "-fSL", "--connect-timeout", "20",
                 "-o", str(target), url],
                check=True, capture_output=True, text=True, timeout=7200,
            )
        except subprocess.CalledProcessError as e:
            target.unlink(missing_ok=True)
            raise BackendError(f"Download failed: {e.stderr or e}")
        except subprocess.TimeoutExpired:
            target.unlink(missing_ok=True)
            raise BackendError("Download timed out.")
        self.finalize_iso(filename)
        return filename

    def delete_iso(self, filename: str) -> None:
        target = Path(self.iso_dir()) / Path(filename).name
        if not target.exists():
            raise BackendError(f"ISO '{filename}' not found.")
        try:
            target.unlink()
        except OSError as e:
            raise BackendError(f"Could not delete ISO: {e}")
        try:
            self._conn.storagePoolLookupByName(ISO_POOL).refresh(0)
        except libvirt.libvirtError:
            pass

    def eject_iso(self, name: str) -> None:
        """Detach install media and make the VM boot from its disk.

        Updates the saved config (empty drive, disk first in boot order) and,
        if the VM is running, pulls the disc from the live drive too.
        """
        dom = self._lookup(name)
        if dom.isActive():
            live = ET.fromstring(dom.XMLDesc(0))
            for disk in live.findall("./devices/disk[@device='cdrom']"):
                if disk.find("source") is None:
                    continue
                target = disk.find("target")
                empty = ET.Element("disk", type="file", device="cdrom")
                ET.SubElement(empty, "driver", name="qemu", type="raw")
                ET.SubElement(empty, "target", dev=target.get("dev"),
                              bus=target.get("bus"))
                ET.SubElement(empty, "readonly")
                try:
                    dom.updateDeviceFlags(
                        ET.tostring(empty, encoding="unicode"),
                        libvirt.VIR_DOMAIN_DEVICE_MODIFY_LIVE
                        | libvirt.VIR_DOMAIN_DEVICE_MODIFY_FORCE)
                except libvirt.libvirtError as e:
                    raise BackendError(f"Could not eject the disc: {e}")

        # The saved config, not the live one: that carries runtime-only detail.
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE
                                         | libvirt.VIR_DOMAIN_XML_SECURE))
        for disk in root.findall("./devices/disk[@device='cdrom']"):
            src = disk.find("source")
            if src is not None:
                disk.remove(src)
        os_el = root.find("./os")
        if os_el is not None:
            for b in os_el.findall("boot"):
                os_el.remove(b)
            ET.SubElement(os_el, "boot", dev="hd")
            ET.SubElement(os_el, "boot", dev="cdrom")
        try:
            self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        except libvirt.libvirtError as e:
            raise BackendError(f"Could not update VM: {e}")
