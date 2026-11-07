"""PC-side client for the local face worker (main venv, stdlib only).

The client spawns the InsightFace worker (``face_worker.py``) as a hidden
subprocess and speaks its bounded JSON-lines protocol.  Constraints:

* ``subprocess.Popen`` with a Python argv list, ``shell=False``, hidden
  window on Windows, and an explicit environment allowlist so cloud API
  keys or other secrets in the parent environment are never inherited.
* Bounded waits for startup, per-request responses and shutdown; fixed
  statuses for every failure mode.  Protocol lines are size-capped.
* latest-only scheduling: at most one pending (unsent) frame is kept; a
  newer frame replaces it and the older one is dropped immediately.  No
  stale request accumulation.  The client never grabs frames by itself.
* The service can stay resident while idle, but no JPEG is ever written
  to the worker without an active session (token + connection_generation
  validated at every I/O boundary and on every returned result).
* On session end or client close, pending frames and old results are
  dropped with neutral statuses; stale results can never be delivered
  into a later session.
* The process launcher is injectable so tests can run an offline fake
  worker and exercise concurrency, timeouts and crash paths.

Deployment parameters come from explicit arguments or an (ignored)
``face_runtime.local.json`` holding only the worker Python path, model
root and CPU parameters.  No real configuration is written by this
module.
"""

from __future__ import annotations

import json
import math
import os
import queue
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, BinaryIO

from face_worker import (
    ERROR_JPEG_MISSING,
    ERROR_JPEG_TOO_LARGE,
    ERROR_INVALID_CONNECTION_GENERATION,
    ERROR_INVALID_REQUEST_ID,
    ERROR_INVALID_SEQUENCE,
    ERROR_INVALID_CAPTURED_AT,
    ERROR_INVALID_SESSION_TOKEN,
    FRAME_HEIGHT,
    FRAME_WIDTH,
    ID_CHARSET,
    INTER_OP_THREADS,
    INTRA_OP_THREADS,
    MAX_JPEG_BYTES,
    MAX_LINE_BYTES,
    MAX_REQUEST_ID_LEN,
    MAX_TOKEN_LEN,
    PROTOCOL_VERSION,
    echo_ownership,
    validate_frame_request,
)

# --- fixed statuses -------------------------------------------------------

STATUS_OK = "ok"
STATUS_SENT = "sent"
STATUS_QUEUED_LATEST = "queued_latest"
STATUS_NOT_RUNNING = "not_running"
STATUS_ALREADY_RUNNING = "already_running"
STATUS_START_TIMEOUT = "start_timeout"
STATUS_START_FAILED = "start_failed"
STATUS_PROTOCOL_ERROR = "protocol_error"
STATUS_WORKER_EXITED = "worker_exited"
STATUS_RESPONSE_TIMEOUT = "response_timeout"
STATUS_SHUTDOWN_TIMEOUT = "shutdown_timeout"
STATUS_SHUTDOWN_OK = "shutdown_ok"
STATUS_NO_ACTIVE_SESSION = "no_active_session"
STATUS_SESSION_ALREADY_ACTIVE = "session_already_active"
STATUS_SESSION_MISMATCH = "session_mismatch"
STATUS_SESSION_UNKNOWN = "session_unknown"
STATUS_STALE_SEQUENCE = "stale_sequence"
STATUS_STALE_FRAME = "stale_frame"
STATUS_REQUEST_INVALID = "request_invalid"
STATUS_REQUEST_TOO_LARGE = "request_too_large"
STATUS_SUPERSEDED = "superseded"
STATUS_SESSION_ENDED = "session_ended"
STATUS_STALE_RESULT_DROPPED = "stale_result_dropped"
STATUS_CLIENT_CLOSED = "client_closed"
STATUS_WORKER_ERROR = "worker_error"
STATUS_WORKER_EXIT_CODE = "worker_exit_code"
STATUS_WRITE_TIMEOUT = "write_timeout"

ERROR_OWNERSHIP_MISMATCH = "ownership_mismatch"

# Environment keys the worker subprocess may inherit.  Everything else,
# including every credential-shaped variable, is stripped.
ENV_ALLOWLIST: tuple[str, ...] = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_ARCHITECTURE64",
    "LANG",
    "LC_ALL",
    "TZ",
    "TEMP",
    "TMP",
    "TMPDIR",
)

_ENV_FORBIDDEN_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH")

DEFAULT_START_TIMEOUT_S = 60.0
DEFAULT_RESPONSE_TIMEOUT_S = 10.0
DEFAULT_SHUTDOWN_TIMEOUT_S = 5.0
DEFAULT_WRITE_TIMEOUT_S = 5.0
DEFAULT_MAX_FRAME_AGE_S = 2.0
DEFAULT_MAX_FUTURE_DRIFT_S = 1.0
DEFAULT_STDERR_CAPTURE = 8 * 1024

WINDOWS_CREATE_NO_WINDOW = 0x08000000


