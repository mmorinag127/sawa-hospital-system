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


@pytest.mark.parametrize("folder", ["manual-uploads", "fax", "inbox/2026"])
def test_staging_ordinary_fax_requires_bound_receipt(monkeypatch, folder):
    from hashlib import sha256
    from src.api.ingest import _intake_protocol
    from starlette.requests import Request
    request = Request({"type": "http", "query_string": b""})
    monkeypatch.setenv("RAW_BUCKET", "sawahospitalsystem-stg-raw")
    monkeypatch.setenv("K_SERVICE", "worker-stg")
    source = {"storage_uri":f"gs://sawahospitalsystem-stg-raw/{folder}/a.pdf?generation=2",
              "order_id":"ORD123", "sha256":sha256(b"original").hexdigest()}
    assert _intake_protocol(request) == "native_ingest_v2"
    assert fax.verification_route(source)
    for change in [{"order_id":""}, {"sha256":"bad"}, {"storage_uri":"gs://other/a.pdf"}]:
        assert not fax.verification_route({**source, **change})
    monkeypatch.setenv("K_SERVICE", "worker-prod")
    assert not fax.verification_route(source)
    assert _intake_protocol(request) is None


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


@pytest.mark.parametrize("old,new", [("ゴマアレルギー","その他"), ("揚げ物禁","その他")])
def test_adopt_printed_header_keeps_history_and_quantities(old,new):
    from src.services import fax_mapping as mapping
    reading, entries, columns, regions, sheet, names = sample()
    columns[-1]["header"] = old
    reading["headers"][1][-1] = new
    proposal = fax.project(reading, entries, columns, regions, sheet, names)
    proposal.update(facility_id="F", pdf_sha256="pdf", week_id="week")
    master = {"facilities":[{"facility_id":"F", "versions":[deepcopy(columns)]}]}
    history = deepcopy(master["facilities"][0]["versions"])
    mapping.register(master, columns[3:], proposal, [0,1], "O", adopt_headers=True)
    saved = master["facilities"][0]["approved_fax_layouts"][mapping.key_for(columns[3:], proposal)]
    assert mapping.approved_headers(columns[3:],saved)["qty.fish_x"] == "禁食 ＞ その他"
    assert master["facilities"][0]["versions"] == history
    assert reading["rows"][0]["cells"] == ["","2"]
    with pytest.raises(ValueError, match="column_mapping"):
        mapping.register(master, columns[3:], proposal, [1,0], "O", adopt_headers=True)
    proposal["facility_matches"] = False
    with pytest.raises(ValueError, match="column_mapping"):
        mapping.register(master, columns[3:], proposal, [0,1], "O", adopt_headers=True)


def test_resume_is_bound_to_document_menu_and_approved_reading(monkeypatch):
    from types import SimpleNamespace
    from src.services import fax_mapping as mapping
    reading, entries, *_ = sample()
    captured = {"order":{"week_code":"W"}, "selected_pdf_receipt":{"document_id":"D"},
                "configured_input":{"selected_authored_version":{"version_id":"V"}},
                "physical_menu_entries":entries}
    proposal = {"source":mapping.resume_source(captured,"pdf"),"usage":{"call_id":"original"},
                "reading_digest":mapping.digest(reading)}
    job = SimpleNamespace(status="failed",order_id="O",metrics={"fax_template_proposal":proposal,
                                                              "fax_pending_reading":reading})
    ref = mapping.approved_reading("O","J",mapping.digest(proposal),job.metrics)
    job.metrics.clear()
    with pytest.raises(ValueError, match="saved_reading_required"):
        mapping.approved_reading("O","J",mapping.digest(proposal),job.metrics)
    assert fax.resume_reference({"ocr_job_id":"J","fax_resume_pending":ref}) == ref
    assert fax.resume_reference({"ocr_job_id":"next","fax_resume_pending":ref}) is None
    result = mapping.resume_reading("O",ref,captured,"pdf")
    assert result["reading"] == reading and result["usage"]["call_id"] == "original"
    for key in ("order", "selected_pdf_receipt", "configured_input", "physical_menu_entries"):
        changed = deepcopy(captured)
        if key == "physical_menu_entries":
            changed[key].reverse()
        else:
            changed[key][next(iter(changed[key]))] = "changed"
        with pytest.raises(ValueError, match="order_changed"):
            mapping.resume_reading("O",ref,changed,"pdf")
    ref["reading"]["rows"][0]["cells"][0] = "99"
    with pytest.raises(ValueError, match="order_changed"):
        mapping.resume_reading("O",ref,captured,"pdf")


