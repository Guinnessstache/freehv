"""Background jobs for operations too slow for one HTTP request.

Migrations and memory snapshots can run for minutes. Each runs in its own
thread and reports progress here; the UI polls /api/jobs. A VM can only have
one job at a time, and the API refuses to start/stop/delete a VM while it has
one -- powering on a guest halfway through a disk copy would corrupt it.
"""

from __future__ import annotations

import sys
import threading
import time
import uuid
from typing import Callable

from backends import BackendError


class JobCancelled(Exception):
    """Raised inside a job when the user cancelled it."""

    def __init__(self, message: str = "cancelled — nothing was changed"):
        super().__init__(message)


class Job:
    def __init__(self, kind: str, vm: str, title: str, cancellable: bool) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.kind, self.vm, self.title = kind, vm, title
        self.cancellable = cancellable
        self.status = "running"      # running | done | failed | cancelled
        self.progress: float | None = None   # percent, None = indeterminate
        self.message = "starting…"
        self.started, self.finished = time.time(), None
        self._cancel = threading.Event()

    # --- called from inside the job ---
    def update(self, message: str | None = None,
               progress: float | None = None) -> None:
        if message is not None:
            self.message = message
        if progress is not None:
            # Never run backwards: a busy guest re-dirties memory mid-copy.
            self.progress = max(self.progress or 0, min(99.0, progress))

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        self._cancel.set()
        self.message = "cancelling…"

    def check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise JobCancelled()

    def commit(self) -> None:
        """Point of no return: refuse cancellation from here on."""
        self.check_cancelled()
        self.cancellable = False

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "vm": self.vm,
                "title": self.title, "status": self.status,
                "progress": self.progress, "message": self.message,
                "cancellable": self.cancellable and self.status == "running"
                and not self.cancelled,
                "elapsed": round((self.finished or time.time()) - self.started)}


class JobManager:
    KEEP = 20            # finished jobs remembered

    def __init__(self) -> None:
        self._jobs: list[Job] = []
        self._lock = threading.Lock()

    def start(self, kind: str, vm: str, title: str,
              fn: Callable[[Job], str | None], cancellable: bool = False) -> Job:
        job = Job(kind, vm, title, cancellable)
        with self._lock:
            busy = self._busy(vm)
            if busy:
                raise BackendError(f"'{vm}' is busy: {busy.title}.")
            done = [j for j in self._jobs if j.status != "running"]
            for old in done[:max(0, len(done) - self.KEEP)]:
                self._jobs.remove(old)
            self._jobs.append(job)
        threading.Thread(target=self._run, args=(job, fn), daemon=True).start()
        return job

    def _run(self, job: Job, fn) -> None:
        try:
            result = fn(job)
            job.message, job.progress, status = result or "done", 100.0, "done"
        except JobCancelled as e:
            job.message, status = str(e), "cancelled"
        except BackendError as e:
            job.message, status = str(e), "failed"
        except Exception as e:  # noqa: BLE001 -- surface it, never lose it
            print(f"[freehv] job '{job.title}' crashed: {e!r}", file=sys.stderr)
            job.message, status = f"unexpected error: {e}", "failed"
        job.finished = time.time()
        job.status = status          # last: this is what unlocks the VM

    def _busy(self, vm: str) -> Job | None:
        return next((j for j in self._jobs
                     if j.vm == vm and j.status == "running"), None)

    def busy(self, vm: str) -> Job | None:
        with self._lock:
            return self._busy(vm)

    def any_running(self) -> Job | None:
        with self._lock:
            return next((j for j in self._jobs if j.status == "running"), None)

    def get(self, job_id: str) -> dict:
        with self._lock:
            for j in self._jobs:
                if j.id == job_id:
                    return j.to_dict()
        raise BackendError("No such task.")

    def list(self) -> list[dict]:
        with self._lock:
            return [j.to_dict() for j in reversed(self._jobs)]

    def cancel(self, job_id: str) -> None:
        with self._lock:
            job = next((j for j in self._jobs if j.id == job_id), None)
        if not job or job.status != "running":
            raise BackendError("That task is no longer running.")
        if not job.cancellable:
            raise BackendError("That task can't be cancelled at this point.")
        job.cancel()
