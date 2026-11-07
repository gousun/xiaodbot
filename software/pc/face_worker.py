"""Local face detection/recognition worker (production module).

Runs inside the isolated InsightFace runtime (Python 3.12 venv with
insightface 2.1 / onnxruntime / opencv / numpy).  The host process talks
to this worker over stdin/stdout with a bounded JSON-lines protocol.

Design constraints (from TASK.md / ROOT_SPEC.md):

* Startup takes the model root as an explicit CLI argument (Python list
  argv, no shell).  Fixed ``CPUExecutionProvider``, ONNX Runtime
  intra-op 2 / inter-op 1 threads, detector input 640x640.
* Only ``detection`` and ``recognition`` modules of ``buffalo_m``.
* Strict local model check before init (existence + byte size + sha256),
  no download path, ONNX Runtime telemetry disabled.
* stdout carries protocol lines only.  Stray library prints are diverted
  away from the protocol stream.  No images, embeddings or names are
  ever written to logs/stderr.
* Frame requests carry ownership fields (request_id, session_token,
  connection_generation, sequence, captured_at) plus base64 JPEG.  Every
  field is strictly validated (length/type/finite/VGA/JPEG).  Results
  echo the ownership fields back.  Errors use fixed codes.
* The worker never names identities and never persists images.
* Importing this module has no thread or model-loading side effects.

Protocol (protocol_version 1, one JSON object per UTF-8 line):

  host -> worker   {"type": "frame", "request_id", "session_token",
                    "connection_generation", "sequence", "captured_at",
                    "jpeg_b64"}
  host -> worker   {"type": "shutdown"}
  worker -> host   {"type": "ready", ...}
  worker -> host   {"type": "result", <echoed ownership>, "faces": [...]}
  worker -> host   {"type": "error", "code", <echoed ownership if any>,
                    "detail"}
  worker -> host   {"type": "shutdown_ack"}
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import sys
import time
from typing import Any, BinaryIO

PROTOCOL_VERSION = 1
MODEL_ID = "buffalo_m@w600k_r50"
EMBEDDING_DIM = 512
DET_SIZE = (640, 640)
INTRA_OP_THREADS = 2
INTER_OP_THREADS = 1
FRAME_WIDTH = 640
FRAME_HEIGHT = 480

MAX_REQUEST_ID_LEN = 80
MAX_TOKEN_LEN = 80
MAX_DETAIL_LEN = 200
MAX_JPEG_BYTES = 512 * 1024
MAX_LINE_BYTES = 1 * 1024 * 1024
MAX_FACES = 16
MAX_BOUNDING_BOX_PIXELS = FRAME_WIDTH * FRAME_HEIGHT

OWNERSHIP_FIELDS = (
    "request_id",
    "session_token",
    "connection_generation",
    "sequence",
    "captured_at",
)

# Fixed protocol error codes.  Never invent ad-hoc codes at runtime.
ERROR_INVALID_JSON = "invalid_json"
ERROR_UNKNOWN_TYPE = "unknown_type"
ERROR_INVALID_REQUEST = "invalid_request"
ERROR_INVALID_REQUEST_ID = "invalid_request_id"
ERROR_INVALID_SESSION_TOKEN = "invalid_session_token"
ERROR_INVALID_CONNECTION_GENERATION = "invalid_connection_generation"
ERROR_INVALID_SEQUENCE = "invalid_sequence"
ERROR_INVALID_CAPTURED_AT = "invalid_captured_at"
ERROR_JPEG_MISSING = "jpeg_missing"
ERROR_JPEG_TOO_LARGE = "jpeg_too_large"
ERROR_JPEG_DECODE_FAILED = "jpeg_decode_failed"
ERROR_FRAME_SIZE_INVALID = "frame_size_invalid"
ERROR_INFERENCE_FAILED = "inference_failed"
ERROR_INTERNAL = "internal_error"

# Fixed startup error codes.
ERROR_MODEL_FILES_MISSING = "model_files_missing"
ERROR_MODEL_HASH_MISMATCH = "model_hash_mismatch"
ERROR_MODEL_INIT_FAILED = "model_init_failed"
ERROR_PROVIDER_INVALID = "provider_invalid"

ID_CHARSET = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")

# Files actually consumed by detection + recognition of buffalo_m.
REQUIRED_MODEL_FILES: dict[str, dict[str, Any]] = {
    "det_2.5g.onnx": {
        "bytes": 3292009,
        "sha256": "041f73f47371333d1d17a6fee6c8ab4e6aecabefe398ff32cca4e2d5eaee0af9",
    },
    "w600k_r50.onnx": {
        "bytes": 174383860,
        "sha256": "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43",
    },
}

# Blur score = min(1, laplacian_variance / BLUR_VARIANCE_SCALE).  The scale
# is a fixed engineering constant, NOT a calibrated perceptual threshold.
BLUR_VARIANCE_SCALE = 500.0

# Worker-side clock sanity: captured_at must not be far in the future.
MAX_CAPTURED_AT_FUTURE_S = 60.0


class ProtocolError(Exception):
    """Raised by validation helpers with a fixed error code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail[:MAX_DETAIL_LEN]


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _validate_id_string(value: Any, field: str, max_len: int, code: str) -> str:
    if not isinstance(value, str):
        raise ProtocolError(code, f"{field} must be a string")
    if not 1 <= len(value) <= max_len:
        raise ProtocolError(code, f"{field} length out of range")
    if any(ch not in ID_CHARSET for ch in value):
        raise ProtocolError(code, f"{field} contains forbidden characters")
    return value