class FaceWorkerClientError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class FaceRuntimeConfig:
    """Deployment parameters (explicit injection or ignored local JSON)."""

    python_exe: str
    model_root: str
    skip_hash: bool = False
    intra_op_threads: int = INTRA_OP_THREADS
    inter_op_threads: int = INTER_OP_THREADS
    det_size: tuple[int, int] = (FRAME_WIDTH, FRAME_HEIGHT)

    @staticmethod
    def from_mapping(data: dict[str, Any]) -> "FaceRuntimeConfig":
        if not isinstance(data, dict):
            raise ValueError("runtime config must be an object")
        allowed = {"python_exe", "model_root", "skip_hash", "intra_op_threads", "inter_op_threads", "det_size"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ValueError("runtime config has unknown fields: " + ",".join(unknown))
        python_exe = data.get("python_exe")
        model_root = data.get("model_root")
        if not isinstance(python_exe, str) or not python_exe:
            raise ValueError("python_exe must be a non-empty string")
        if not isinstance(model_root, str) or not model_root:
            raise ValueError("model_root must be a non-empty string")
        skip_hash = data.get("skip_hash", False)
        if not isinstance(skip_hash, bool):
            raise ValueError("skip_hash must be a boolean")
        intra = data.get("intra_op_threads", INTRA_OP_THREADS)
        inter = data.get("inter_op_threads", INTER_OP_THREADS)
        if not isinstance(intra, int) or isinstance(intra, bool) or intra < 1:
            raise ValueError("intra_op_threads must be a positive integer")
        if not isinstance(inter, int) or isinstance(inter, bool) or inter < 1:
            raise ValueError("inter_op_threads must be a positive integer")
        det = data.get("det_size", [FRAME_WIDTH, FRAME_HEIGHT])
        if (not isinstance(det, (list, tuple)) or len(det) != 2
                or any(not isinstance(v, int) or isinstance(v, bool) or v <= 0 for v in det)):
            raise ValueError("det_size must be two positive integers")
        return FaceRuntimeConfig(
            python_exe=python_exe,
            model_root=model_root,
            skip_hash=skip_hash,
            intra_op_threads=intra,
            inter_op_threads=inter,
            det_size=(int(det[0]), int(det[1])),
        )


def load_runtime_config(path: str) -> FaceRuntimeConfig:
    """Load the ignored ``face_runtime.local.json`` deployment file."""
    with open(path, "r", encoding="utf-8") as stream:
        data = json.load(stream)
    return FaceRuntimeConfig.from_mapping(data)


def build_worker_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for the worker: allowlist only, never parent secrets."""
    env: dict[str, str] = {}
    for key in ENV_ALLOWLIST:
        upper = key.upper()
        if any(marker in upper for marker in _ENV_FORBIDDEN_MARKERS):
            continue
        value = os.environ.get(key)
        if isinstance(value, str):
            env[key] = value
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("OMP_NUM_THREADS", str(INTRA_OP_THREADS))
    env.setdefault("OPENBLAS_NUM_THREADS", str(INTRA_OP_THREADS))
    env.setdefault("MKL_NUM_THREADS", str(INTRA_OP_THREADS))
    env.setdefault("NUMEXPR_NUM_THREADS", str(INTRA_OP_THREADS))
    if extra:
        for key, value in extra.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("extra env entries must be strings")
            if any(marker in key.upper() for marker in _ENV_FORBIDDEN_MARKERS):
                raise ValueError("extra env may not carry credential-shaped keys")
            env[key] = value
    return env


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_frame_request_client(request: "FrameRequest") -> None:
    """Client-side mirror of the worker's field validation."""
    if not isinstance(request.request_id, str) or not 1 <= len(request.request_id) <= MAX_REQUEST_ID_LEN:
        raise FaceWorkerClientError(ERROR_INVALID_REQUEST_ID, "request_id out of range")
    if any(ch not in ID_CHARSET for ch in request.request_id):
        raise FaceWorkerClientError(ERROR_INVALID_REQUEST_ID, "request_id charset")
    if not isinstance(request.session_token, str) or not 1 <= len(request.session_token) <= MAX_TOKEN_LEN:
        raise FaceWorkerClientError(ERROR_INVALID_SESSION_TOKEN, "session_token out of range")
    if any(ch not in ID_CHARSET for ch in request.session_token):
        raise FaceWorkerClientError(ERROR_INVALID_SESSION_TOKEN, "session_token charset")
    if not _is_int(request.connection_generation) or request.connection_generation < 0:
        raise FaceWorkerClientError(ERROR_INVALID_CONNECTION_GENERATION, "connection_generation")
    if not _is_int(request.sequence) or request.sequence < 0:
        raise FaceWorkerClientError(ERROR_INVALID_SEQUENCE, "sequence")
    captured = request.captured_at
    if isinstance(captured, bool) or not isinstance(captured, (int, float)):
        raise FaceWorkerClientError(ERROR_INVALID_CAPTURED_AT, "captured_at type")
    if not math.isfinite(float(captured)) or float(captured) <= 0.0:
        raise FaceWorkerClientError(ERROR_INVALID_CAPTURED_AT, "captured_at value")
    if not isinstance(request.jpeg_b64, str) or not request.jpeg_b64:
        raise FaceWorkerClientError(ERROR_JPEG_MISSING, "jpeg_b64 empty")
    max_b64 = ((MAX_JPEG_BYTES + 2) // 3) * 4 + 4
    if len(request.jpeg_b64) > max_b64:
        raise FaceWorkerClientError(ERROR_JPEG_TOO_LARGE, "jpeg_b64 too large")


@dataclass(frozen=True)
class FrameRequest:
    request_id: str
    session_token: str
    connection_generation: int
    sequence: int
    captured_at: float
    jpeg_b64: str

    def as_protocol_message(self) -> dict[str, Any]:
        return {
            "type": "frame",
            "request_id": self.request_id,
            "session_token": self.session_token,
            "connection_generation": self.connection_generation,
            "sequence": self.sequence,
            "captured_at": self.captured_at,
            "jpeg_b64": self.jpeg_b64,
        }


@dataclass(frozen=True)
class FaceRecord:
    bbox: tuple[float, float, float, float]
    landmarks: tuple[tuple[float, float], ...]
    embedding: tuple[float, ...]
    det_score: float
    blur_score: float
    pose: dict[str, float]


@dataclass(frozen=True)
class FrameOutcome:
    status: str
    request_id: str
    session_token: str | None = None
    connection_generation: int | None = None
    sequence: int | None = None
    captured_at: float | None = None
    faces: tuple[FaceRecord, ...] | None = None
    error_code: str | None = None
    detail: str | None = None


@dataclass
class _Pending:
    request: FrameRequest
    callback: Callable[[FrameOutcome], None] | None
    session_epoch: int
    event: threading.Event = field(default_factory=threading.Event)
    outcome: FrameOutcome | None = None
    deadline: float = 0.0
    timer: threading.Timer | None = None
    # Approved: the writer registered this pending as the *current* write in
    # the same fence that validated its session. ``committed`` is set right
    # before the pipe is touched; from then on the bytes may be (partially) in
    # the OS buffer and cannot be retracted, so the worker generation must be
    # discarded instead of reused. ``cancelled`` lets a session end revoke an
    # approved-but-not-yet-committed write without killing a healthy child.
    write_started: bool = False
    committed: bool = False
    cancelled: bool = False
    generation: int = 0

    def complete(self, outcome: FrameOutcome) -> bool:
        if self.outcome is not None:
            return False
        self.outcome = outcome
        if self.timer is not None:
            try:
                self.timer.cancel()
            except Exception:
                pass
            self.timer = None
        self.event.set()
        return True


def _parse_faces(raw: Any) -> tuple[FaceRecord, ...] | None:
    if not isinstance(raw, list):
        return None
    faces: list[FaceRecord] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        bbox = item.get("bbox")
        landmarks = item.get("landmarks")
        embedding = item.get("embedding")
        if (not isinstance(bbox, list) or len(bbox) != 4
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in bbox)):
            return None
        if not isinstance(landmarks, list) or len(landmarks) != 5:
            return None
        norm_points: list[tuple[float, float]] = []
        for point in landmarks:
            if (not isinstance(point, list) or len(point) != 2
                    or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in point)):
                return None
            norm_points.append((float(point[0]), float(point[1])))
        if not isinstance(embedding, list) or not embedding:
            return None
        vector: list[float] = []
        for value in embedding:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            number = float(value)
            if not math.isfinite(number):
                return None
            vector.append(number)
        for key in ("det_score", "blur_score"):
            value = item.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
        pose = item.get("pose")
        if not isinstance(pose, dict):
            return None
        pose_values: dict[str, float] = {}
        for key in ("roll", "pitch", "yaw"):
            value = pose.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            pose_values[key] = float(value)
        faces.append(
            FaceRecord(
                bbox=(float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])),
                landmarks=tuple(norm_points),
                embedding=tuple(vector),
                det_score=float(item.get("det_score")),
                blur_score=float(item.get("blur_score")),
                pose=pose_values,
            )
        )
    return tuple(faces)


