"""Build only. Export pinned YomiToku 0.9.5 into a standalone CPU package."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from huggingface_hub import hf_hub_download

HERE = Path(__file__).resolve().parent


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def build():
    if Path("runtime").exists() or Path("pinned").exists():
        raise ValueError("Use an empty export directory")
    pins = json.loads((HERE / "pins.json").read_text())
    # Never follow upstream main or mutate a shared cache's refs.
    private = Path("pinned").resolve()
    for repo, (revision, sha) in pins.items():
        source = Path(hf_hub_download(repo, "model.safetensors", revision=revision))
        if digest(source) != sha:
            raise ValueError("unexpected OCR weights " + repo)
        repo_dir = private / ("models--" + repo.replace("/", "--"))
        target = repo_dir / "snapshots" / revision / "model.safetensors"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source.absolute())
        (repo_dir / "refs").mkdir(exist_ok=True)
        (repo_dir / "refs/main").write_text(revision)
    # Release each model and the tracing graph before loading the next one.
    exports = [["export_models.py", kind] for kind in ("layout", "table", "det", "rec")]
    for script, *args in exports + [["split.py"], ["fuse.py"], ["generate.py"]]:
        subprocess.run(
            [sys.executable, str(HERE / script), *args],
            check=True,
            env=dict(os.environ, HF_HUB_CACHE=str(private), HF_HUB_OFFLINE="1"),
        )
    root = Path("runtime/yomitoku")
    shutil.copytree("models", root / "weights")
    weights = root / "weights"
    shutil.copyfile("fused.onnx", weights / "encoder.onnx")
    cfg = json.loads((weights / "rec.json").read_text())
    cfg.update(json.loads(Path("split/cfg.json").read_text()))
    if (HERE / "hospital_export.py").exists():
        from hospital_export import add_adapter

        cfg.update(add_adapter(weights))
    else:
        shutil.copyfile("split/decoder.onnx", weights / "decoder.onnx")
    (weights / "rec.json").write_text(json.dumps(cfg, ensure_ascii=False))
    (weights / "sha256.json").write_text(
        json.dumps({p.name: digest(p) for p in weights.iterdir()}, sort_keys=True)
    )
    from importlib.metadata import distribution

    package = distribution("yomitoku")
    (root / "NOTICE").write_text(
        "Adapted from YomiToku 0.9.5 (CC BY-NC-SA 4.0). CPU ONNX inference and NumPy transforms.\n"
        + package.read_text("METADATA")
    )
    for f in package.files:
        if "LICENSE" in f.name:
            shutil.copyfile(package.locate_file(f), root / f.name)


if __name__ == "__main__":
    build()
