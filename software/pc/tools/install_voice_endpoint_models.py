#!/usr/bin/env python3
"""Download the fixed local endpoint models and verify their SHA-256 digests."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import urllib.request

DEST = Path.home() / ".cache" / "spheribot" / "voice-endpointing"
FILES = [
    {
        "name": "silero_vad_16k_op15.onnx",
        "url": "https://raw.githubusercontent.com/snakers4/silero-vad/bfdc0193023f121ea5b3cc7b176dbed570a68a59/src/silero_vad/data/silero_vad_16k_op15.onnx",
        "sha256": "7ed98ddbad84ccac4cd0aeb3099049280713df825c610a8ed34543318f1b2c49",
        "size_bytes": 1289603,
        "license": "MIT",
        "license_url": "https://github.com/snakers4/silero-vad/blob/master/LICENSE",
    },
    {
        "name": "smart-turn-v3.2-cpu.onnx",
        "url": "https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/f766f81d3cfdf7737ac64aad813d91bbfd56bf93/smart-turn-v3.2-cpu.onnx",
        "sha256": "2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f",
        "size_bytes": 8679182,
        "license": "BSD-2-Clause",
        "license_url": "https://github.com/pipecat-ai/smart-turn/blob/main/LICENSE",
    },
]


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def main() -> int:
    DEST.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(DEST, 0o700)
    manifest = {"format": 1, "models": []}
    for item in FILES:
        target = DEST / item["name"]
        if not target.exists() or target.stat().st_size != item["size_bytes"] or digest(target) != item["sha256"]:
            fd, temp_name = tempfile.mkstemp(prefix=".download-", dir=DEST)
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                request = urllib.request.Request(item["url"], headers={"User-Agent": "spheribot-model-installer/1"})
                with os.fdopen(fd, "wb") as out, opener.open(request, timeout=90) as response:
                    declared = response.headers.get("Content-Length")
                    if declared is not None and int(declared) != item["size_bytes"]:
                        raise RuntimeError(f"unexpected content length for {item['name']}")
                    written = 0
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > item["size_bytes"]:
                            raise RuntimeError(f"download exceeded expected size: {item['name']}")
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                temp = Path(temp_name)
                if written != item["size_bytes"] or digest(temp) != item["sha256"]:
                    raise RuntimeError(f"download verification failed: {item['name']}")
                os.chmod(temp, 0o600)
                os.replace(temp, target)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
        row = dict(item)
        row.pop("url")
        manifest["models"].append(row)
        print(f"verified {item['name']}: {item['size_bytes']} bytes sha256={item['sha256']}")
    manifest_path = DEST / "manifest.json"
    manifest_tmp = DEST / ".manifest.tmp"
    manifest_tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    os.chmod(manifest_tmp, 0o600)
    os.replace(manifest_tmp, manifest_path)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        from voice_endpointing import EndpointDetector
        detector = EndpointDetector()
        state = detector.status()
        detector.close()
    except Exception as exc:
        raise RuntimeError("models downloaded, but ONNX runtime load/prewarm failed; install requirements-voice-endpointing.txt first") from exc
    if not state.get("ready") or not state.get("vad_ready") or not state.get("smart_turn_ready"):
        raise RuntimeError("models downloaded but local ONNX readiness check failed")
    print("Silero VAD and Smart Turn loaded and CPU-warmed successfully.")
    print("Model files are cached locally; runtime does not download or use network access.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