def validate_frame_request(message: Any) -> dict[str, Any]:
    """Validate a decoded frame request.  Raises ProtocolError on failure.

    Returns a normalized dict with ownership fields and raw JPEG bytes.
    """
    if not isinstance(message, dict):
        raise ProtocolError(ERROR_INVALID_REQUEST, "message must be an object")
    if message.get("type") != "frame":
        raise ProtocolError(ERROR_INVALID_REQUEST, "type must be frame")
    request_id = _validate_id_string(
        message.get("request_id"), "request_id", MAX_REQUEST_ID_LEN, ERROR_INVALID_REQUEST_ID
    )
    session_token = _validate_id_string(
        message.get("session_token"), "session_token", MAX_TOKEN_LEN, ERROR_INVALID_SESSION_TOKEN
    )
    connection_generation = message.get("connection_generation")
    if not _is_int(connection_generation) or connection_generation < 0:
        raise ProtocolError(
            ERROR_INVALID_CONNECTION_GENERATION,
            "connection_generation must be a non-negative integer",
        )
    sequence = message.get("sequence")
    if not _is_int(sequence) or sequence < 0:
        raise ProtocolError(ERROR_INVALID_SEQUENCE, "sequence must be a non-negative integer")
    captured_at = message.get("captured_at")
    if not _is_finite_number(captured_at):
        raise ProtocolError(ERROR_INVALID_CAPTURED_AT, "captured_at must be finite numeric")
    captured_at = float(captured_at)
    if captured_at <= 0.0:
        raise ProtocolError(ERROR_INVALID_CAPTURED_AT, "captured_at must be positive")
    now = time.time()
    if captured_at - now > MAX_CAPTURED_AT_FUTURE_S:
        raise ProtocolError(ERROR_INVALID_CAPTURED_AT, "captured_at too far in the future")

    if "jpeg_b64" not in message:
        raise ProtocolError(ERROR_JPEG_MISSING, "jpeg_b64 is required")
    jpeg_b64 = message["jpeg_b64"]
    if not isinstance(jpeg_b64, str):
        raise ProtocolError(ERROR_INVALID_REQUEST, "jpeg_b64 must be a string")
    # 4 base64 chars per 3 raw bytes; reject before allocating.
    max_b64 = ((MAX_JPEG_BYTES + 2) // 3) * 4 + 4
    if len(jpeg_b64) > max_b64:
        raise ProtocolError(ERROR_JPEG_TOO_LARGE, "jpeg_b64 exceeds size limit")
    try:
        jpeg_bytes = base64.b64decode(jpeg_b64, validate=True)
    except (binascii.Error, ValueError):
        raise ProtocolError(ERROR_JPEG_DECODE_FAILED, "jpeg_b64 is not valid base64") from None
    if not jpeg_bytes:
        raise ProtocolError(ERROR_JPEG_MISSING, "jpeg payload is empty")
    if len(jpeg_bytes) > MAX_JPEG_BYTES:
        raise ProtocolError(ERROR_JPEG_TOO_LARGE, "jpeg payload exceeds size limit")
    if not (jpeg_bytes.startswith(b"\xff\xd8\xff") and jpeg_bytes.endswith(b"\xff\xd9")):
        raise ProtocolError(ERROR_JPEG_DECODE_FAILED, "payload is not a JPEG stream")
    return {
        "request_id": request_id,
        "session_token": session_token,
        "connection_generation": int(connection_generation),
        "sequence": int(sequence),
        "captured_at": captured_at,
        "jpeg_bytes": jpeg_bytes,
    }


def echo_ownership(source: dict[str, Any]) -> dict[str, Any]:
    """Echo raw ownership fields from a validated request or raw message."""
    out: dict[str, Any] = {}
    if "request_id" in source:
        out["request_id"] = source["request_id"]
    if "session_token" in source:
        out["session_token"] = source["session_token"]
    if "connection_generation" in source:
        out["connection_generation"] = source["connection_generation"]
    if "sequence" in source:
        out["sequence"] = source["sequence"]
    if "captured_at" in source:
        out["captured_at"] = source["captured_at"]
    return out


def make_error(code: str, source: dict[str, Any] | None = None, detail: str = "") -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "error", "code": code, "detail": detail[:MAX_DETAIL_LEN]}
    if source:
        payload.update(echo_ownership(source))
    return payload


