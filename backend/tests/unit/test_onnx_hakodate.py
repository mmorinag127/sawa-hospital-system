from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import numpy as np
import pytest
from src.services.yomitoku_text_recognizer_topk import YomitokuTextRecognizerTopKWrapper
from src.services import hakodate_empty_sequence_model as adapter


def test_only_exact_matches_share_inference_in_original_order():
    data = np.ones((4, 3, 32, 800), dtype=np.float32)
    data[1, 0, 2, 3] = np.nextafter(np.float32(1), np.float32(0))
    sess = Mock()
    sess.run.return_value = [np.array([[[0.8, 0.2]], [[0.1, 0.9]]])]
    w = YomitokuTextRecognizerTopKWrapper(SimpleNamespace(sess=sess))
    out = w._run_inference(data)
    np.testing.assert_array_equal(sess.run.call_args.args[1]["input"], data[:2])
    np.testing.assert_array_equal(out, sess.run.return_value[0][[0, 1, 0, 0]])
    w._run_inference(data)
    assert sess.run.call_count == 2
    sess.run.return_value = [out[:1]]
    with pytest.raises(ValueError, match="cardinality"):
        w._run_inference(data)


def test_provenance_is_checked_before_enabling_initial_eos(monkeypatch):
    import sys

    sess = Mock(cfg={"provenance": {}})
    monkeypatch.setitem(
        sys.modules,
        "yomitoku",
        SimpleNamespace(TextRecognizer=lambda **kw: SimpleNamespace(sess=sess)),
    )
    with pytest.raises(ValueError, match="provenance"):
        adapter.load_empty_sequence_recognizer("cpu")
    sess.enable_hospital.assert_not_called()
    sess.cfg["provenance"] = adapter._load_adapter(adapter.ARTIFACT_DIR)
    adapter.load_empty_sequence_recognizer("cpu")
    sess.enable_hospital.assert_called_once_with(adapter.ADAPTER_SHA256)


def test_runtime_packages_and_shared_export_contract():
    root = Path(__file__).resolve().parents[3]
    for name in ("backend", "ocr_pipeline"):
        req = (root / name / "requirements.txt").read_text().lower().splitlines()
        assert not any(
            line.startswith(
                (
                    "torch",
                    "huggingface",
                    "yomitoku",
                    "timm",
                    "opencv-python==",
                    "onnx==",
                )
            )
            for line in req
        )
        assert "onnxruntime==1.32.0" in req
    for f in (root / "ocr_pipeline/scripts/onnx_ocr").glob("*"):
        if f.is_file():
            assert (
                f.read_bytes()
                == (root / "backend/scripts/onnx_ocr" / f.name).read_bytes()
            )
