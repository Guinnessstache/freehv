"""Moving VMs between paired FreeHV hosts.

Running VM -> live migration. Memory (and disks, unless both hosts share the
storage) are copied while the guest runs; it pauses only for the final
switchover. The two libvirt daemons do this between themselves.

Powered-off VM -> its disk files are copied over the peer libvirt connection.
This keeps snapshots, which live migration can't carry.

The rule everywhere below: the source copy is deleted only after the
destination is confirmed good, and when unsure, nothing is deleted.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

import libvirt  # type: ignore

from .base import BackendError, MigrationCheck, MigrationPlan

_VOL_XML = """\
<volume type='file'>
  <name>{name}</name>
  <capacity unit='bytes'>{size}</capacity>
  <allocation unit='bytes'>0</allocation>
  <target><format type='raw'/></target>
</volume>
"""


def _gb(n: float) -> str:
    return f"{n / 1e9:.1f} GB"


class MigrationMixin:
    # --- peers -----------------------------------------------------------
    @contextmanager
    def _peer_conn(self, address: str, uri: str):
        # Probe first: ssh to a powered-off host would hang for minutes.
        try:
            socket.create_connection((address, 22), timeout=3).close()
        except OSError as e:
            raise BackendError(f"Can't reach {address} (SSH): {e}")
        try:
            conn = libvirt.open(uri)
        except libvirt.libvirtError as e:
            raise BackendError(f"Can't connect to libvirt on {address}: {e}")
        try:
            yield conn
        finally:
            try:
                conn.close()
            except libvirt.libvirtError:
                pass

    @staticmethod
    def _available_mb(conn) -> int:
        """Memory usable for a new guest. getFreeMemory() ignores reclaimable
        page cache, so a box that has just copied a disk looks full."""
        st = conn.getMemoryStats(libvirt.VIR_NODE_MEMORY_STATS_ALL_CELLS, 0)
        return (st.get("free", 0) + st.get("cached", 0)
                + st.get("buffers", 0)) // 1024

    def peer_status(self, address: str, uri: str) -> dict:
        with self._peer_conn(address, uri) as conn:
            info = conn.getInfo()
            return {"cpus": info[2], "memory_mb": info[1],
                    "memory_free_mb": self._available_mb(conn),
                    "vm_count": len(conn.listAllDomains()),
                    "hostname": conn.getHostname()}

    def host_id(self) -> str:
        return ET.fromstring(
            self._conn.getCapabilities()).findtext("./host/uuid") or ""

    # --- preflight -------------------------------------------------------
    def plan_migration(self, name: str, address: str, uri: str) -> MigrationPlan:
        with self._peer_conn(address, uri) as remote:
            return self._plan(self._lookup(name), remote)[0]

    def _plan(self, dom, remote) -> tuple[MigrationPlan, list[dict]]:
        """Everything that would make the move fail, found before it starts."""
        name = dom.name()
        checks: list[MigrationCheck] = []

        def block(text, fix=None):
            checks.append(MigrationCheck("block", text, fix))

        def warn(text):
            checks.append(MigrationCheck("warn", text))

        def ok(text):
            checks.append(MigrationCheck("ok", text))

        state = dom.state()[0]
        live = bool(dom.isActive())
        if live and state != libvirt.VIR_DOMAIN_RUNNING:
            block("The VM is paused or changing state. It must be running or "
                  "powered off.")
        elif not live and dom.hasManagedSaveImage(0):
            block("The VM has a saved (hibernated) state. Start it first.")

        # identity
        if remote.getHostname() == self._conn.getHostname():
            block("Both hosts now have the same name; libvirt can't migrate "
                  "between them. Rename one.")
        for lookup, key, what in ((remote.lookupByName, name, "named"),
                                  (remote.lookupByUUIDString,
                                   dom.UUIDString(), "with ID")):
            try:
                lookup(key)
                block(f"The destination already has a VM {what} '{key}'.")
                break
            except libvirt.libvirtError:
                pass

        # storage
        disks = self._disks(dom)
        shared_flags = []
        needed: dict[str, int] = {}
        for d in disks:
            self._plan_disk(d, remote, block, needed)
            if d.get("remote_pool"):
                shared_flags.append(d["shared"])
        shared = bool(shared_flags) and all(shared_flags)
        if any(shared_flags) and not shared:
            block("Some of this VM's disks are on shared storage and some "
                  "aren't. That mix isn't supported.")
        copy_bytes, free_bytes = sum(needed.values()), 0
        for pool_name, size in needed.items():
            pool = remote.storagePoolLookupByName(pool_name)
            free = pool.info()[3]
            free_bytes = min(free_bytes or free, free)
            if free < size:
                block(f"Destination pool '{pool_name}' has {_gb(free)} free; "
                      f"the disks need {_gb(size)}.")
            else:
                ok(f"Storage: {_gb(size)} to copy, {_gb(free)} free on the "
                   "destination.")
        if shared:
            ok("Storage is shared by both hosts, so no disk copy is needed.")

        root = ET.fromstring(dom.XMLDesc(0))
        for src in root.findall("./devices/disk[@device='cdrom']/source"):
            iso = src.get("file")
            if iso and not self._remote_volume(remote, iso):
                block(f"ISO '{os.path.basename(iso)}' is attached and isn't on "
                      "the destination. Eject it first.", "eject-iso")

        # network
        for src in root.findall("./devices/interface[@type='network']/source"):
            net = src.get("network")
            try:
                rnet = remote.networkLookupByName(net)
            except libvirt.libvirtError:
                block(f"The destination has no network named '{net}'.")
                continue
            if not rnet.isActive():
                block(f"Network '{net}' isn't active on the destination.")
                continue
            fwd = ET.fromstring(rnet.XMLDesc(0)).find("./forward")
            if live and fwd is not None and fwd.get("mode") == "nat":
                warn(f"Network '{net}' is NAT, which is private to each host: "
                     "the VM keeps running but its open connections will drop. "
                     "Use a LAN network for an uninterrupted move.")
            else:
                ok(f"Network '{net}' is available.")

        # machine type
        os_type = root.find("./os/type")
        try:
            remote.getDomainCapabilities(
                root.findtext("./devices/emulator"), os_type.get("arch"),
                os_type.get("machine"), root.get("type"), 0)
        except libvirt.libvirtError:
            block(f"The destination's QEMU doesn't support this VM's machine "
                  f"type ({os_type.get('machine')}). Update its OS packages.")

        free, need = self._available_mb(remote), dom.info()[1] // 1024
        if live:
            if free < need:
                block(f"The VM needs {need} MB of memory; the destination has "
                      f"{free} MB available.")
            else:
                ok(f"Memory: {need} MB needed, {free} MB available.")
            count = dom.snapshotNum(0)
            if count:
                block(f"The VM has {count} snapshot(s), which can't move while "
                      "it's running. Shut it down to move it with its "
                      "snapshots, or delete them.")
            if self._cpu_pinned(dom):
                block(self._cpu_pinned_message(name), "cpu-host")
            else:
                self._plan_cpu(dom, remote, block, warn, ok)

        plan = MigrationPlan(
            mode="live" if live else "cold", shared_storage=shared,
            ok=not any(c.level == "block" for c in checks), checks=checks,
            memory_mb=need, free_memory_mb=free, copy_bytes=copy_bytes,
            free_bytes=free_bytes)
        return plan, disks

    def _plan_disk(self, d: dict, remote, block, needed) -> None:
        path = Path(d["path"])
        d["shared"] = False
        if d["backing"]:
            block(f"Disk {path.name} depends on another file "
                  f"({d['backing']}). Flatten it first.")
            return
        pool = self._pool_for(self._conn, path)
        if pool is None:
            block(f"Disk {path} isn't in a FreeHV storage pool.")
            return
        rpool = self._pool_for(remote, path)
        if rpool is None or not rpool.isActive():
            block(f"The destination has no active storage pool at "
                  f"{path.parent}.")
            return
        d["remote_pool"] = rpool.name()
        d["shared"] = self._is_shared(path.parent, rpool)
        if d["shared"]:
            return
        # _is_shared refreshed the pool, so this sees stray files too.
        if path.name in rpool.listVolumes():
            block(f"The destination already has a disk file named "
                  f"'{path.name}'. Remove or rename it there first.")
        needed[rpool.name()] = (needed.get(rpool.name(), 0)
                                + os.stat(path).st_blocks * 512)

    @staticmethod
    def _is_shared(directory: Path, rpool) -> bool:
        """Do both hosts see the same directory? Answered by experiment, since
        getting it wrong would mean deleting the VM's only disk."""
        probe = directory / f"freehv-probe-{uuid.uuid4().hex}.tmp"
        try:
            probe.touch()
            rpool.refresh(0)
            return probe.name in rpool.listVolumes()
        except OSError as e:
            raise BackendError(f"Can't write to {directory}: {e}")
        finally:
            probe.unlink(missing_ok=True)

    def _plan_cpu(self, dom, remote, block, warn, ok) -> None:
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_MIGRATABLE))
        cpu = root.find("./cpu")
        if cpu is None or cpu.get("mode") == "maximum":
            return
        if cpu.get("mode") == "host-passthrough":
            same = self._host_cpu(self._conn) == self._host_cpu(remote)
        else:
            os_type = root.find("./os/type")
            try:
                res = remote.compareHypervisorCPU(
                    root.findtext("./devices/emulator"), os_type.get("arch"),
                    os_type.get("machine"), root.get("type"),
                    ET.tostring(cpu, encoding="unicode"), 0)
                same = res > 0      # IDENTICAL or SUPERSET
            except libvirt.libvirtError as e:
                print(f"[freehv] CPU comparison unavailable: {e}",
                      file=sys.stderr)
                return              # libvirt still checks at switchover
        vendors = {ET.fromstring(c.getCapabilities()).findtext(
            "./host/cpu/vendor") for c in (self._conn, remote)}
        if len(vendors) > 1:
            warn("One host is Intel and the other AMD. Live moves between "
                 "them often start fine but can crash the guest; powered-off "
                 "moves are safe.")
        if same:
            ok("The destination CPU supports everything this VM uses.")
        else:
            block("The destination CPU lacks features this VM is using. "
                  "Switch the VM to the Compatible CPU type.",
                  "cpu-compatible")

    @staticmethod
    def _host_cpu(conn) -> str:
        cpu = ET.fromstring(conn.getCapabilities()).find("./host/cpu")
        if cpu is None:
            return ""
        return "|".join([cpu.findtext("model") or ""] + sorted(
            f.get("name", "") for f in cpu.findall("feature")))

    @staticmethod
    def _remote_volume(conn, path: str):
        try:
            return conn.storageVolLookupByPath(path)
        except libvirt.libvirtError:
            return None

    # --- execution -------------------------------------------------------
    def migrate_vm(self, name: str, address: str, uri: str, job) -> str:
        job.update("checking both hosts")
        with self._peer_conn(address, uri) as remote:
            dom = self._lookup(name)
            plan, disks = self._plan(dom, remote)
            if not plan.ok:
                raise BackendError(" ".join(
                    c.text for c in plan.checks if c.level == "block"))
            job.check_cancelled()
            local = [] if plan.shared_storage else disks
            if plan.mode == "live":
                return self._migrate_live(dom, remote, address, uri, local, job)
            return self._migrate_cold(dom, remote, local, job)

    def _migrate_live(self, dom, remote, address, uri, disks, job) -> str:
        name = dom.name()
        flags = (libvirt.VIR_MIGRATE_LIVE | libvirt.VIR_MIGRATE_PEER2PEER
                 | libvirt.VIR_MIGRATE_PERSIST_DEST
                 | libvirt.VIR_MIGRATE_UNDEFINE_SOURCE
                 | libvirt.VIR_MIGRATE_ABORT_ON_ERROR
                 # Slow down a guest that dirties memory faster than the link.
                 | libvirt.VIR_MIGRATE_AUTO_CONVERGE)
        if disks:
            flags |= libvirt.VIR_MIGRATE_NON_SHARED_DISK
        # Name the address explicitly: by default libvirt uses the
        # destination's hostname, which home networks rarely resolve.
        params = {libvirt.VIR_MIGRATE_PARAM_URI: f"tcp://{address}"}
        autostart = dom.autostart()

        error: list[Exception] = []

        def run():
            try:
                dom.migrateToURI3(uri, params, flags)
            except Exception as e:  # noqa: BLE001
                error.append(e)

        job.update("copying disks and memory" if disks else "copying memory")
        t = threading.Thread(target=run, daemon=True)
        t.start()
        aborted = False
        while t.is_alive():
            t.join(0.5)
            if job.cancelled and not aborted:
                try:
                    dom.abortJob()
                    aborted = True
                except libvirt.libvirtError:
                    pass            # between phases; try again
            try:
                st = dom.jobStats()
                total = st.get("data_total", 0)
                if total:
                    left = st.get("data_remaining", 0)
                    job.update(f"copying — {_gb(total - left)} of {_gb(total)}",
                               100 * (total - left) / total)
            except libvirt.libvirtError:
                pass                # domain is leaving this host

        # Judge by where the VM actually is, not only by the return value.
        arrived = None
        try:
            arrived = remote.lookupByName(name)
            on_dest = bool(arrived.isActive())
        except libvirt.libvirtError as e:
            on_dest = (False if e.get_error_code()
                       == libvirt.VIR_ERR_NO_DOMAIN else None)
        if error or not on_dest:
            if on_dest is False:
                self._remove_partial(remote, disks)
            reason = str(error[0]) if error else "it didn't start there"
            if on_dest is None:
                raise BackendError(
                    f"Lost contact with the destination ({reason}). Check both "
                    "hosts before starting the VM; no disks were deleted.")
            if job.cancelled:
                from jobs import JobCancelled
                raise JobCancelled()
            raise BackendError(f"Migration failed: {reason}. The VM is still "
                               "on this host.")

        note = ""
        try:
            down = arrived.jobStats(
                libvirt.VIR_DOMAIN_JOB_STATS_COMPLETED).get("downtime")
            if down is not None:
                note = f", paused for {down} ms"
        except libvirt.libvirtError:
            pass
        if autostart:
            try:
                arrived.setAutostart(1)
            except libvirt.libvirtError:
                pass
        note += self._remove_source_disks(name, disks)
        return f"now running on {remote.getHostname()}{note}"

    def _migrate_cold(self, dom, remote, disks, job) -> str:
        name = dom.name()
        xml = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_SECURE
                          | libvirt.VIR_DOMAIN_XML_INACTIVE)
        snaps = [(s.getXMLDesc(libvirt.VIR_DOMAIN_SNAPSHOT_XML_SECURE),
                  bool(s.isCurrent(0)))
                 for s in dom.listAllSnapshots(
                     libvirt.VIR_DOMAIN_SNAPSHOT_LIST_TOPOLOGICAL)]
        before = [self._fingerprint(d["path"]) for d in disks]
        total = sum(os.path.getsize(d["path"]) for d in disks) or 1
        copied = 0
        created, rdom = [], None
        try:
            for d in disks:
                vol = self._create_remote_volume(remote, d)
                created.append(vol)
                copied += self._upload(vol, d["path"], remote, job, copied,
                                       total)
            job.commit()
            job.update("registering the VM on the destination")
            for d in disks:
                self._verify_copy(remote, d)
            if dom.isActive() or before != [
                    self._fingerprint(d["path"]) for d in disks]:
                raise BackendError("The VM or its disk changed during the "
                                   "copy, so the move was abandoned.")
            rdom = remote.defineXML(xml)
            for sxml, current in snaps:
                f = libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_REDEFINE
                if current:
                    f |= libvirt.VIR_DOMAIN_SNAPSHOT_CREATE_CURRENT
                rdom.snapshotCreateXML(sxml, f)
            if dom.autostart():
                rdom.setAutostart(1)
            dom.undefineFlags(self._undefine_flags())
        except BaseException as e:
            # Undo the destination. The source hasn't been touched.
            try:
                if rdom is not None:
                    rdom.undefineFlags(self._undefine_flags())
                for vol in created:
                    vol.delete(0)
            except libvirt.libvirtError as e2:
                print(f"[freehv] cleanup on destination failed: {e2}",
                      file=sys.stderr)
            if isinstance(e, libvirt.libvirtError):
                raise BackendError(f"Move failed: {e}. The VM is still on this "
                                   "host.")
            raise
        note = self._remove_source_disks(name, disks)
        kept = f" with {len(snaps)} snapshot(s)" if snaps else ""
        return f"moved to {remote.getHostname()}{kept}{note}"

    # --- copy helpers ----------------------------------------------------
    @staticmethod
    def _fingerprint(path: str) -> tuple:
        st = os.stat(path)
        return st.st_ino, st.st_size, st.st_mtime_ns

    @staticmethod
    def _create_remote_volume(remote, d):
        # Declared raw so the qcow2 file is copied byte for byte.
        pool = remote.storagePoolLookupByName(d["remote_pool"])
        root = ET.fromstring(_VOL_XML.format(
            name="", size=os.path.getsize(d["path"])))
        root.find("name").text = os.path.basename(d["path"])
        return pool.createXML(ET.tostring(root, encoding="unicode"), 0)

    @staticmethod
    def _upload(vol, path, remote, job, base, total) -> int:
        size = os.path.getsize(path)
        fd = os.open(path, os.O_RDONLY)
        cancelled = []

        def progress():
            pos = os.lseek(fd, 0, os.SEEK_CUR)
            job.update(f"copying disk — {_gb(base + pos)} of {_gb(total)}",
                       100 * (base + pos) / total)

        def read(_stream, nbytes, _):
            if job.cancelled:
                cancelled.append(True)
                raise RuntimeError("cancelled")
            progress()
            return os.read(fd, nbytes)

        def hole(_stream, _):
            """-> [in_data, bytes left in this data run or hole]"""
            cur = os.lseek(fd, 0, os.SEEK_CUR)
            if cur >= size:
                return [False, 0]
            try:
                data = os.lseek(fd, cur, os.SEEK_DATA)
            except OSError:             # ENXIO: only hole until EOF
                os.lseek(fd, cur, os.SEEK_SET)
                return [False, size - cur]
            if data > cur:
                os.lseek(fd, cur, os.SEEK_SET)
                return [False, data - cur]
            end = os.lseek(fd, cur, os.SEEK_HOLE)
            os.lseek(fd, cur, os.SEEK_SET)
            return [True, end - cur]

        def skip(_stream, length, _):
            return os.lseek(fd, length, os.SEEK_CUR)

        stream = remote.newStream(0)
        try:
            vol.upload(stream, 0, size,
                       libvirt.VIR_STORAGE_VOL_UPLOAD_SPARSE_STREAM)
            stream.sparseSendAll(read, hole, skip, None)
            stream.finish()
        except (libvirt.libvirtError, RuntimeError):
            # sparseSendAll aborts the stream itself on a handler error.
            if cancelled:
                job.check_cancelled()
            raise
        finally:
            os.close(fd)
        return size

    def _verify_copy(self, remote, d) -> None:
        pool = remote.storagePoolLookupByName(d["remote_pool"])
        pool.refresh(0)
        vol = pool.storageVolLookupByName(os.path.basename(d["path"]))
        fmt = ET.fromstring(vol.XMLDesc(0)).find("./target/format").get("type")
        if vol.info()[1] != d["capacity"] or fmt != d["format"]:
            raise BackendError("The copied disk doesn't match the original.")

    @staticmethod
    def _remove_partial(remote, disks) -> None:
        """Preflight proved these files didn't exist on the destination, and
        the VM isn't defined there, so whatever is there now is our debris."""
        for d in disks:
            try:
                pool = remote.storagePoolLookupByName(d["remote_pool"])
                pool.refresh(0)
                pool.storageVolLookupByName(
                    os.path.basename(d["path"])).delete(0)
            except libvirt.libvirtError:
                pass                # libvirt already cleaned up

    def _remove_source_disks(self, name: str, disks) -> str:
        try:
            self._lookup(name)
            return " (still registered here, so its old disk was kept)"
        except BackendError:
            pass
        kept = []
        for d in disks:
            try:
                Path(d["path"]).unlink(missing_ok=True)
            except OSError:
                kept.append(d["path"])
        self._refresh_pools()
        return f". Couldn't delete old disk {', '.join(kept)}" if kept else ""
