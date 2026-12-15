import hashlib

import pytest

from src.services.canonical_ocr_artifact_service import verified_overlay


def test_bound_overlay(tmp_path):
    data = b'\x89PNG\r\n\x1a\n' + b'test'
    path = tmp_path / 'image.png'
    path.write_bytes(data)
    receipt = dict(uri=str(path), content_type='image/png', size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    evidence = dict(artifact_manifest_json=dict(artifact_packet=dict(order_id='order', outputs={'overlay_png': receipt})))
    assert verified_overlay(evidence, 'order') == data
    with pytest.raises(ValueError):
        verified_overlay(evidence, 'other')
    path.write_bytes(data + b'changed')
    with pytest.raises(ValueError):
        verified_overlay(evidence, 'order')
