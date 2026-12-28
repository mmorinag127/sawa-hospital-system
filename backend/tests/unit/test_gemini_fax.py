"""Contract tests. No model calls and no production documents."""
from copy import deepcopy
from decimal import Decimal

import pytest
from src.services import gemini_fax as fax


def sample():
    entries = [dict(menu_date="2026-12-15", daypart_key="朝", slot_index=n, name=f"献立{n}") for n in (1,2)]
    columns = [{}, {}, {}] + [dict(name="qty."+code+"_x", header=label, header_group="禁食",
                                  diet_type=code, role="quantity") for code,label in (("meat","肉禁"),("fish","魚禁"))]
    sheet = dict(fields=["date","daypart","menu","qty.meat_x","qty.fish_x"],
                 physical_menu_row_ids=["2026-12-15__朝__1","2026-12-15__朝__2"],
                 rows=[["12/15","朝",e["name"],"",""] for e in entries])
    reading = dict(facility="試験", headers=[["禁食","肉禁"],["禁食","魚禁"]], exceptions=[], issues=[],
                   rows=[dict(id=j+1, date="12/15", printed=e["name"], cells=["","2" if not j else ""]) for j,e in enumerate(entries)])
    targets = [dict(worksheet_row=j,worksheet_col=k,field=columns[k-2]["name"],role="quantity")
               for j in (11,12) for k in (5,6)]
    regions = [dict(**t,logical_targets=[t]) for t in targets]
    return reading, entries, columns, regions, sheet, ["試験"]


def test_merge_and_cancel_preserve_raw_and_input():
    args=sample()
    reading,_,_,regions,sheet,_=args
    regions[1]["logical_targets"].extend(regions.pop()["logical_targets"])
    original=deepcopy(args)
    projected=fax.project(*args)["sheet"]
    assert [r[4] for r in projected["rows"]]==["2","2"]
    assert args==original
    reading["exceptions"]=[dict(row=1,column=2,kind="cancelled",original="2")]
    result=fax.project(*args)
    assert all(not r[4] for r in result["sheet"]["rows"])
    assert result["original"]["rows"][0]["cells"][1]=="2"


def test_header_change_requires_approval_before_mapping():
    args=sample()
    args[0]["headers"][1][1]="その他"
    result=fax.project(*args)
    assert result["status"]=="template_review_required" and "sheet" not in result
    assert args[2][-1]["header"]=="魚禁"


@pytest.mark.parametrize("key",["id","date","printed","cells"])
def test_row_binding_rejects_misalignment(key):
    args=sample()
    args[0]["rows"][0][key]={"id":2,"date":"12/16","printed":"別献立","cells":["2"]}[key]
    with pytest.raises(ValueError,match="fax_menu_or_column"):
        fax.project(*args)


def test_adjacent_ink_is_not_allowed_to_cross_group_or_exception():
    reading,_,columns,regions,_,_=sample()
    ink={(0,0):180,(0,1):0,(1,0):0,(1,1):0}
    corrected,changes=fax.check_adjacent_ink(reading,regions,columns,ink)
    assert corrected["rows"][0]["cells"]==["2",""] and len(changes)==1
    assert reading["rows"][0]["cells"]==["","2"]
    columns[3]["header_group"]="別"
    assert not fax.check_adjacent_ink(reading,regions,columns,ink)[1]
    columns[3]["header_group"]="禁食"
    reading["exceptions"]=[dict(row=1,column=2,kind="unclear",original="2")]
    assert not fax.check_adjacent_ink(reading,regions,columns,ink)[1]


def test_usage_counts_thinking_and_flags_missing():
    assert fax._usage("a",{})["notice"]=="gemini_usage_missing"
    receipt=fax._usage("b",dict(usageMetadata=dict(promptTokenCount=10000,candidatesTokenCount=2000,
                                                     thoughtsTokenCount=10000,totalTokenCount=22000)))
    assert receipt["notice"]=="gemini_call_cost_high" and Decimal(receipt["estimated_usd"])==Decimal("0.105")


def test_verification_only(monkeypatch):
    monkeypatch.setenv("RAW_BUCKET", "sawahospitalsystem-stg-raw")
    monkeypatch.setenv("K_SERVICE", "worker-stg")
    root = "gs://sawahospitalsystem-stg-raw/"
    source = {"storage_uri": root + "manual-verification/1.pdf"}
    assert fax.verification_route(source)
    for uri in [root+"manual-uploads/1.pdf", root+"manual-verification/../1.pdf",
                "gs://sawahospitalsystem-prod-raw/manual-verification/1.pdf"]:
        with pytest.raises(ValueError, match="outside_staging"):
            fax.require_verification_source({"storage_uri": uri})
    monkeypatch.setenv("K_SERVICE", "worker-prod")
    assert not fax.verification_route(source)
    with pytest.raises(ValueError, match="outside_staging"):
        fax.require_verification_source(source)