def estimate_pose(kps: list[list[float]]) -> dict[str, float]:
    """Geometric pose estimate from 5 keypoints (roll/pitch/yaw degrees).

    These are uncalibrated engineering estimates derived from eye/nose/mouth
    geometry.  They are quality signals, not metrology.
    """
    (lex, ley), (rex, rey), (nex, ney), (lmx, lmy), (rmx, rmy) = kps
    dx, dy = rex - lex, rey - ley
    roll = math.degrees(math.atan2(dy, dx))
    interocular = math.hypot(dx, dy) or 1.0
    eye_mid_x = (lex + rex) / 2.0
    eye_mid_y = (ley + rey) / 2.0
    mouth_mid_y = (lmy + rmy) / 2.0
    # Nose lateral offset relative to the eye line -> yaw estimate.
    yaw = math.degrees(math.atan2(nex - eye_mid_x, interocular * 0.5)) * 2.0
    # Nose vertical position between eye line and mouth line -> pitch estimate.
    span = (mouth_mid_y - eye_mid_y) or 1.0
    ratio = (ney - eye_mid_y) / span
    pitch = (0.5 - ratio) * 90.0
    return {
        "roll": round(max(-90.0, min(90.0, roll)), 3),
        "pitch": round(max(-90.0, min(90.0, pitch)), 3),
        "yaw": round(max(-90.0, min(90.0, yaw)), 3),
    }


def face_region_blur_score(image, bbox, cv2):
    """Measure only the detected face; background texture is not face quality."""
    height, width = image.shape[:2]
    x1,y1,x2,y2 = bbox
    left,top=max(0,int(math.ceil(x1))),max(0,int(math.ceil(y1)))
    right,bottom=min(width,int(math.floor(x2))),min(height,int(math.floor(y2)))
    if right-left < 32 or bottom-top < 32:
        return 0.0
    crop=image[top:bottom,left:right]
    gray=cv2.cvtColor(crop,cv2.COLOR_BGR2GRAY)
    variance=float(cv2.Laplacian(gray,cv2.CV_64F).var())
    return max(0.0,min(1.0,variance/BLUR_VARIANCE_SCALE)) if math.isfinite(variance) else 0.0


