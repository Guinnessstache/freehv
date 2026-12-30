"""VM snapshots for the libvirt backend.

These are qcow2 *internal* snapshots: everything lives inside the VM's own
disk file, so there are no backing chains to manage or lose. A running VM is
always captured with its memory (reverting resumes it exactly where it was); a
powered-off VM gets a disk-only snapshot.

The cost: a running guest is paused while its memory is written out.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import List

import libvirt  # type: ignore

from .base import BackendError, Snapshot


class SnapshotMixin:
    def _snapshot(self, name: str, snap: str):
        try:
            return self._lookup(name).snapshotLookupByName(snap, 0)
        except libvirt.libvirtError:
            raise BackendError(f"'{name}' has no snapshot named '{snap}'.")

    def list_snapshots(self, name: str) -> List[Snapshot]:
        dom = self._lookup(name)
        out = []
        try:
            # Parents first, so same-second snapshots still sort correctly.
            for s in dom.listAllSnapshots(
                    libvirt.VIR_DOMAIN_SNAPSHOT_LIST_TOPOLOGICAL):
                root = ET.fromstring(s.getXMLDesc(0))
                state = root.findtext("./state") or ""
                out.append(Snapshot(
                    name=s.getName(),
                    description=root.findtext("./description") or "",
                    created=int(root.findtext("./creationTime") or 0),
                    with_memory=state in ("running", "paused"),
                    parent=root.findtext("./parent/name"),
                    current=bool(s.isCurrent(0))))
        except libvirt.libvirtError as e:
            raise BackendError(str(e))
        return sorted(out, key=lambda s: s.created)

    def create_snapshot(self, name: str, snap: str, description: str,
                        job) -> str:
        dom = self._lookup(name)
        if snap in {s.name for s in self.list_snapshots(name)}:
            raise BackendError(f"'{name}' already has a snapshot named '{snap}'.")
        disks = self._disks(dom)
        for d in disks:
            if d["format"] != "qcow2":
                raise BackendError(f"Disk {d['path']} is {d['format']}; "
                                   "snapshots need qcow2 disks.")
        running = bool(dom.isActive())
        if running:
            if self._cpu_pinned(dom):
                raise BackendError(self._cpu_pinned_message(name))
            need = dom.info()[1] * 1024         # worst case: all guest RAM
            free = self._free_bytes(disks[0]["path"]) if disks else need
            if free < need:
                raise BackendError(
                    f"Not enough disk space: saving memory needs up to "
                    f"{need / 1e9:.1f} GB, {free / 1e9:.1f} GB is free. "
                    "Power the VM off for a disk-only snapshot.")
        job.update("saving disk and memory — the VM is paused until this "
                   "finishes" if running else "saving disk")
        root = ET.Element("domainsnapshot")
        ET.SubElement(root, "name").text = snap
        ET.SubElement(root, "description").text = description
        try:
            dom.snapshotCreateXML(ET.tostring(root, encoding="unicode"), 0)
        except libvirt.libvirtError as e:
            raise BackendError(f"Snapshot failed: {e}")
        return f"snapshot '{snap}' created"

    def revert_snapshot(self, name: str, snap: str, job) -> str:
        s = self._snapshot(name, snap)
        job.update(f"reverting to '{snap}'")
        dom = self._lookup(name)
        try:
            try:
                dom.revertToSnapshot(s, 0)
            except libvirt.libvirtError as e:
                if e.get_error_code() != libvirt.VIR_ERR_SNAPSHOT_REVERT_RISKY:
                    raise
                # Current QEMU process can't load this state in place; libvirt
                # wants consent to restart it. The user already agreed to
                # discard the current state.
                dom.revertToSnapshot(
                    s, libvirt.VIR_DOMAIN_SNAPSHOT_REVERT_FORCE)
        except libvirt.libvirtError as e:
            raise BackendError(f"Revert failed: {e}")
        return f"reverted to '{snap}'"

    def delete_snapshot(self, name: str, snap: str, job) -> str:
        s = self._snapshot(name, snap)
        job.update(f"deleting snapshot '{snap}'")
        try:
            s.delete(0)
        except libvirt.libvirtError as e:
            raise BackendError(f"Could not delete snapshot: {e}")
        return f"snapshot '{snap}' deleted"
