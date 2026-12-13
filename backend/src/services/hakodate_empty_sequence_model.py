"""Load the integrity-checked Hakodate ONNX recognizer without training dependencies."""

from hashlib import sha256
import json
from pathlib import Path

BASE_SHA256 = "0fbc62e8654c1ed3d565cce0471b998e42a3bcb40b3dcc8d936a59b480a8b139"
LEARNED_SHA256 = "42e759e442f9e75ae3b31a49714461fcc9abb19f67dc5c5bf35a9ae83a9745ff"
TRAINING_SOURCE_SHA256 = (
    "5893063043188ef952366536824e190bd2cea4fb0ab99fcd3ebfff46669bf4d4"
)
ADAPTER_SHA256 = "e465f15f1bab9addd0b6ac3fae520abf232a2eae71c0bd740c5c4ea7a85a6280"
PROVENANCE_SHA256 = "34fab691c43a9ecd0c38e045f1000cfb3a56acd953fa09d926a8240c97f4811e"
MODEL_REPO = "KotaroKinoshita/yomitoku-text-recognizer-parseq-middle-v2"
MODEL_REVISION = "1bcaac6ff8eb37edd80b20536e497391f234c038"
ARTIFACT_DIR = (
    Path(__file__).resolve().parents[1] / "data/ocr_models/hakodate_empty_sequence_v1"
)
CONTRACT = "hakodate_initial_eos_parseq_v1"


def file_sha256(path):
    digest = sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_adapter(directory):
    directory = Path(directory)
    artifact, provenance_path = (
        directory / "adapter.safetensors",
        directory / "provenance.json",
    )
    if (
        file_sha256(artifact) != ADAPTER_SHA256
        or file_sha256(provenance_path) != PROVENANCE_SHA256
    ):
        raise ValueError("hakodate_empty_sequence_adapter_integrity")
    provenance = json.loads(provenance_path.read_text())
    if (
        provenance["contract"] != CONTRACT
        or provenance["base_sha256"] != BASE_SHA256
        or provenance["learned_source_sha256"] != LEARNED_SHA256
        or provenance["adapter_sha256"] != ADAPTER_SHA256
    ):
        raise ValueError("hakodate_empty_sequence_provenance_invalid")
    return provenance


def load_empty_sequence_recognizer(device):
    from yomitoku import TextRecognizer

    provenance = _load_adapter(ARTIFACT_DIR)
    recognizer = TextRecognizer(device=device, visualize=False)
    if recognizer.sess.cfg.get("provenance") != provenance:
        raise ValueError("hakodate_empty_sequence_provenance_invalid")
    recognizer.sess.enable_hospital(ADAPTER_SHA256)
    recognizer.recognition_model_metadata = dict(provenance)
    return recognizer