def test_approval_continues_without_second_inference(monkeypatch, tmp_path):
    import fitz
    import hashlib
    import json
    from types import SimpleNamespace
    from PIL import Image
    from src.services import canonical_facility_store as store, fax_mapping, gemini_fax_layout
    reading, entries, columns, plan, sheet, names = sample()
    columns[2]["role"] = "menu"
    columns[-1]["header"] = "ゴマアレルギー"
    reading["headers"][-1] = ["禁食","その他"]
    for i,region in enumerate(plan):
        region["sheet_cell"] = ("E" if i%2 == 0 else "F") + str(11+i//2)
    sheet.update(facility_id="F",week_id="W")
    facility = dict(facility_id="F", facility_name=names[0], fax_template={"columns":columns})
    version = dict(version_id="V",facility=facility,valid_to=None)
    master = dict(facilities=[dict(facility_id="F",versions=[version])])
    monkeypatch.setattr(store,"read_snapshot",lambda: SimpleNamespace(master=master,revision="r"))
    monkeypatch.setattr(store,"facility_versions",lambda data,identity:data["facilities"][0]["versions"])
    with fitz.open() as doc:
        doc.new_page()
        pdf = doc.tobytes()
    sha = hashlib.sha256(pdf).hexdigest()
    from src.services import storage_service
    monkeypatch.setattr(storage_service,"verify_selected_pdf_source",lambda receipt: receipt["sha256"] == sha)
    monkeypatch.setenv("K_SERVICE","worker-stg")
    monkeypatch.setenv("RAW_BUCKET","sawahospitalsystem-stg-raw")
    captured = dict(order={"week_code":"W","facility_code":"F"},fax_order_id="O",
        selected_pdf_receipt=dict(document_id="D",sha256=sha,storage_uri="gs://sawahospitalsystem-stg-raw/manual-verification/test.pdf"),
        physical_menu_entries=entries,configured_input=dict(facility=facility,selected_authored_version=version))
    calls = []
    def read(*args):
        calls.append(True)
        return dict(reading=reading,usage={"call_id":"C"},pdf_sha256=sha)
    monkeypatch.setattr(fax,"read_verified_fax",read)
    args = dict(pdf=pdf,captured=captured,plan=plan,sheet=sheet,layout={},output_dir=tmp_path,page=1)
    with pytest.raises(fax.TemplateReviewRequired) as err:
        fax.build_result(**args)
    proposal = err.value.proposal
    fax_mapping.register(master,columns[3:],proposal,[0,1],"O",adopt_headers=True)
    job = SimpleNamespace(status="failed",order_id="O",metrics={"fax_template_proposal":proposal,
                                                              "fax_pending_reading":err.value.reading})
    pending = fax_mapping.approved_reading("O","J",store.digest(proposal),job.metrics)
    job.status, job.metrics = "running", {}
    captured["fax_resume"] = fax.resume_reference({"ocr_job_id":"J","fax_resume_pending":pending})
    boxes = {(j,k):(k*100,j*100,k*100+90,j*100+90) for j in range(2) for k in range(2)}
    monkeypatch.setattr(gemini_fax_layout,"measure",lambda *_:(Image.new("RGB",(200,200)),boxes,dict.fromkeys(boxes,150)))
    result = fax.build_result(**args)
    assert calls == [True] and result.fax_headers["qty.fish_x"] == "禁食 ＞ その他"
    assert json.loads((tmp_path/"sheet_values.json").read_text())["rows"][0][-1] == "2"
    del captured["fax_resume"]
    assert fax.build_result(**args).fax_headers == result.fax_headers
    assert len(calls) == 2


def test_kana_long_vowel_comparison_preserves_source_and_quantities():
    args = sample()
    args[1][0]["name"] = args[4]["rows"][0][2] = "コールスロ―サラダ"
    args[0]["rows"][0]["printed"] = "コールスローサラダ"
    result = fax.project(*args)
    assert result["sheet"]["rows"][0][2:] == ["コールスロ―サラダ", "", "2"]
    assert result["original"]["rows"][0]["printed"] == "コールスローサラダ"
    assert fax._printed_menu("1―2") != fax._printed_menu("1ー2")
    args[0]["rows"][0]["printed"] = "ポテトサラダ"
    with pytest.raises(fax.FaxRowMismatch) as error:
        fax.project(*args)
    assert "1行目" in error.value.description and "献立名" in error.value.description


def test_trial_uses_only_complete_mappings_and_keeps_original():
    from src.services.workflow_v2.fax_template import _mappings
    cols = [["常食", "花"], ["常食", "花"], ["備考"]]
    seen = [["常食", "花"], ["禁食、他", "常食", "花"], ["備考欄"]]
    before = deepcopy((cols, seen))
    assert list(_mappings(cols, seen)) == [[0, 1, 2]]
    assert (cols, seen) == before
    assert not list(_mappings([["禁食", "揚げ物禁"]], [["禁食", "その他"]]))
    assert not list(_mappings([["常食"], [], ["禁食"]], [["常食"], ["禁食"]]))
    assert list(_mappings([["肉禁"], ["魚禁"]], [["魚禁"], ["肉禁"]])) == [[1, 0]]


def test_rehearsal_accessory_failure_identifies_input():
    from src.services.output.menu_projection import AccessoryAmountMissing
    err = AccessoryAmountMissing({"date": "2026-12-25", "menu_name": "付合せ"})
    assert str(err) == "derived_accessory_amount_unresolved"
    assert err.day == "2026-12-25" and err.menu == "付合せ"


def test_spacer_trial_cannot_remove_quantities_or_change_raw():
    from src.services import fax_mapping as fm
    cols = [{"role": "quantity"}, {"role": "quantity", "diet_type": "placeholder"}, {"role": "note"}]
    proposal = dict(registered=[["常食"], [], ["備考"]], observed=[["常食"], ["備考"]])
    targets = fm.omitted_placeholders(cols, proposal)
    assert targets == [0, 2]
    fm.validate_mapping(cols, proposal, targets)
    reading = dict(rows=[dict(cells=["7", "原文"])], exceptions=[dict(column=2)])
    mapped = fm.expand_placeholders(reading, targets, proposal["registered"])
    assert mapped["rows"][0]["cells"] == ["7", "", "原文"]
    assert mapped["exceptions"][0]["column"] == 3
    assert reading["rows"][0]["cells"] == ["7", "原文"]
    cols[1]["diet_type"] = "regular"
    with pytest.raises(ValueError):
        fm.validate_mapping(cols, proposal, targets)


def test_printed_layout_is_local_and_uses_registered_delivery_name():
    from src.services.fax_mapping import order_layout
    cols = [{"role":"quantity","delivery_header":"禁食 その他"}, {"role":"note"}]
    change = dict(registered=[["禁食","揚げ物禁"],["備考"]], observed=[["禁食","その他"],["備考欄"]],
                  printed_facility="試験", registered_facility="介護老人保健施設試験", facility_matches=False)
    master = {"facilities":[{"facility_id":"A"}]}
    before = deepcopy((cols,change,master))
    layout = order_layout(cols,change,master,"A")
    assert layout == dict(targets=[0,1], headers=change["observed"], adopt_headers=True)
    assert (cols,change,master) == before
    assert order_layout([{"role":"quantity"},cols[1]],change,master,"A") is None
    assert order_layout(cols,dict(change,printed_facility="試験別館"),master,"A") is None
    master["facilities"].append({"facility_id":"B","versions":[{"facility":{"facility_name":"試験"}}]})
    assert order_layout(cols,change,master,"A") is None


def test_order_layout_reorders_only_identified_quantities_and_keeps_notes():
    from src.services.fax_mapping import order_layout
    cols = [{"role":"quantity"},{"role":"quantity"},{"role":"note"}]
    proposal = dict(facility_matches=True, registered=[["肉禁"],["魚禁"],["備考"]],
                    observed=[["禁食","魚禁"],["禁食","肉禁"],["備考欄"]])
    layout = order_layout(cols,proposal,{},"A")
    assert layout["targets"] == [1,0,2]
    assert layout["headers"] == [["禁食","肉禁"],["禁食","魚禁"],["備考欄"]]
    assert order_layout(cols,dict(proposal,observed=[["肉禁"],["肉禁"],["備考"]]),{},"A") is None
    assert order_layout(cols,dict(proposal,observed=[["備考"],["肉禁"],["魚禁"]]),{},"A") is None