class FaceWorkerClient:
    """Owns one worker subprocess and enforces the frame protocol."""

    def __init__(
        self,
        config: FaceRuntimeConfig,
        *,
        popen_factory: Callable[..., Any] | None = None,
        worker_script: str | None = None,
        now_fn: Callable[[], float] = time.time,
        start_timeout_s: float = DEFAULT_START_TIMEOUT_S,
        response_timeout_s: float = DEFAULT_RESPONSE_TIMEOUT_S,
        shutdown_timeout_s: float = DEFAULT_SHUTDOWN_TIMEOUT_S,
        write_timeout_s: float = DEFAULT_WRITE_TIMEOUT_S,
        max_frame_age_s: float = DEFAULT_MAX_FRAME_AGE_S,
        max_future_drift_s: float = DEFAULT_MAX_FUTURE_DRIFT_S,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self._config = config
        self._popen_factory = popen_factory or subprocess.Popen
        self._worker_script = worker_script
        self._now = now_fn
        self._start_timeout_s = float(start_timeout_s)
        self._response_timeout_s = float(response_timeout_s)
        self._shutdown_timeout_s = float(shutdown_timeout_s)
        self._write_timeout_s = float(write_timeout_s)
        self._max_frame_age_s = float(max_frame_age_s)
        self._max_future_drift_s = float(max_future_drift_s)
        self._extra_env = dict(extra_env or {})

        self._lock = threading.RLock()
        # Serializes start/restart/shutdown/close so two lifecycle calls can
        # never interleave generations.
        self._lifecycle_lock = threading.RLock()
        self._proc: Any | None = None
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._writer: threading.Thread | None = None
        # Per-generation writer plumbing: a new worker never shares a queue or
        # a stop flag with the generation before it, so a late writer can only
        # ever drain its own (already revoked) payloads.
        self._write_queue: queue.Queue[Any] = queue.Queue(maxsize=2)
        self._write_state_lock = threading.Lock()
        self._current_write: _Pending | None = None
        self._write_broken = False
        self._writer_stop = threading.Event()
        self._worker_generation = 0
        # Every write/reader/timer captures (proc, generation) and refuses to
        # mutate shared state once its generation is no longer current.
        self._gen_proc: Any | None = None
        self._gen_write_queue: queue.Queue[Any] = self._write_queue
        self._gen_writer_stop: threading.Event = self._writer_stop
        self._stderr_tail: deque[bytes] = deque()
        self._stderr_bytes = 0
        self._ready_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._ready_meta: dict[str, Any] | None = None
        self._ready_error: str | None = None

        self._session_token: str | None = None
        self._connection_generation: int | None = None
        self._session_epoch = 0
        self._last_sequence = -1

        self._inflight: _Pending | None = None
        self._latest_slot: _Pending | None = None
        self._retired_outcomes: dict[str, FrameOutcome] = {}

        self._running = False
        self._closed = False
        self._protocol_errors = 0
        self._stale_results_dropped = 0
        self._superseded_count = 0
        self._worker_exit_code: int | None = None

    # --- lifecycle -------------------------------------------------------

    def start(self) -> str:
        with self._lifecycle_lock:
            with self._lock:
                if self._closed:
                    return STATUS_CLIENT_CLOSED
                if self._running:
                    return STATUS_ALREADY_RUNNING
                script = self._worker_script
                if not script:
                    raise FaceWorkerClientError(STATUS_REQUEST_INVALID,
                                                "worker_script is required")
            # A previous generation (killed writer / ended session) is fully
            # retired *before* a new child is spawned, so no old thread can
            # consume the new queue or kill the new process.
            self._retire_generation()
            with self._lock:
                if self._closed:
                    return STATUS_CLIENT_CLOSED
                generation = self._new_generation_locked()
                argv = [self._config.python_exe, script,
                        "--model-root", self._config.model_root]
                if self._config.skip_hash:
                    argv.append("--skip-hash")
                env = build_worker_env(self._extra_env)
                kwargs: dict[str, Any] = {
                    "stdin": subprocess.PIPE,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "shell": False,
                    "close_fds": True,
                    "env": env,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = WINDOWS_CREATE_NO_WINDOW
                try:
                    proc = self._popen_factory(argv, **kwargs)
                except Exception as exc:
                    self._ready_error = f"popen_failed:{type(exc).__name__}"
                    self._worker_generation = generation
                    return STATUS_START_FAILED
                self._proc = proc
                self._gen_proc = proc
                self._ready_event.clear()
                self._shutdown_event.clear()
                self._ready_meta = None
                self._ready_error = None
                self._write_broken = False
                writer_stop = self._gen_writer_stop
                write_queue = self._gen_write_queue
                self._reader = threading.Thread(
                    target=self._reader_loop, args=(proc, generation),
                    name="face-worker-stdout", daemon=True)
                self._stderr_reader = threading.Thread(
                    target=self._stderr_loop, args=(proc, generation),
                    name="face-worker-stderr", daemon=True)
                self._writer = threading.Thread(
                    target=self._writer_loop,
                    args=(proc, generation, write_queue, writer_stop),
                    name="face-worker-stdin", daemon=True)
                self._reader.start()
                self._stderr_reader.start()
                self._writer.start()
                self._running = True

            if not self._ready_event.wait(self._start_timeout_s):
                self._fail_generation(generation, None, STATUS_START_TIMEOUT,
                                      proc=proc)
                return STATUS_START_TIMEOUT
            with self._lock:
                if generation != self._worker_generation:
                    return STATUS_START_FAILED
                if self._ready_error is not None:
                    self._running = False
                elif self._ready_meta is None:
                    self._ready_error = "worker_exited"
                    self._running = False
            if self._ready_error is not None:
                self._fail_generation(generation, None, STATUS_START_FAILED,
                                      proc=proc)
                return STATUS_START_FAILED
            return STATUS_OK
    def shutdown(self) -> str:
        with self._lifecycle_lock:
            with self._lock:
                if not self._running or self._proc is None:
                    self._finalize_all(STATUS_CLIENT_CLOSED)
                    return STATUS_NOT_RUNNING
                generation = self._worker_generation
                proc = self._proc
                write_queue = self._gen_write_queue
                broken = self._write_broken or self._writer_stop.is_set()
                self._shutdown_event.clear()
            if broken:
                self._retire_generation()
                self._finalize_all(STATUS_WORKER_EXITED)
                return STATUS_WORKER_EXITED
            payload = (json.dumps({"type": "shutdown"},
                                  separators=(",", ":")) + "\n").encode("utf-8")
            try:
                write_queue.put_nowait((None, payload))
            except queue.Full:
                self._retire_generation(timeout=self._shutdown_timeout_s)
                return STATUS_SHUTDOWN_TIMEOUT
            if not self._shutdown_event.wait(self._shutdown_timeout_s):
                self._retire_generation(timeout=self._shutdown_timeout_s)
                return STATUS_SHUTDOWN_TIMEOUT
            with self._lock:
                current = (generation == self._worker_generation
                           and self._proc is proc)
            if not current:
                return STATUS_WORKER_EXITED
            deadline = time.monotonic() + self._shutdown_timeout_s
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.01)
            else:
                self._retire_generation(timeout=self._shutdown_timeout_s)
                return STATUS_SHUTDOWN_TIMEOUT
            self._finalize_all(STATUS_CLIENT_CLOSED)
            self._retire_generation(timeout=self._shutdown_timeout_s)
            return STATUS_SHUTDOWN_OK
    def close(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
                self._running = False
                proc = self._proc
                self._finalize_all(STATUS_CLIENT_CLOSED)
            self._retire_generation(timeout=self._shutdown_timeout_s)
            if proc is not None:
                self._close_streams(proc)
    def restart(self) -> str:
        """Bounded recovery: retire the dead generation, then start a new one.

        Only a client whose worker died/timed out is restarted; an already
        running worker is reported instead of being replaced under load.
        """
        with self._lifecycle_lock:
            with self._lock:
                if self._closed:
                    return STATUS_CLIENT_CLOSED
                if self._running:
                    return STATUS_ALREADY_RUNNING
        return self.start()

    def _new_generation_locked(self) -> int:
        """Fresh writer queue + stop flag for the next child."""
        self._writer_stop = threading.Event()
        self._write_queue = queue.Queue(maxsize=2)
        self._gen_writer_stop = self._writer_stop
        self._gen_write_queue = self._write_queue
        self._worker_generation += 1
        self._current_write = None
        self._write_broken = False
        self._ready_meta = None
        self._ready_error = None
        self._gen_proc = None
        return self._worker_generation

    def _retire_generation(self, timeout: float = 2.0) -> None:
        """Stop exactly the current generation's threads/child (bounded)."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._lock:
            proc = self._gen_proc or self._proc
            write_queue = self._gen_write_queue
            writer_stop = self._gen_writer_stop
            writer = self._writer
            reader = self._reader
            stderr_reader = self._stderr_reader
            self._gen_proc = None
            self._writer = None
            self._reader = None
            self._stderr_reader = None
            self._running = False
        try:
            writer_stop.set()
        except Exception:
            pass
        # Revoke everything this generation never sent.
        while True:
            try:
                item = write_queue.get_nowait()
            except queue.Empty:
                break
            try:
                if item is not None:
                    pending, _payload = item
                    if pending is not None and pending.outcome is None:
                        with self._lock:
                            self._finish_pending_locked(
                                pending,
                                FrameOutcome(STATUS_WORKER_EXITED,
                                             pending.request.request_id))
            finally:
                try:
                    write_queue.task_done()
                except Exception:
                    pass
        if proc is not None:
            self._kill_owned(proc)
        for thread in (writer, reader, stderr_reader):
            if thread is not None and thread is not threading.current_thread():
                remaining = max(0.0, deadline - time.monotonic())
                thread.join(timeout=min(1.0, remaining))

    def _kill_process_tree(self, proc: Any) -> bool:
        """Force-kill exactly this child's whole process tree (Windows).

        Uses ``taskkill /T /F`` on the worker PID only - never on any other
        pid - so a hung worker that spawned a grandchild cannot leak it. The
        caller still owns the identity check; this helper only signals.
        """
        pid = getattr(proc, "pid", None)
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        if not isinstance(system_root, str) or not system_root:
            return False
        taskkill = os.path.join(system_root, "System32", "taskkill.exe")
        if not os.path.isfile(taskkill):
            return False
        try:
            completed = subprocess.run(
                [taskkill, "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=3.0,
                creationflags=WINDOWS_CREATE_NO_WINDOW, check=False,
                # Same allowlist as the worker itself: the tree-kill helper
                # never inherits the full host environment (no credentials).
                env=build_worker_env())
        except Exception:
            return False
        return completed.returncode == 0

    def _kill_owned(self, proc: Any, generation: int | None = None) -> bool:
        """Terminate exactly this client's child instance (never a newer one).

        Deliberately separate from ``_terminate_child`` so a late writer/watchdog
        failure can never go through an overridden/public path: the identity
        check happens here, immediately before the signal.
        """
        if proc is None:
            return False
        with self._lock:
            if self._proc is not proc:
                return False
            if generation is not None and generation != self._worker_generation:
                return False
            # Revoke readiness synchronously for this exact worker generation.
            # The stdout reader may not have observed EOF yet when a caller
            # immediately starts the next session after killing the process.
            self._running = False
        try:
            if proc.poll() is None:
                # Windows: the worker may have spawned its own children (a
                # venv redirector style tree).  Plain terminate() only hits
                # the worker and would leak the grandchildren, so reclaim the
                # whole owned tree first, then fall back to terminate/kill.
                if os.name == "nt" and not self._kill_process_tree(proc):
                    proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
        except Exception:
            pass
        with self._lock:
            code = proc.poll()
            if self._proc is proc and code is not None:
                self._worker_exit_code = code
        self._ready_event.set()
        return True

    def _terminate_child(self, proc: Any = None, generation: int | None = None) -> None:
        """Kill the current child (or the given one) without touching pipes.

        Pipe streams are only closed in ``close()`` after every thread has been
        joined: closing a buffered writer while another thread is inside
        ``write`` is undefined behaviour on Windows.
        """
        with self._lock:
            target = proc if proc is not None else self._proc
            owner_generation = self._worker_generation
            writer = self._writer
        if target is None:
            return
        if not self._kill_owned(target, generation):
            return
        if (writer is not None and writer is not threading.current_thread()
                and (generation is None or generation == owner_generation == self._worker_generation)):
            writer.join(timeout=1.0)

    def _close_streams(self, proc: Any) -> None:
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(proc, stream_name, None)
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
    def _fail_generation(self, generation: int, pending: _Pending | None,
                         status: str, *, proc: Any = None) -> bool:
        """Mark one generation broken; never touches a newer generation."""
        with self._lock:
            if generation != self._worker_generation:
                return False
            self._write_broken = True
            self._running = False
            if pending is not None and pending.outcome is None:
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(status, pending.request.request_id))
            target = proc if proc is not None else self._proc
        self._kill_owned(target, generation)
        return True
    # --- session management ----------------------------------------------

    def start_session(self, token: str, connection_generation: int) -> str:
        with self._lock:
            proc = self._proc
            if self._closed or not self._running or proc is None:
                return STATUS_NOT_RUNNING
            try:
                if proc.poll() is not None:
                    self._running = False
                    return STATUS_NOT_RUNNING
            except Exception:
                self._running = False
                return STATUS_NOT_RUNNING
            if not isinstance(token, str) or not 1 <= len(token) <= MAX_TOKEN_LEN:
                return STATUS_REQUEST_INVALID
            if any(ch not in ID_CHARSET for ch in token):
                return STATUS_REQUEST_INVALID
            if not _is_int(connection_generation) or connection_generation < 0:
                return STATUS_REQUEST_INVALID
            if self._session_token is not None:
                return STATUS_SESSION_ALREADY_ACTIVE
            self._session_token = token
            self._connection_generation = connection_generation
            self._session_epoch += 1
            self._last_sequence = -1
            return STATUS_OK

    def end_session(self, token: str) -> str:
        revoke: _Pending | None = None
        kill_owned_worker = False
        with self._lock:
            if self._session_token is None:
                return STATUS_SESSION_UNKNOWN
            if token != self._session_token:
                return STATUS_SESSION_MISMATCH
            self._session_token = None
            self._connection_generation = None
            self._session_epoch += 1
            self._last_sequence = -1
            self._finalize_pending_locked(STATUS_SESSION_ENDED, faces=None)
            # Revoke every queued payload: the writer re-checks the session
            # epoch before touching the pipe, and we drain the queue here so a
            # stale 400 KiB frame can never be written for the next session.
            self._cancel_queued_writes_locked(STATUS_SESSION_ENDED)
            # The approval fence published ``_current_write`` in the same
            # critical section that validated the session, so an approved
            # write can never hide from this check.
            with self._write_state_lock:
                current = self._current_write
                if current is not None and current.committed:
                    # Bytes may already be in the pipe: this generation is
                    # unusable for the next session.
                    self._write_broken = True
                    self._running = False
                    kill_owned_worker = True
                elif current is not None:
                    # Approved but not committed: revoke it and stay healthy.
                    current.cancelled = True
                    if current.outcome is None:
                        revoke = current
                    self._current_write = None
        if revoke is not None:
            with self._lock:
                self._finish_pending_locked(
                    revoke, FrameOutcome(STATUS_SESSION_ENDED,
                                         revoke.request.request_id))
        if kill_owned_worker:
            self._terminate_child()
        return STATUS_OK
    def _cancel_queued_writes_locked(self, status: str) -> None:
        """Drop every queued frame write for the session that just ended."""
        while True:
            try:
                item = self._write_queue.get_nowait()
            except queue.Empty:
                return
            try:
                if item is None:
                    continue
                pending, _payload = item
                if pending is not None and pending.outcome is None:
                    self._finish_pending_locked(
                        pending,
                        FrameOutcome(status, pending.request.request_id),
                    )
            finally:
                try:
                    self._write_queue.task_done()
                except Exception:
                    pass

    def _try_begin_write(self, pending: _Pending) -> bool:
        """Validate ownership and publish the write in one atomic fence.

        Setting ``write_started`` and ``_current_write`` happens inside the
        same lock scope, so ``end_session`` always sees every write that was
        approved and can revoke an uncommitted one (or kill a committed one)
        before a stale frame can cross a session boundary. The pending carries
        the worker generation captured at submit time, so a frame queued for a
        retired worker can never be approved by a newer one.
        """
        with self._lock:
            if pending.outcome is not None:
                return False
            if pending.generation != self._worker_generation:
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(STATUS_WORKER_EXITED, pending.request.request_id),
                )
                return False
            if self._session_token is None or pending.session_epoch != self._session_epoch:
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(STATUS_SESSION_ENDED, pending.request.request_id),
                )
                return False
            if self._write_broken:
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(STATUS_WORKER_EXITED, pending.request.request_id),
                )
                return False
            with self._write_state_lock:
                pending.write_started = True
                self._current_write = pending
            return True
    # --- frame submission ------------------------------------------------

    def submit_frame(
        self,
        request: FrameRequest,
        callback: Callable[[FrameOutcome], None] | None = None,
    ) -> str:
        with self._lock:
            if self._closed:
                self._safe_callback(
                    callback,
                    FrameOutcome(STATUS_CLIENT_CLOSED, request.request_id),
                )
                return STATUS_CLIENT_CLOSED
            if self._write_broken:
                # A previous pipe write was aborted mid-line; the stdin
                # stream is abandoned and the child is dead so that the
                # partial line can never be spliced into a later session.
                self._safe_callback(
                    callback,
                    FrameOutcome(STATUS_WORKER_EXITED, request.request_id),
                )
                return STATUS_WORKER_EXITED
            if not self._running or self._proc is None:
                self._safe_callback(
                    callback,
                    FrameOutcome(STATUS_NOT_RUNNING, request.request_id),
                )
                return STATUS_NOT_RUNNING
            token = self._session_token
            generation = self._connection_generation
            if token is None or generation is None:
                self._safe_callback(
                    callback,
                    FrameOutcome(STATUS_NO_ACTIVE_SESSION, request.request_id),
                )
                return STATUS_NO_ACTIVE_SESSION
            try:
                validate_frame_request_client(request)
            except FaceWorkerClientError as exc:
                status = (
                    STATUS_REQUEST_TOO_LARGE
                    if exc.code == ERROR_JPEG_TOO_LARGE
                    else STATUS_REQUEST_INVALID
                )
                self._safe_callback(
                    callback,
                    FrameOutcome(status, request.request_id, error_code=exc.code, detail=exc.detail),
                )
                return status
            if request.session_token != token or request.connection_generation != generation:
                self._safe_callback(
                    callback,
                    FrameOutcome(STATUS_SESSION_MISMATCH, request.request_id),
                )
                return STATUS_SESSION_MISMATCH
            if request.sequence <= self._last_sequence:
                self._safe_callback(
                    callback,
                    FrameOutcome(STATUS_STALE_SEQUENCE, request.request_id),
                )
                return STATUS_STALE_SEQUENCE
            now = self._now()
            age = now - float(request.captured_at)
            if age > self._max_frame_age_s or age < -self._max_future_drift_s:
                self._safe_callback(
                    callback,
                    FrameOutcome(STATUS_STALE_FRAME, request.request_id),
                )
                return STATUS_STALE_FRAME

            pending = _Pending(
                request=request,
                callback=callback,
                session_epoch=self._session_epoch,
                deadline=now + self._response_timeout_s,
                generation=self._worker_generation,
            )
            self._last_sequence = request.sequence

            if self._inflight is None:
                self._inflight = pending
                self._arm_timeout(pending)
                self._dispatch_now_locked(pending)
                return STATUS_SENT

            # latest-only: keep at most one unsent frame; drop the older one.
            if self._latest_slot is not None:
                old = self._latest_slot
                self._latest_slot = None
                if old.outcome is None:
                    self._superseded_count += 1
                    self._finish_pending_locked(
                        old, FrameOutcome(STATUS_SUPERSEDED, old.request.request_id)
                    )
            self._latest_slot = pending
            self._arm_timeout(pending)
            return STATUS_QUEUED_LATEST

    def _dispatch_now_locked(self, pending: _Pending) -> None:
        """Queue the request for the bounded writer thread of this generation.

        The state lock is NEVER held across a pipe write.  The writer thread
        owns the blocking stdin write; a stalled write is interrupted by
        killing that exact child generation.
        """
        if self._write_broken or self._writer_stop.is_set():
            self._finish_pending_locked(
                pending, FrameOutcome(STATUS_WORKER_EXITED, pending.request.request_id)
            )
            return
        try:
            payload = (
                json.dumps(
                    pending.request.as_protocol_message(),
                    ensure_ascii=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
        except Exception:
            self._finish_pending_locked(
                pending,
                FrameOutcome(
                    STATUS_REQUEST_INVALID,
                    pending.request.request_id,
                    error_code=ERROR_OWNERSHIP_MISMATCH,
                    detail="serialize failed",
                ),
            )
            return
        if len(payload) > MAX_LINE_BYTES:
            self._finish_pending_locked(
                pending, FrameOutcome(STATUS_REQUEST_TOO_LARGE, pending.request.request_id)
            )
            return
        write_queue = self._gen_write_queue
        try:
            write_queue.put_nowait((pending, payload))
        except queue.Full:
            self._finish_pending_locked(
                pending, FrameOutcome(STATUS_WORKER_EXITED, pending.request.request_id)
            )
            return
        self._arm_write_watchdog(pending, self._gen_proc, self._worker_generation)
    def _arm_write_watchdog(self, pending: _Pending, proc: Any = None,
                            generation: int | None = None) -> None:
        delay = max(0.01, self._write_timeout_s)
        gen = self._worker_generation if generation is None else generation
        target = proc if proc is not None else self._proc

        def _fire() -> None:
            revoke = False
            kill = False
            with self._lock:
                if gen != self._worker_generation:
                    return
                with self._write_state_lock:
                    current = self._current_write
                    stalled = current is pending and pending.committed
                    if current is pending and not pending.committed:
                        pending.cancelled = True
                        self._current_write = None
                        revoke = True
                if stalled:
                    kill = True
                if pending.outcome is None and (stalled or revoke):
                    self._finish_pending_locked(
                        pending,
                        FrameOutcome(STATUS_WRITE_TIMEOUT, pending.request.request_id),
                    )
            if kill:
                # The pipe write is blocked mid-line; only killing this exact
                # child can unblock it, and the generation must then be
                # discarded so the partial line never splices into a session.
                self._fail_generation(gen, None, STATUS_WRITE_TIMEOUT, proc=target)
            # A revoked (never committed) write leaves the worker healthy.

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        timer.start()
    def _writer_loop(self, proc: Any, generation: int,
                     write_queue: "queue.Queue[Any]",
                     stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                item = write_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                break
            pending, payload = item
            try:
                if pending is not None:
                    if not self._try_begin_write(pending):
                        continue
                    with self._write_state_lock:
                        if (pending.cancelled
                                or pending.generation != self._worker_generation):
                            # Revoked between approval and commit: nothing has
                            # touched the pipe, so the worker stays healthy.
                            if self._current_write is pending:
                                self._current_write = None
                            revoke = True
                        else:
                            pending.committed = True
                            revoke = False
                    if revoke:
                        with self._lock:
                            if (pending.outcome is None
                                    and generation == self._worker_generation):
                                self._finish_pending_locked(
                                    pending,
                                    FrameOutcome(STATUS_SESSION_ENDED,
                                                 pending.request.request_id))
                        continue
                    stdin = getattr(proc, "stdin", None) if proc is not None else None
                    if stdin is None or self._write_broken:
                        raise RuntimeError("stdin unavailable")
                    stdin.write(payload)
                    stdin.flush()
                else:
                    # Shutdown is the only control payload on this queue. It
                    # follows the same owner fence as frame writes, but does
                    # not create a pending frame or reuse any newer process.
                    if payload != b'{"type":"shutdown"}\n':
                        continue
                    with self._lock:
                        current = (
                            generation == self._worker_generation
                            and proc is self._proc
                            and proc is self._gen_proc
                            and stop_event is self._gen_writer_stop
                            and not stop_event.is_set()
                            and self._running
                            and not self._closed
                            and not self._write_broken
                        )
                        stdin = getattr(proc, "stdin", None) if current else None
                    if stdin is None:
                        continue
                    # ``proc`` is this writer's captured child. Even if a new
                    # generation starts immediately after the fence, this
                    # write can never be redirected to its pipe.
                    stdin.write(payload)
                    stdin.flush()
            except Exception:
                self._fail_generation(generation, pending, STATUS_WORKER_EXITED,
                                      proc=proc)
            finally:
                if pending is not None:
                    with self._write_state_lock:
                        if self._current_write is pending:
                            self._current_write = None
                try:
                    write_queue.task_done()
                except Exception:
                    pass
    def _arm_timeout(self, pending: _Pending) -> None:
        delay = max(0.0, pending.deadline - self._now())

        def _fire() -> None:
            with self._lock:
                if pending.outcome is not None:
                    return
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(STATUS_RESPONSE_TIMEOUT, pending.request.request_id),
                )
                if pending is self._inflight:
                    self._inflight = None
                    self._promote_latest_locked()
                elif pending is self._latest_slot:
                    self._latest_slot = None

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        pending.timer = timer
        timer.start()

    def _promote_latest_locked(self) -> None:
        nxt = self._latest_slot
        self._latest_slot = None
        if nxt is None or self._closed or not self._running:
            return
        if nxt.session_epoch != self._session_epoch:
            self._finish_pending_locked(
                nxt, FrameOutcome(STATUS_SESSION_ENDED, nxt.request.request_id)
            )
            return
        if nxt.outcome is not None:
            return
        self._inflight = nxt
        self._dispatch_now_locked(nxt)

    # --- waiting ---------------------------------------------------------

    def wait_outcome(self, request_id: str, timeout: float | None = None) -> FrameOutcome:
        deadline = self._now() + (self._response_timeout_s if timeout is None else timeout)
        while True:
            with self._lock:
                target: _Pending | None = None
                for pending in (self._inflight, self._latest_slot):
                    if pending is not None and pending.request.request_id == request_id:
                        target = pending
                        break
                if target is not None:
                    event = target.event
                    outcome = target.outcome
                else:
                    event = None
                    outcome = self._retired_outcomes.get(request_id)
            if outcome is not None:
                return outcome
            if event is None:
                return FrameOutcome(STATUS_SESSION_ENDED, request_id)
            remaining = deadline - self._now()
            if remaining <= 0:
                return FrameOutcome(STATUS_RESPONSE_TIMEOUT, request_id)
            event.wait(min(remaining, 0.05))

    def pump(self) -> None:
        """Finalize timed-out pendings (host service loop helper)."""
        now = self._now()
        with self._lock:
            for pending in (self._inflight, self._latest_slot):
                if pending is not None and pending.outcome is None and now >= pending.deadline:
                    self._finish_pending_locked(
                        pending,
                        FrameOutcome(STATUS_RESPONSE_TIMEOUT, pending.request.request_id),
                    )
            if self._inflight is not None and self._inflight.outcome is not None:
                self._inflight = None
                self._promote_latest_locked()

    # --- reader threads --------------------------------------------------

    def _reader_loop(self, proc: Any, generation: int) -> None:
        stream: BinaryIO | None = proc.stdout if proc is not None else None
        if stream is None:
            return
        while True:
            try:
                raw = stream.readline(MAX_LINE_BYTES + 2)
            except Exception:
                break
            if not raw:
                break
            if not raw.endswith(b"\n") and len(raw) > MAX_LINE_BYTES:
                with self._lock:
                    if generation == self._worker_generation:
                        self._protocol_errors += 1
                break
            text = raw.strip()
            if not text:
                continue
            try:
                message = json.loads(text.decode("utf-8"))
            except Exception:
                with self._lock:
                    if generation == self._worker_generation:
                        self._protocol_errors += 1
                continue
            self._dispatch_message(message, generation)
        with self._lock:
            if generation != self._worker_generation:
                # A retired generation's reader must not close the new worker.
                return
            self._running = False
            code = proc.poll()
            if code is not None:
                self._worker_exit_code = code
            if self._ready_meta is None and self._ready_error is None:
                self._ready_error = "worker_exited"
        self._ready_event.set()
        self._finalize_all(STATUS_WORKER_EXITED)
    def _stderr_loop(self, proc: Any, generation: int) -> None:
        stream: BinaryIO | None = proc.stderr if proc is not None else None
        if stream is None:
            return
        while True:
            try:
                chunk = stream.read(1024)
            except Exception:
                break
            if not chunk:
                break
            with self._lock:
                if generation != self._worker_generation:
                    return
                self._stderr_tail.append(chunk)
                self._stderr_bytes += len(chunk)
                while self._stderr_tail and self._stderr_bytes > DEFAULT_STDERR_CAPTURE:
                    dropped = self._stderr_tail.popleft()
                    self._stderr_bytes -= len(dropped)
    def _dispatch_message(self, message: Any, generation: int | None = None) -> None:
        if not isinstance(message, dict):
            with self._lock:
                if generation is None or generation == self._worker_generation:
                    self._protocol_errors += 1
            return
        with self._lock:
            if generation is not None and generation != self._worker_generation:
                # A retired worker's late result can never finish a newer
                # session's request.
                self._stale_results_dropped += 1
                return
        typ = message.get("type")
        if typ == "ready":
            with self._lock:
                if generation is not None and generation != self._worker_generation:
                    return
                if self._ready_meta is None:
                    self._ready_meta = dict(message)
            self._ready_event.set()
            return
        if typ == "shutdown_ack":
            self._shutdown_event.set()
            return
        if typ not in ("result", "error"):
            with self._lock:
                self._protocol_errors += 1
            return

        request_id = message.get("request_id")
        if not isinstance(request_id, str):
            with self._lock:
                self._protocol_errors += 1
            return
        with self._lock:
            pending = None
            if self._inflight is not None and self._inflight.request.request_id == request_id:
                pending = self._inflight
            elif self._latest_slot is not None and self._latest_slot.request.request_id == request_id:
                pending = self._latest_slot
            if pending is None or pending.outcome is not None:
                self._stale_results_dropped += 1
                return
            if pending.session_epoch != self._session_epoch:
                self._stale_results_dropped += 1
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(STATUS_STALE_RESULT_DROPPED, request_id),
                )
                return
            request = pending.request
            # Ownership echo must match the request and the live session.
            echoed = echo_ownership(message)
            if (
                echoed.get("session_token") != request.session_token
                or echoed.get("connection_generation") != request.connection_generation
                or echoed.get("sequence") != request.sequence
                or echoed.get("captured_at") != request.captured_at
            ):
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(
                        STATUS_WORKER_ERROR,
                        request_id,
                        session_token=request.session_token,
                        connection_generation=request.connection_generation,
                        sequence=request.sequence,
                        captured_at=request.captured_at,
                        error_code=ERROR_OWNERSHIP_MISMATCH,
                        detail="result ownership echo mismatch",
                    ),
                )
                return
            if (
                request.session_token != self._session_token
                or request.connection_generation != self._connection_generation
            ):
                self._stale_results_dropped += 1
                self._finish_pending_locked(
                    pending, FrameOutcome(STATUS_STALE_RESULT_DROPPED, request_id)
                )
                return

            if typ == "result":
                faces = _parse_faces(message.get("faces"))
                if faces is None:
                    self._finish_pending_locked(
                        pending,
                        FrameOutcome(
                            STATUS_PROTOCOL_ERROR,
                            request_id,
                            session_token=request.session_token,
                            connection_generation=request.connection_generation,
                            sequence=request.sequence,
                            captured_at=request.captured_at,
                            error_code=ERROR_OWNERSHIP_MISMATCH,
                            detail="faces payload invalid",
                        ),
                    )
                    return
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(
                        STATUS_OK,
                        request_id,
                        session_token=request.session_token,
                        connection_generation=request.connection_generation,
                        sequence=request.sequence,
                        captured_at=request.captured_at,
                        faces=faces,
                    ),
                )
            else:
                code = message.get("code")
                detail = message.get("detail")
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(
                        STATUS_WORKER_ERROR,
                        request_id,
                        session_token=request.session_token,
                        connection_generation=request.connection_generation,
                        sequence=request.sequence,
                        captured_at=request.captured_at,
                        error_code=code if isinstance(code, str) else STATUS_PROTOCOL_ERROR,
                        detail=detail if isinstance(detail, str) else None,
                    ),
                )
            if self._inflight is not None and self._inflight.outcome is not None:
                self._inflight = None
                self._promote_latest_locked()

    # --- pending bookkeeping ---------------------------------------------

    _retired_outcomes: dict[str, FrameOutcome]

    def _finish_pending_locked(self, pending: _Pending, outcome: FrameOutcome) -> None:
        if not pending.complete(outcome):
            return
        self._retired_outcomes[pending.request.request_id] = outcome
        while len(self._retired_outcomes) > 256:
            self._retired_outcomes.pop(next(iter(self._retired_outcomes)))
        # Callbacks are invoked inline under the re-entrant lock so that
        # outcomes are delivered exactly once and synchronously with the
        # state transition.  Callbacks must stay short and may re-enter the
        # client (the lock is re-entrant).
        self._safe_callback(pending.callback, outcome)

    def _finalize_pending_locked(self, status: str, *, faces: tuple[FaceRecord, ...] | None) -> None:
        for holder_name in ("_inflight", "_latest_slot"):
            pending = getattr(self, holder_name)
            if pending is None:
                continue
            setattr(self, holder_name, None)
            if pending.outcome is None:
                self._finish_pending_locked(
                    pending,
                    FrameOutcome(
                        status,
                        pending.request.request_id,
                        session_token=pending.request.session_token,
                        connection_generation=pending.request.connection_generation,
                        sequence=pending.request.sequence,
                        captured_at=pending.request.captured_at,
                        faces=faces,
                    ),
                )

    def _finalize_all(self, status: str) -> None:
        with self._lock:
            self._finalize_pending_locked(status, faces=None)

    @staticmethod
    def _safe_callback(
        callback: Callable[[FrameOutcome], None] | None, outcome: FrameOutcome
    ) -> None:
        if callback is None:
            return
        try:
            callback(outcome)
        except Exception:
            pass

    # --- diagnostics -----------------------------------------------------

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def ready_meta(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._ready_meta) if self._ready_meta else None

    def active_session(self) -> tuple[str | None, int | None]:
        with self._lock:
            return self._session_token, self._connection_generation

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            return {
                "protocol_version": PROTOCOL_VERSION,
                "running": self._running,
                "closed": self._closed,
                "protocol_errors": self._protocol_errors,
                "stale_results_dropped": self._stale_results_dropped,
                "superseded": self._superseded_count,
                "worker_exit_code": self._worker_exit_code,
                "inflight": self._inflight is not None,
                "latest_slot": self._latest_slot is not None,
                "session_epoch": self._session_epoch,
                "stderr_bytes": self._stderr_bytes,
                "write_broken": self._write_broken,
                "worker_generation": self._worker_generation,
                "write_committed": bool(self._current_write is not None
                                        and self._current_write.committed),
            }