def test_mapping_is_reusable_only_for_same_layout_and_preserves_history():
    from src.services import fax_mapping as mapping
    reading,entries,columns,regions,sheet,names = sample()
    reading["headers"].reverse()
    reading["exceptions"] = [dict(row=1,column=1,kind="cancelled",original="")]
    proposal = dict(fax.project(reading,entries,columns,regions,sheet,names),
                    facility_id="F",pdf_sha256="abc",week_id="past")
    master = {"facilities":[{"facility_id":"F","versions":[{"id":"old"}]}]}
    with pytest.raises(ValueError,match="mapping_required"):
        mapping.register(master,columns[3:],proposal,[0,0],"O")
    mapping.register(master,columns[3:],proposal,[1,0],"O")
    assert master["facilities"][0]["versions"] == [{"id":"old"}]
    layouts = master["facilities"][0]["approved_fax_layouts"]
    assert mapping.key_for(columns[3:],dict(proposal,week_id="next")) in layouts
    assert mapping.key_for(columns[3:],dict(proposal,observed=[["別"],["魚"]])) not in layouts
    mapped = mapping.align(reading,[1,0],proposal["registered"],names[0])
    assert mapped["exceptions"][0]["column"] == 2
    assert reading["rows"][0]["cells"] == ["","2"]
    assert fax.project(mapped,entries,columns,regions,sheet,names)["sheet"]["rows"][0][3] == "2"


def test_facility_mismatch_exposes_review_without_quantities():
    args = sample()
    args[0]["facility"] = "別施設"
    args[0]["headers"][1] = ["禁食", "魚", "月"]
    result = fax.project(*args)
    assert not result["facility_matches"] and "sheet" not in result
    assert result["observed"][1] == ["禁食", "魚", "月"]


def test_approved_path_preserves_business_field():
    args = sample()
    args[0]["headers"][1] = ["禁食", "魚", "月"]
    args[2][-1]["approved_fax_path"] = ["禁食", "魚", "月"]
    assert fax.project(*args)["sheet"]["rows"][0][4] == "2"
    assert args[2][-1]["header"] == "魚禁"


def test_uploaded_source_requires_independent_verification_copy(monkeypatch):
    from src.services import storage_service
    from types import SimpleNamespace
    from hashlib import sha256
    monkeypatch.setenv("RAW_BUCKET", "sawahospitalsystem-stg-raw")
    monkeypatch.setenv("K_SERVICE", "worker-stg")
    source = {"storage_uri":"gs://sawahospitalsystem-stg-raw/manual-uploads/a.pdf?generation=2",
              "order_id":"ORD123", "sha256":sha256(b"original").hexdigest()}
    results = []
    def lookup(bucket, **kw):
        assert kw["match_glob"] == f"manual-verification/*/*/*/ORD123-{source['sha256']}.pdf"
        return results
    monkeypatch.setattr(storage_service, "_get_thread_gcs_client", lambda: SimpleNamespace(list_blobs=lookup))
    with pytest.raises(ValueError, match="outside_staging"):
        fax.require_verification_source(source)
    assert not fax.verification_route(source)
    results.append(SimpleNamespace(generation=2, download_as_bytes=lambda **kw: b"changed"))
    with pytest.raises(ValueError, match="outside_staging"):
        fax.require_verification_source(source)
    results[0].download_as_bytes = lambda **kw: b"original"
    fax.require_verification_source(source)


def test_fax_overlay_preserves_original_and_keeps_long_note_in_cell():
    from PIL import Image, ImageDraw
    from src.services.hakodate_review_overlay import draw_ocr_results_overlay
    source = Image.new("RGB", (460, 60), "white")
    ImageDraw.Draw(source).rectangle((5, 8, 200, 42), fill="black")
    before = source.tobytes()
    note = "ごまアレルギー・たまご禁" * 8
    record = {"fax_call_id": "one", "role": "note", "bbox": [0, 0, 450, 50], "ocr_text": note}
    result = draw_ocr_results_overlay(target_overlay=source, ocr_regions=[record])
    assert record["ocr_text"] == note and source.tobytes() == before
    assert result.crop((0, 0, 250, 60)).tobytes() == source.crop((0, 0, 250, 60)).tobytes()
    assert any(b > r for r, g, b in result.getdata())
    assert all(r == g == b for r, g, b in result.crop((450, 0, 460, 60)).getdata())
