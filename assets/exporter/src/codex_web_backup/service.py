"""Cron enqueues locally; an application-owned worker performs desktop IPC."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import signal
import threading
import time
import uuid

from .backup import config_from, run
from .storage import atomic_write, json_text


def enqueue(config: dict, *, retry_failed=False, limit=None) -> dict:
    private = Path(config["output"]) / ".backup"
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (private / "queue.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = private / "pending.json"
        request = json.loads(path.read_text()) if path.exists() else {}
        request.update(nonce=str(uuid.uuid4()), requested_at=time.time())
        if retry_failed:
            request["retry_failed"] = True
            request.pop("retry_after", None)  # An explicit retry may bypass backoff.
        if limit is not None:
            request["limit"] = limit  # Latest explicit limit wins; cron has none.
        atomic_write(path, json_text(request))
    return {"queued": True, "requested_at": request["requested_at"]}


def consume_request(private: Path, nonce: str, result: dict, now: float):
    path = private / "pending.json"
    with (private / "queue.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            return
        current = json.loads(path.read_text())
        if current["nonce"] != nonce:
            return  # A newer cron request must not be removed by this run.
        if result.get("error"):
            current["retry_after"] = now + 3600
            atomic_write(path, json_text(current))
        elif not result.get("skipped"):
            path.unlink()


def serve(config_path: Path):
    config = config_from(config_path)
    private = Path(config["output"]) / ".backup"
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    with (private / "service.lock").open("a+") as lock:
        while not stop.is_set():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                stop.wait(5)
        if stop.is_set():
            return
        status = {"pid": os.getpid(), "started_at": time.time(), "running_backup": False}
        def heartbeat():
            while not stop.is_set():
                atomic_write(private / "service.json", json_text({**status, "heartbeat_at": time.time(), "alive": True}))
                stop.wait(10)
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            while not stop.is_set():
                request_path = private / "pending.json"
                if request_path.exists():
                    request = json.loads(request_path.read_text())
                    if request.get("retry_after", 0) <= time.time():
                        status["running_backup"] = True
                        try:
                            result = run(config_from(config_path), retry_failed=request.get("retry_failed") is True,
                                         limit=request.get("limit"))
                            consume_request(private, request["nonce"], result, time.time())
                        finally:
                            status["running_backup"] = False
                stop.wait(3)
        finally:
            stop.set()
            thread.join(timeout=2)
            atomic_write(private / "service.json", json_text({**status, "heartbeat_at": time.time(), "alive": False}))
