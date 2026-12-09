import pytest
from src.services.output.labels import _write_label_csv
from src.services.output.bundles import _write_aggregate_csv


@pytest.mark.parametrize("writer", [_write_label_csv, _write_aggregate_csv])
def test_ms932_csv_reports_each_character_before_writing(tmp_path, writer):
    path = tmp_path / "result.csv"
    with pytest.raises(ValueError, match="「𠮷」「🍎」"):
        writer(path, [{"品名": "𠮷🍎𠮷"}], ["品名"])
    assert not path.exists()
    writer(path, [{"品名": "髙橋"}], ["品名"])
    assert path.read_bytes().decode("cp932") == "品名\r\n髙橋\r\n"