class FaceEngine:
    """Lazy InsightFace wrapper.  Constructing it loads the models."""

    def __init__(self, model_root: str, *, verify_hash: bool = True) -> None:
        self.model_root = model_root
        self.verify_hash = verify_hash
        self._app = None
        self._cv2 = None
        self._np = None

    def load(self) -> dict[str, Any]:
        """Strict local model check + model init.  Returns ready metadata."""
        import os
        from pathlib import Path

        root = Path(self.model_root)
        missing = [name for name in REQUIRED_MODEL_FILES if not (root / name).is_file()]
        if missing:
            raise ProtocolError(ERROR_MODEL_FILES_MISSING, "missing:" + ",".join(sorted(missing)))
        if self.verify_hash:
            for name, meta in REQUIRED_MODEL_FILES.items():
                path = root / name
                if path.stat().st_size != meta["bytes"]:
                    raise ProtocolError(ERROR_MODEL_HASH_MISMATCH, f"size mismatch:{name}")
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1 << 20), b""):
                        digest.update(block)
                if digest.hexdigest() != meta["sha256"]:
                    raise ProtocolError(ERROR_MODEL_HASH_MISMATCH, f"sha256 mismatch:{name}")

        os.environ.setdefault("OMP_NUM_THREADS", str(INTRA_OP_THREADS))
        os.environ.setdefault("OPENBLAS_NUM_THREADS", str(INTRA_OP_THREADS))
        os.environ.setdefault("MKL_NUM_THREADS", str(INTRA_OP_THREADS))
        os.environ.setdefault("NUMEXPR_NUM_THREADS", str(INTRA_OP_THREADS))

        try:
            import urllib.request

            import cv2
            import insightface.app.face_analysis as face_analysis_module
            import numpy as np
            import onnxruntime as ort
            import requests
            from insightface.app import FaceAnalysis
        except Exception as exc:  # pragma: no cover - depends on runtime
            raise ProtocolError(ERROR_MODEL_INIT_FAILED, f"import failed:{type(exc).__name__}") from exc

        if hasattr(ort, "disable_telemetry_events"):
            ort.disable_telemetry_events()

        def local_only(sub_dir: str, name: str, root: str = "~/.insightface") -> str:
            from pathlib import Path as _Path

            # Strictly local: the directory was verified against the
            # manifest above; never resolve a download layout or fetch.
            verified = _Path(self.model_root).resolve()
            if not verified.is_dir():
                raise FileNotFoundError("local_model_directory_missing")
            if (verified / "det_2.5g.onnx").is_file() and (verified / "w600k_r50.onnx").is_file():
                return str(verified)
            requested = (_Path(root).expanduser() / sub_dir / name).resolve()
            if not requested.is_dir():
                raise FileNotFoundError("local_model_directory_missing")
            return str(requested)

        face_analysis_module.ensure_available = local_only

        def block_network(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("network_disabled")

        requests.sessions.Session.request = block_network
        requests.request = block_network
        urllib.request.urlopen = block_network
        urllib.request.urlretrieve = block_network
        cv2.setNumThreads(INTRA_OP_THREADS)

        try:
            options = ort.SessionOptions()
            options.intra_op_num_threads = INTRA_OP_THREADS
            options.inter_op_num_threads = INTER_OP_THREADS
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            app = FaceAnalysis(
                name="buffalo_m",
                root=self.model_root,
                allowed_modules=["detection", "recognition"],
                providers=["CPUExecutionProvider"],
                sess_options=options,
                download=False,
            )
            app.prepare(ctx_id=-1, det_size=DET_SIZE)
            det_providers = list(app.models["detection"].session.get_providers())
            rec_providers = list(app.models["recognition"].session.get_providers())
            if det_providers != ["CPUExecutionProvider"] or rec_providers != ["CPUExecutionProvider"]:
                raise ProtocolError(
                    ERROR_PROVIDER_INVALID,
                    f"det={det_providers} rec={rec_providers}",
                )
        except ProtocolError:
            raise
        except Exception as exc:
            raise ProtocolError(ERROR_MODEL_INIT_FAILED, f"init failed:{type(exc).__name__}") from exc

        self._app = app
        self._cv2 = cv2
        self._np = np
        return {
            "protocol_version": PROTOCOL_VERSION,
            "model_id": MODEL_ID,
            "embedding_dim": EMBEDDING_DIM,
            "det_size": list(DET_SIZE),
            "providers": ["CPUExecutionProvider"],
            "provider_verification": {"detection": det_providers, "recognition": rec_providers},
            "intra_op_threads": INTRA_OP_THREADS,
            "inter_op_threads": INTER_OP_THREADS,
        }

    def infer(self, jpeg_bytes: bytes) -> list[dict[str, Any]]:
        """Decode JPEG and run detection + recognition.  Never persists data."""
        if self._app is None or self._cv2 is None or self._np is None:
            raise ProtocolError(ERROR_INTERNAL, "engine not loaded")
        cv2 = self._cv2
        np = self._np
        try:
            buffer = np.frombuffer(jpeg_bytes, dtype=np.uint8)
            image = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
        except Exception:
            raise ProtocolError(ERROR_JPEG_DECODE_FAILED, "cv2 decode raised") from None
        if image is None:
            raise ProtocolError(ERROR_JPEG_DECODE_FAILED, "cv2 returned no image")
        height, width = int(image.shape[0]), int(image.shape[1])
        if (width, height) != (FRAME_WIDTH, FRAME_HEIGHT):
            raise ProtocolError(
                ERROR_FRAME_SIZE_INVALID,
                f"got {width}x{height} expected {FRAME_WIDTH}x{FRAME_HEIGHT}",
            )
        try:
            faces = self._app.get(image)
        except Exception as exc:
            raise ProtocolError(ERROR_INFERENCE_FAILED, type(exc).__name__) from exc

        results: list[dict[str, Any]] = []
        ranked = sorted(faces, key=lambda f: float(getattr(f, "det_score", 0.0)), reverse=True)
        for face in ranked[:MAX_FACES]:
            bbox = [float(v) for v in face.bbox.tolist()]
            if len(bbox) != 4 or any(not math.isfinite(v) for v in bbox):
                continue
            x1, y1, x2, y2 = bbox
            if x2 <= x1 or y2 <= y1:
                continue
            if (x2 - x1) * (y2 - y1) > MAX_BOUNDING_BOX_PIXELS * 4:
                continue
            blur_score = face_region_blur_score(image, bbox, cv2)
            kps_array = getattr(face, "kps", None)
            if kps_array is None:
                continue
            kps = [[float(px), float(py)] for px, py in kps_array.tolist()]
            if len(kps) != 5 or any(not (math.isfinite(px) and math.isfinite(py)) for px, py in kps):
                continue
            embedding = getattr(face, "normed_embedding", None)
            if embedding is None:
                embedding = getattr(face, "embedding", None)
            if embedding is None:
                continue
            vector = np.asarray(embedding, dtype=np.float64).reshape(-1)
            if vector.shape[0] != EMBEDDING_DIM:
                continue
            if not bool(np.isfinite(vector).all()):
                continue
            norm = float(np.linalg.norm(vector))
            if norm <= 1e-9:
                continue
            unit = vector / norm
            det_score = float(getattr(face, "det_score", 0.0))
            if not math.isfinite(det_score):
                det_score = 0.0
            results.append(
                {
                    "bbox": [round(v, 2) for v in bbox],
                    "landmarks": [[round(px, 2), round(py, 2)] for px, py in kps],
                    "embedding": [round(float(v), 6) for v in unit.tolist()],
                    "det_score": round(max(0.0, min(1.0, det_score)), 4),
                    "blur_score": round(blur_score, 4),
                    "pose": estimate_pose(kps),
                }
            )
        return results


class _AbsorbingStream:
    """Swallows stray writes so library prints cannot pollute the protocol."""

    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback

    def write(self, data: Any) -> int:
        try:
            self._fallback.write(data)
        except Exception:
            pass
        return len(data) if isinstance(data, (str, bytes)) else 0

    def flush(self) -> None:
        try:
            self._fallback.flush()
        except Exception:
            pass

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def isatty(self) -> bool:
        return False


def write_message(stream: BinaryIO, message: dict[str, Any]) -> None:
    line = json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    if len(data) > MAX_LINE_BYTES:
        # Defensive: shrink detail rather than emit an oversize protocol line.
        message = dict(message)
        message["detail"] = "response too large"
        message.pop("faces", None)
        data = (json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
    stream.write(data)
    stream.flush()


def run_worker(
    model_root: str,
    *,
    verify_hash: bool = True,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    stderr: BinaryIO | None = None,
    engine: Any | None = None,
) -> int:
    """Main protocol loop.  ``engine`` is injectable for protocol tests."""
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    real_stdout = stdout if stdout is not None else sys.stdout.buffer
    err_stream = stderr if stderr is not None else sys.stderr.buffer

    def err_note(text: str) -> None:
        try:
            err_stream.write((text[:MAX_DETAIL_LEN] + "\n").encode("utf-8", "replace"))
            err_stream.flush()
        except Exception:
            pass

    # After this point any library print goes to stderr, never to protocol.
    sys.stdout = _AbsorbingStream(sys.stderr)  # type: ignore[assignment]

    active_engine = engine
    if active_engine is None:
        active_engine = FaceEngine(model_root, verify_hash=verify_hash)
        try:
            ready_meta = active_engine.load()
        except ProtocolError as exc:
            write_message(real_stdout, make_error(exc.code, None, exc.detail))
            err_note(f"startup_failed:{exc.code}")
            return 2
        except Exception as exc:  # pragma: no cover - defensive
            write_message(real_stdout, make_error(ERROR_MODEL_INIT_FAILED, None, type(exc).__name__))
            err_note("startup_failed:internal")
            return 2
    else:
        ready_meta = getattr(active_engine, "ready_meta", None) or {
            "protocol_version": PROTOCOL_VERSION,
            "model_id": MODEL_ID,
            "embedding_dim": EMBEDDING_DIM,
            "det_size": list(DET_SIZE),
            "providers": ["CPUExecutionProvider"],
            "intra_op_threads": INTRA_OP_THREADS,
            "inter_op_threads": INTER_OP_THREADS,
        }
    write_message(real_stdout, {"type": "ready", **ready_meta})

    while True:
        try:
            raw = in_stream.readline(MAX_LINE_BYTES + 2)
        except Exception:
            err_note("stdin_read_failed")
            return 3
        if not raw:
            return 0
        if len(raw) > MAX_LINE_BYTES:
            write_message(real_stdout, make_error(ERROR_INVALID_REQUEST, None, "line too long"))
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            write_message(real_stdout, make_error(ERROR_INVALID_JSON, None, "utf-8 decode failed"))
            continue
        text = text.strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            write_message(real_stdout, make_error(ERROR_INVALID_JSON, None, "json decode failed"))
            continue

        if isinstance(message, dict) and message.get("type") == "shutdown":
            write_message(real_stdout, {"type": "shutdown_ack"})
            return 0

        try:
            if not isinstance(message, dict) or message.get("type") != "frame":
                raise ProtocolError(ERROR_UNKNOWN_TYPE, "expected frame or shutdown")
            request = validate_frame_request(message)
            faces = active_engine.infer(request["jpeg_bytes"])
            write_message(
                real_stdout,
                {
                    "type": "result",
                    **echo_ownership(request),
                    "faces": faces,
                },
            )
        except ProtocolError as exc:
            source = message if isinstance(message, dict) else None
            write_message(real_stdout, make_error(exc.code, source, exc.detail))
            err_note(f"protocol_error:{exc.code}")
        except Exception as exc:  # pragma: no cover - defensive
            source = message if isinstance(message, dict) else None
            write_message(real_stdout, make_error(ERROR_INTERNAL, source, type(exc).__name__))
            err_note(f"internal_error:{type(exc).__name__}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local face worker (JSON-lines over stdio).")
    parser.add_argument("--model-root", required=True, help="Path to the local buffalo_m model directory")
    parser.add_argument(
        "--skip-hash",
        action="store_true",
        help="Skip sha256 verification (development only; production default verifies)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return run_worker(args.model_root, verify_hash=not args.skip_hash)


if __name__ == "__main__":
    raise SystemExit(main())
