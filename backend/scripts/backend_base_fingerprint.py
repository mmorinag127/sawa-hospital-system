from __future__ import annotations

import hashlib
import sys
from pathlib import Path


BASE_INPUTS = (
    "Dockerfile.base",
    "scripts/onnx_ocr/build-requirements.txt",
    "scripts/onnx_ocr/build.py",
    "scripts/onnx_ocr/core.py",
    "scripts/onnx_ocr/export_models.py",
    "scripts/onnx_ocr/fuse.py",
    "scripts/onnx_ocr/generate.py",
    "scripts/onnx_ocr/hospital_export.py",
    "scripts/onnx_ocr/native_adapter.py",
    "scripts/onnx_ocr/pins.json",
    "scripts/onnx_ocr/split.py",
    "scripts/onnx_ocr/verify.py",

    "requirements.txt",
    "src/data/ocr_models/hakodate_empty_sequence_v1/adapter.safetensors",
    "src/data/ocr_models/hakodate_empty_sequence_v1/provenance.json",
    "scripts/check_no_gpu_packages.py",

)


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    root = root.resolve()
    digest = hashlib.sha256()
    missing: list[str] = []
    for relative in BASE_INPUTS:
        path = root / relative
        if not path.is_file():
            missing.append(relative)
            continue
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    if missing:
        print(f"missing backend base fingerprint inputs: {', '.join(missing)}", file=sys.stderr)
        return 2
    print(digest.hexdigest())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
