"""Per-FAX review queue. Human approval is bound to captured native business state."""
import hashlib
import json
from copy import deepcopy
from uuid import uuid4

from .store import Conflict, now
from .sandbox import run_blocking


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def validate_review_sheet(canonical, proposed, *, operator_flags=False):
    if operator_flags and isinstance(proposed, dict) and canonical.get("quantity_ocr_review"):
        canonical = deepcopy(canonical)
        for source, changed in zip(canonical["quantity_ocr_review"], proposed.get("quantity_ocr_review") or []):
            flag = changed.get("confirmed_blank")
            if type(flag) is bool and flag != source.get("confirmed_blank", False):
                source["confirmed_blank"] = flag
    if not isinstance(proposed, dict) or {k: v for k, v in proposed.items() if k != "rows"} != {k: v for k, v in canonical.items() if k != "rows"}:
        raise Conflict("確認案で施設・期間・列・セル対応などの正本情報を変更できません")
    fields = canonical["fields"]
    rows = proposed.get("rows")
    if not isinstance(rows, list) or len(rows) != len(canonical["rows"]):
        raise Conflict("確認案の行対応が正本と一致しません")
    for original, changed in zip(canonical["rows"], rows):
        if not isinstance(changed, list) or len(changed) != len(original):
            raise Conflict("確認案の列対応が正本と一致しません")
        for index, field in enumerate(fields):
            if not (field.startswith("qty.") or field == "remarks") and changed[index] != original[index]:
                raise Conflict("確認案で日付・食事・献立の対応を変更できません")


def apply_cell_edits(sheet, edits, *, operator=False):
    if not isinstance(edits, list) or not edits:
        raise ValueError("訂正セルの一覧が必要です")
    proposed = deepcopy(sheet)
    fields = sheet["fields"]
    seen = set()
    for edit in edits:
        confirm = operator and isinstance(edit, dict) and edit.get("confirm_blank") == "true"
        if confirm:
            edit = {k: v for k, v in edit.items() if k != "confirm_blank"}
        if not isinstance(edit, dict) or set(edit) != {"date_mmdd", "daypart", "menu", "field", "value"}:
            raise ValueError("訂正は日付・食事・献立・列・値を指定してください")
        field = edit["field"]
        if field not in fields or not (field.startswith("qty.") or field == "remarks") or not isinstance(edit["value"], str):
            raise ValueError("数量・備考列の文字列を指定してください。空欄もそのまま指定できます")
        matches = [i for i, row in enumerate(sheet["rows"]) if all(row[fields.index(key)] == edit[key] for key in ("date_mmdd", "daypart", "menu"))]
        if len(matches) != 1:
            raise Conflict("訂正対象の行を一意に特定できません。日付・食事・献立を確認してください")
        cell = (matches[0], fields.index(field))
        if cell in seen:
            raise ValueError("同じセルの訂正が重複しています")
        seen.add(cell)
        review = next((entry for entry in proposed.get("quantity_ocr_review", [])
                       if (entry["row_index"], entry["col_index"]) == cell and entry["field"] == field), None)
        if confirm and (not review or edit["value"] != "" or not field.startswith("qty.")):
            raise Conflict("原本確認が必要な空欄だけを指定してください")
        if review and (confirm or review.get("confirmed_blank")):
            review["confirmed_blank"] = bool(confirm)
        proposed["rows"][cell[0]][cell[1]] = edit["value"]
    validate_review_sheet(sheet, proposed, operator_flags=True)
    return proposed


class FaxWorkflow:
    PAGE_SIZE = 5

    def __init__(self, tools):
        self.tools, self.store = tools, tools.store
        self._last_projection = None

    @staticmethod
    def active(run):
        return run.get("task_id") in ("hospital_pending_faxes", "hospital_review_faxes")

    async def get(self, run, path, **kwargs):
        response = await self.tools.sandbox.request(run, "hospital", "GET", path,
            authorization=self.tools.authorizations.get(run["id"]), **kwargs)
        if not response.is_success:
            raise Conflict(f"FAXの最新状態を取得できません（HTTP {response.status_code}）")
        return response

    @staticmethod
    def _decode_item(row):
        item = dict(row)
        item.pop('rowid', None)
        item['snapshot'] = json.loads(item['snapshot'])
        for key in ('review', 'decision'):
            item[key] = json.loads(item[key]) if item[key] else None
        return item

    def items(self, run_id):
        with self.store.read() as db:
            rows = db.execute("SELECT * FROM fax_items WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
        return [self._decode_item(row) for row in rows]

    def page(self, run_id, *, after=0, state=''):
        if type(after) is not int or after < 0 or state not in ('', 'awaiting_approval'):
            raise ValueError('FAXの取得範囲が不正です')
        with self.store.read() as db:
            states = {row[0]: row[1] for row in db.execute(
                'SELECT state,COUNT(*) FROM fax_items WHERE run_id=? GROUP BY state', (run_id,))}
            condition = ' AND state=?' if state else ''
            parameters = (run_id, after, state) if state else (run_id, after)
            rows = db.execute('SELECT rowid,* FROM fax_items WHERE run_id=? AND rowid>?'
                + condition + ' ORDER BY rowid LIMIT ?', (*parameters, self.PAGE_SIZE + 1)).fetchall()
        items = [self._decode_item(row) for row in rows[:self.PAGE_SIZE]]
        return {'items': items, 'summary': {'total': sum(states.values()), 'states': states},
                'next_after': rows[self.PAGE_SIZE - 1]['rowid'] if len(rows) > self.PAGE_SIZE else None, 'state': state}

    def item(self, run_id, fax_id):
        with self.store.read() as db:
            row = db.execute('SELECT * FROM fax_items WHERE run_id=? AND fax_id=?', (run_id, fax_id)).fetchone()
        if row is None:
            return None
        return self._decode_item(row)

    def for_order(self, run_id, order_id):
        if not isinstance(order_id, str) or not order_id:
            raise Conflict('注文の識別情報がありません')
        with self.store.read() as db:
            row = db.execute('SELECT * FROM fax_items WHERE run_id=? AND '
                + self.store.fax_order_expression + '=? ORDER BY rowid LIMIT 1', (run_id, order_id)).fetchone()
        return self._decode_item(row) if row else None

    def labels(self, run_id, events):
        identities = sorted({str(event['payload']['fax_id']) for event in events
            if event['kind'] in ('fax_review', 'fax_decision') and 'fax_id' in event['payload']})
        if not identities:
            return {}
        with self.store.read() as db:
            return {str(row['fax_id']): json.loads(row['snapshot']).get('name') or '対象のFAX'
                for row in db.execute('SELECT fax_id,snapshot FROM fax_items WHERE run_id=? AND fax_id IN ('
                    + ','.join('?' for _ in identities) + ')', (run_id, *identities))}

    def set(self, run_id, fax_id, **fields):
        values=[json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v for v in fields.values()]
        with self.store.tx() as db:
            db.execute("UPDATE fax_items SET " + ",".join(k+"=?" for k in fields)
                + " WHERE run_id=? AND fax_id=? AND (" + ' OR '.join(k+' IS NOT ?' for k in fields) + ')',
                (*values, run_id, fax_id, *values))

    def set_observed(self, run_id, item, **fields):
        """Background refresh may never overwrite a newer review or human answer."""
        encode = lambda value: json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value
        values=[encode(value) for value in fields.values()]
        with self.store.tx() as db:
            db.execute('UPDATE fax_items SET '+','.join(key+'=?' for key in fields)
                +' WHERE run_id=? AND fax_id=? AND state=? AND review IS ? AND decision IS ?'
                +' AND ('+' OR '.join(key+' IS NOT ?' for key in fields)+')',
                (*values, run_id, item['fax_id'], item['state'],
                 encode(item['review']), encode(item['decision']), *values))

    async def initialize(self, run):
        def batch_exists():
            with self.store.read() as db:
                return db.execute("SELECT 1 FROM fax_batches WHERE run_id=?", (run["id"],)).fetchone() is not None
        exists = await run_blocking(batch_exists)
        if exists:
            return
        if run.get("task_id")=="hospital_review_faxes":
            selected=run["task_inputs"]["targets"]
            data={"items":[x["data"] for x in selected],"total":len(selected)}
        else:
            data = (await self.get(run, "/ingest/pending-faxes")).json()
        if not isinstance(data.get("items"), list) or data.get("total") != len(data["items"]):
            raise Conflict("未処理FAXの全件を取得できません")
        if 'approved_faxes' in run.get('task_inputs', {}) and data['items'] != run['task_inputs']['approved_faxes']:
            raise Conflict('未処理FAXが変わりました。依頼画面で対象一覧を読み直して開始してください')
        def save_batch():
            with self.store.tx() as db:
                if db.execute("SELECT 1 FROM fax_batches WHERE run_id=?", (run["id"],)).fetchone():
                    return False
                for item in data["items"]:
                    db.execute("INSERT INTO fax_items(run_id,fax_id,snapshot,state) VALUES(?,?,?,'processing')",
                        (run["id"], str(item["id"]), json.dumps(item, ensure_ascii=False)))
                db.execute("INSERT INTO fax_batches VALUES(?)", (run["id"],))
            return True
        if not await run_blocking(save_batch):
            return
        await run_blocking(self.store.event, run["id"], "fax_batch", {"total": data["total"]})

    async def current_source(self, run, item, *, wait=False):
        query = {"params": {"wait_seconds": 30}} if wait else {}
        source = (await self.get(run, f"/ingest/uploads/{item['fax_id']}", **query)).json()
        snap = item["snapshot"]
        previous = dict(snap)
        for original, actual in (("sha256", "content_sha256"), ("facility_id", "facility_hint"), ("week", "week_hint")):
            if not snap.get(original) or snap[original] != source.get(actual):
                raise Conflict("FAXの原本・施設・対象週が依頼開始時から変更されています")
        if source.get("skip_ocr"):
            raise Conflict("OCRを省略したFAXはこの業務で処理できません")
        for key, actual in (("order_id", "current_order_id"), ("document_id", "current_document_id")):
            if snap.get(key) and snap[key] != source.get(actual):
                raise Conflict("FAXと注文・原本の対応が変更されています")
            if source.get(actual):
                snap[key] = source[actual]
        if snap != previous:
            await run_blocking(self.set, run["id"], item["fax_id"], snapshot=snap)
        return source

    def accepted_recovery(self, run, item):
        if run.get("task_id") != "hospital_review_faxes": return False
        with self.store.read() as db:
            commands=db.execute("SELECT request,result FROM commands WHERE run_id=? AND status='done'",(run["id"],)).fetchall()
        for row in commands:
            request=json.loads(row["request"]); result=json.loads(row["result"])
            if request["name"]=="hospital_accept_recognition" and result.get("ok") and str(request["arguments"].get("parameters",{}).get("ids",{}).get("order_id"))==str(item["snapshot"].get("order_id")):
                return True
        return False

    async def capture(self, run, item, proposed_sheet=None, *, legacy_quantity_basis=False, references_only=False):
        source = await self.current_source(run, item)
        order_id = source.get("current_order_id")
        if (source.get("status") != "completed" and not await run_blocking(self.accepted_recovery, run,item)) or not order_id or not source.get("current_document_id"):
            raise Conflict("このFAXのOCRは完了していません")
        params = {"references_only": "true"} if references_only else {}
        cached = self._last_projection
        identity = (run["id"], order_id, source["current_document_id"])
        if references_only and not legacy_quantity_basis and cached and cached[0] == identity:
            params["projection_token"] = cached[1]
        workflow = (await self.get(run, f"/orders/{order_id}/workflow-v2", params=params)).json()
        if not workflow.get("selected_ocr_result_id"):
            raise Conflict("採用OCRが必要です")
        if workflow.get("saved_sheet_id"):
            sheet = (await self.get(run, f"/orders/{order_id}/workflow-v2/sheet")).json()
            if workflow["saved_sheet_id"] != sheet.get("saved_sheet_id") or sheet.get("source_ocr_result_id") != workflow["selected_ocr_result_id"]:
                raise Conflict("採用OCR・保存シートの系譜が一致しません")
        else:
            # Explicit pre-save stage, using the native selected-evidence source.
            # It never replaces an existing saved operator draft.
            query = {"params": {"include_legacy_quantity_basis": "true"}} if legacy_quantity_basis else {}
            if params.get("projection_token") and workflow.get("unchanged_projection") == cached[1]:
                sheet = deepcopy(cached[2])
            else:
                path = f"/orders/{order_id}/workflow-v2/sheet-source"
                if legacy_quantity_basis:
                    sheet = (await self.get(run, path, **query)).json()
                else:
                    response = await self.tools.sandbox.request(
                        run, "hospital", "POST", path, authorization=self.tools.authorizations.get(run["id"]))
                    if not response.is_success:
                        raise Conflict(f"FAXのシートを準備できません（HTTP {response.status_code}）")
                    sheet = response.json()
                if not legacy_quantity_basis and sheet.get("projection_token"):
                    self._last_projection = (identity, sheet["projection_token"], deepcopy(sheet))
            if sheet.get("selected_ocr_result_id") != workflow["selected_ocr_result_id"]:
                raise Conflict("採用OCRとシート候補の系譜が一致しません")
        if not isinstance(sheet.get("sheet"), dict):
            raise Conflict("確認する数量シートがありません")
        # Native revision guards the human click. This digest also survives later
        # legitimate review/bagging transitions without allowing quantity changes.
        business = {"source": {k: source.get(k) for k in ("id", "content_sha256", "facility_hint", "week_hint", "current_order_id", "current_document_id")},
            "workflow": {k: workflow.get(k) for k in ("selected_ocr_result_id", "facility_id", "week_start", "week_end", "template_id", "template_version_id", "template_source", "quad_override", "row_axis_override", "recognition_override_invalidation", "expanded_cell_copy_mode")},
            "sheet": sheet["sheet"]}
        result = {"_identity": {k: business[k] for k in ("source", "workflow")}, "signature": digest(business), "revision": workflow["revision"], "sheet": sheet["sheet"], "workflow": workflow}
        legacy = sheet.get("legacy_quantity_basis")
        if legacy_quantity_basis and not workflow.get("saved_sheet_id") and isinstance(legacy, dict):
            result["legacy_quantity_signature"] = digest({**business, "sheet": legacy})
        if proposed_sheet is not None:
            return self.with_proposal(result, proposed_sheet)
        return result

    @staticmethod
    def with_proposal(basis, proposed, *, operator_flags=False):
        # Both digests must describe the same read, including the same OCR and document.
        validate_review_sheet(basis["sheet"], proposed, operator_flags=operator_flags)
        return {**basis, "sheet": proposed, "signature": digest({**basis["_identity"], "sheet": proposed})}

    async def refresh(self, run, *, observed_workflows=None):
        if not self.active(run):
            raise ValueError("未処理FAXの定型業務でのみ使用できます")
        await self.initialize(run)
        for item in await run_blocking(self.items, run["id"]):
            try:
                source = await self.current_source(run, item)
                status = source.get("status")
                state = item["state"]
                if status in ("pending", "processing"):
                    state = status
                elif status != "completed" and not await run_blocking(self.accepted_recovery, run,item):
                    raise Conflict("FAX取込が要確認または失敗です。履歴を確認してください")
                elif source.get("current_order_id"):
                    wf = (await self.get(run, f"/orders/{source['current_order_id']}/workflow-v2",
                                         params={"identity_only": "true"})).json()
                    if observed_workflows is not None:
                        observed_workflows[source["current_order_id"]] = wf
                    if wf.get("state") == "confirmed":
                        state = "completed"
                    elif state not in ("awaiting_approval", "approved", "needs_correction"):
                        state = "ready"
                else:
                    raise Conflict("OCR完了FAXに対応する注文がありません")
                await run_blocking(self.set_observed, run["id"], item, state=state)
            except Conflict as exc:
                await run_blocking(self.set_observed, run["id"], item, state="blocked", decision={"message": str(exc)})
        return {"ok": True, "items": await run_blocking(self.items, run["id"])}

    async def submit(self, run, fax_id, summary, sheet=None, cell_edits=None, *, operator_review_id=None, restore_source=False):
        item = await run_blocking(self.item, run["id"], fax_id)
        if not item or not summary.strip() or len(summary) > 4000:
            raise ValueError("対象FAXと照合結果が必要です")
        if sheet is not None and cell_edits is not None:
            raise ValueError("シート全体とセル訂正は同時に指定できません")
        if restore_source and (operator_review_id is None or sheet is not None or cell_edits is not None):
            raise ValueError("正本への復元は利用者が確認案を指定してください")
        old = item["review"]
        from .business_contracts import owned
        operator_statuses = ("running", "budget_reached") if owned(run) else ("running",)
        if operator_review_id is not None and (
            run["status"] not in operator_statuses or not self.active(run)
            or item["state"] not in ("awaiting_approval", "needs_correction")
            or not old or old["id"] != operator_review_id or (cell_edits is None and not restore_source)
        ):
            raise Conflict("確認画面が古くなっています。最新の内容を開いてください")
        native = None
        if not restore_source and old and sheet is None and cell_edits is None and item["state"] in ("needs_correction", "awaiting_approval"):
            native = await self.capture(run, item, references_only=True)
            if old["native_signature"] != native["signature"] or old["revision"] != native["revision"]:
                raise Conflict("確認案の準備後に正本が変わりました。再確認してください")
            sheet = old["sheet"]
        if cell_edits is not None or restore_source:
            native = await self.capture(run, item, legacy_quantity_basis=restore_source, references_only=True)
            if old:
                if old["revision"] != native["revision"]:
                    raise Conflict("訂正準備中に正本が変わりました。再確認してください")
                if old["native_signature"] != native["signature"]:
                    # The native service produces both views from the same pinned input.
                    # Match the full original digest; never carry an approval forward.
                    if (not restore_source or native["workflow"].get("saved_sheet_id")
                            or native.get("legacy_quantity_signature") != old["native_signature"]):
                        raise Conflict("訂正準備中に正本が変わりました。再確認してください")
                if not restore_source:
                    sheet = apply_cell_edits(old["sheet"], cell_edits, operator=operator_review_id is not None)
            else:
                sheet = apply_cell_edits(native["sheet"], cell_edits)
        basis = native or await self.capture(run, item, references_only=True)
        captured = basis if sheet is None or restore_source else self.with_proposal(
            basis, sheet, operator_flags=operator_review_id is not None or bool(old and sheet is old["sheet"]))
        quantity_review = await self.quantity_review(run, item, captured)
        # An unchanged repeated request keeps the exact human review identity.
        unchanged = (old and old["signature"] == captured["signature"] and old["revision"] == captured["revision"]
                     and item["state"] in ("awaiting_approval", "approved"))
        if unchanged and not restore_source:
            return {"ok": True, "review": old, "state": item["state"]}
        if old and old.get("operator_edited") and operator_review_id is None and item["state"] == "awaiting_approval":
            raise Conflict("利用者が訂正した確認案は承認待ちです。自動で上書きできません")
        if item["state"] in ("approved", "completed"):
            raise Conflict("回答済みの確認案は変更できません")
        agent_summary = summary
        if item["state"] == "needs_correction" and not restore_source:
            fields = captured["sheet"]["fields"]
            changes = []
            for before, after in zip(basis["sheet"]["rows"], captured["sheet"]["rows"]):
                for index, field in enumerate(fields):
                    if before[index] != after[index]:
                        identity = " / ".join(str(after[fields.index(key)]) for key in ("date_mmdd", "daypart", "menu") if key in fields)
                        changes.append(f"{identity} / {field}: {before[index]!r} → {after[index]!r}")
            summary = "実データの訂正内容：\n" + ("\n".join(changes) if changes else "数量・備考の変更はありません。")
        order_id = item["snapshot"]["order_id"]
        original = await self.get(run, f"/orders/{order_id}/document")
        if hashlib.sha256(original.content).hexdigest() != item["snapshot"]["sha256"]:
            raise Conflict("取得した原本PDFが依頼対象のハッシュと一致しません")
        latest = await self.capture(run, item, references_only=True)
        if latest["revision"] != basis["revision"] or latest["signature"] != basis["signature"]:
            raise Conflict("原本取得中に正本が変わりました。訂正は保存していません")
        if unchanged:
            return {"ok": True, "review": old, "state": item["state"]}
        artifact = self.tools.artifact(run["id"], original.content, f"FAX-{fax_id}.pdf")
        review = {"id": uuid4().hex, "signature": captured["signature"], "native_signature": basis["signature"], "revision": captured["revision"],
            "summary": summary, "agent_summary": agent_summary, "sheet": captured["sheet"], "original": artifact, "order_id": order_id,
            "selected_ocr_result_id": captured["workflow"]["selected_ocr_result_id"],
            "quantity_review": quantity_review}
        if quantity_review['cell_issues']:
            review['summary'] += '\n保存は可能ですが袋詰め前に原本確認が必要です：' + json.dumps(
                quantity_review['cell_issues'], ensure_ascii=False)
        if operator_review_id is not None:
            review["operator_edited"] = True
            def save_correction():
                decision = item["decision"]
                decision_clause = "decision IS NULL" if decision is None else "decision=?"
                decision_values = () if decision is None else (json.dumps(decision, ensure_ascii=False),)
                with self.store.tx() as db:
                    result = db.execute("UPDATE fax_items SET review=?,state='awaiting_approval',decision=NULL "
                        "WHERE run_id=? AND fax_id=? AND state=? AND review=? "
                        f"AND {decision_clause} AND EXISTS "
                        "(SELECT 1 FROM runs WHERE id=? AND generation=? AND status=?)",
                        (json.dumps(review, ensure_ascii=False), run["id"], fax_id,
                         item["state"], json.dumps(old, ensure_ascii=False), *decision_values,
                         run["id"], run["generation"], run["status"]))
                    if result.rowcount != 1:
                        raise Conflict("依頼または確認案が変更されました。訂正は保存していません")
                    db.execute("INSERT INTO events(run_id,kind,payload,created) VALUES(?,?,?,?)",
                        (run["id"], "fax_operator_correction", json.dumps({"fax_id": fax_id,
                         "previous_review_id": old["id"], "previous_decision": item["decision"],
                         "review_id": review["id"]}, ensure_ascii=False), now()))
            await run_blocking(save_correction)
        else:
            await run_blocking(self.set, run["id"], fax_id, state="awaiting_approval", review=review, decision=None)
        await run_blocking(self.store.event, run["id"], "fax_review", {"fax_id": fax_id, "review_id": review["id"], "summary":summary})
        return {"ok": True, "queued_for_human": True, "review": review}

    async def quantity_review(self, run, item, captured):
        response = await self.tools.sandbox.request(run, 'hospital', 'POST',
            f"/orders/{item['snapshot']['order_id']}/workflow-v2/sheet/pre-save-status",
            body={'sheet': captured['sheet']}, authorization=self.tools.authorizations.get(run['id']))
        if not response.is_success:
            raise Conflict(f'袋詰め前の数量確認を取得できません（HTTP {response.status_code}）')
        payload = response.json()
        review = payload.get('materialization')
        if isinstance(review, dict) and review.get('error'):
            raise Conflict('袋詰め前の正本確認が必要です：' + str(review['error']))
        if (payload.get('workflow', {}).get('revision') != captured['revision']
                or not isinstance(review, dict) or type(review.get('quantity_ready')) is not bool
                or not isinstance(review.get('cell_issues'), list)
                or review['quantity_ready'] != (not review['cell_issues'])):
            raise Conflict('数量確認の版または検査結果が一致しません')
        sheet = captured['sheet']
        issues = []
        for issue in review['cell_issues']:
            row_index, column = issue.get('row_index'), issue.get('column_index')
            if (type(row_index) is not int or not 0 <= row_index < len(sheet['rows'])
                    or type(column) is not int or not 0 <= column < len(sheet['fields'])
                    or issue.get('field') != sheet['fields'][column]):
                raise Conflict('数量確認のセル位置が正本と一致しません')
            row = sheet['rows'][row_index]
            issues.append({**issue, **{key: row[sheet['fields'].index(key)]
                for key in ('date_mmdd', 'daypart', 'menu') if key in sheet['fields']},
                'label': sheet['header'][column]})
        return {**review, 'cell_issues': issues}

    def reopen_quantity(self, run, fax_id, captured, readiness):
        """Reopen only the saved, still-unconfirmed sheet whose quantities failed."""
        item = self.item(run['id'], fax_id)
        decision = (item or {}).get('decision') or {}
        if (not decision.get('approve') or item['state'] != 'approved'
                or decision.get('approved_revision') != captured['revision']
                or decision.get('native_signature') != captured['signature']
                or captured['workflow'].get('state') == 'confirmed'):
            raise Conflict('保存後に注文が変わりました。最新の原本と注文を再照合してください')
        previous = item['review']
        review = {**previous, 'id': uuid4().hex, 'revision': captured['revision'],
                  'native_signature': captured['signature'], 'signature': captured['signature'],
                  'sheet': captured['sheet'], 'quantity_review': readiness,
                  'summary': '未確定の数量を原本と照合し、訂正を反映して再承認してください。'}
        with self.store.tx() as db:
            changed = db.execute("""UPDATE fax_items SET state='awaiting_approval', review=?, decision=NULL
                WHERE run_id=? AND fax_id=? AND state='approved' AND review=? AND decision=?
                AND EXISTS (SELECT 1 FROM runs WHERE id=? AND generation=? AND status='running')""",
                (json.dumps(review, ensure_ascii=False), run['id'], fax_id,
                 json.dumps(previous, ensure_ascii=False), json.dumps(decision, ensure_ascii=False),
                 run['id'], run['generation']))
            if changed.rowcount != 1:
                raise Conflict('注文または依頼が更新されました。確認案を開き直してください')
            db.execute("INSERT INTO events(run_id,kind,payload,created) VALUES(?,?,?,?)",
                (run['id'], 'fax_quantity_reopened', json.dumps({'fax_id': fax_id, 'previous_decision': decision,
                 'review_id': review['id']}, ensure_ascii=False), now()))

    async def decide(self, run, fax_id, review_id, approve, message):
        from .business_contracts import owned
        from .business_workflow import BusinessWorkflow
        if not approve and BusinessWorkflow.fax_review_only(run):
            raise Conflict("追加AIなしで開いた依頼です。シートを直接訂正してください")
        available = run["status"] == "running"
        if BusinessWorkflow.budget_paused(run):
            available = approve and owned(run) and run["status"] == "budget_reached"
        if not available or not self.active(run):
            raise Conflict("この依頼は回答を受け付けていません")
        item = await run_blocking(self.item, run["id"], fax_id)
        if not item or not item["review"] or item["review"]["id"] != review_id:
            raise Conflict("確認画面が古くなっています。最新の内容を開いてください")
        decision = {"review_id": review_id, "approve": approve, "message": message}
        if item["decision"] and all(item["decision"].get(k) == v for k, v in decision.items()):
            return {"ok": True, "replayed": True}
        if item["state"] != "awaiting_approval":
            raise Conflict("この確認には既に回答済みです")
        basis = await self.capture(run, item, references_only=True)
        current = self.with_proposal(basis, item["review"]["sheet"], operator_flags=True)
        if approve and any(not entry.get("confirmed_blank") and not str(
                current["sheet"]["rows"][entry["row_index"]][entry["col_index"]] or "").strip()
                for entry in current["sheet"].get("quantity_ocr_review", [])):
            raise Conflict("原本と照合して数量を入力するか空欄を確認し、確認案に訂正を反映してから確定してください")
        latest = await run_blocking(self.store.get, run["id"])
        if latest["generation"] != run["generation"] or latest["status"] != run["status"]:
            raise Conflict("依頼は停止されました")
        if current["signature"] != item["review"]["signature"] or current["revision"] != item["review"]["revision"] or basis["signature"] != item["review"]["native_signature"] or basis["revision"] != current["revision"]:
            await run_blocking(self.set, run["id"], fax_id, state="ready", review=None, decision=None)
            raise Conflict("確認後に内容・版が変わりました。再確認が必要です")
        if not approve and not message.strip():
            raise ValueError("訂正してほしい箇所を入力してください")
        decision["approved_revision"] = current["revision"]
        decision["native_signature"] = basis["signature"]
        await run_blocking(self.set, run["id"], fax_id, state="approved" if approve else "needs_correction", decision=decision)
        await run_blocking(self.store.event, run["id"], "fax_decision", {"fax_id": fax_id, **decision})
        return {"ok": True}

    async def gate(self, run, name, args):
        from .catalog import OWNER_INPUT_OPERATIONS
        if name in OWNER_INPUT_OPERATIONS:
            from .business_contracts import require_server
            require_server(run,name)
            return
        if not self.active(run):
            return
        await self.initialize(run)
        items = await run_blocking(self.items, run["id"])
        from .catalog import OPERATIONS
        op = OPERATIONS[name]
        if op.method == "GET":
            if name.startswith("hospital_export_") and str(args.query.get("order_id")) not in {str(x["snapshot"].get("order_id")) for x in items if x["snapshot"].get("order_id")} :
                raise Conflict("帳票は対象FAXの注文IDを一件ずつ指定してください")
            return
        if op.domain != "hospital" or name == "hospital_upload_fax":
            raise Conflict("選択した定型業務の対象外です")
        fax_id, order_id = args.ids.get("uploaded_pdf_id"), args.ids.get("order_id")
        item = next((x for x in items if (fax_id is not None and str(fax_id) == x["fax_id"]) or
                     (order_id is not None and str(order_id) == str(x["snapshot"].get("order_id")))), None)
        if not item:
            raise Conflict("依頼開始時に取得したFAXの対象外です")
        basis = None
        if item["state"] == "approved" and order_id is not None:
            basis = await self.capture(run, item, references_only=True)
            wf = basis["workflow"]
            if wf["revision"] != item["decision"].get("approved_revision") or basis["signature"] != item["decision"].get("native_signature"):
                await run_blocking(self.set, run["id"], item["fax_id"], state="ready", review=None, decision=None)
                raise Conflict("承認後に業務の版が変わりました。再確認が必要です")
        else:
            await self.current_source(run, item)
        if name == "hospital_start_fax" and args.body != {"sha256": item["snapshot"]["sha256"]}:
            raise Conflict("依頼対象の原本ハッシュが必要です")
        if run.get("task_id")=="hospital_review_faxes" and name in ("hospital_accept_recognition","hospital_retry_fax"):
            return  # Exact recovery inputs require the separate TaskFlow human approval.
        if name in ("hospital_accept_recognition", "hospital_review_sheet", "hospital_save_sheet", "hospital_bag_order", "hospital_confirm_order"):
            if item["state"] != "approved" or not item["review"]:
                raise Conflict("このFAXの利用者承認が必要です。エージェント自身は承認できません")
            if name == "hospital_accept_recognition":
                raise Conflict("認識失敗の復旧は個別確認が必要です。この承認は数量シートの確定専用です")
            if name in ("hospital_review_sheet", "hospital_save_sheet") and args.body.get("sheet") != item["review"]["sheet"]:
                raise Conflict("承認された数量シートと変更内容が一致しません")
            if basis is None:
                raise Conflict("承認された注文IDが必要です")
            current = basis
            if not wf.get("saved_sheet_id") or name in ("hospital_review_sheet", "hospital_save_sheet"):
                current = self.with_proposal(basis, item["review"]["sheet"], operator_flags=True)
            if current["signature"] != item["review"]["signature"]:
                await run_blocking(self.set, run["id"], item["fax_id"], state="ready", review=None, decision=None)
                raise Conflict("承認後に原本・採用OCR・数量が変わりました。再承認が必要です")

    async def after_write(self, run, name, args, receipt):
        if self.active(run) and name=="hospital_retry_fax":
            item=await run_blocking(self.item, run["id"], str(args.ids["uploaded_pdf_id"]))
            if item:
                snap={**item["snapshot"],"order_id":None,"document_id":None}
                await run_blocking(self.set, run["id"],item["fax_id"],snapshot=snap,state="processing",review=None,decision=None)
            return
        if not self.active(run) or "order_id" not in args.ids:
            return
        item = await run_blocking(self.for_order, run["id"], args.ids["order_id"])
        if not item or item["state"] != "approved":
            return
        from .catalog import OPERATIONS
        basis = await self.capture(run, item, references_only=True)
        current = basis if name in ("hospital_save_sheet", "hospital_bag_order", "hospital_confirm_order") else self.with_proposal(basis, item["review"]["sheet"], operator_flags=True)
        if OPERATIONS[name].versioned:
            owned = receipt.get("workflow", receipt)
            expected = owned.get("revision") if isinstance(owned, dict) else None
            if type(expected) is not int or expected < item["decision"]["approved_revision"]:
                raise Conflict("業務APIの操作後の版を照合できません")
        else:
            expected = item["decision"]["approved_revision"]
        if current["revision"] != expected:
            await run_blocking(self.set, run["id"], item["fax_id"], state="ready", review=None, decision=None)
            raise Conflict("承認した操作の間に業務の版が変わりました。再確認が必要です")
        if current["signature"] != item["review"]["signature"]:
            await run_blocking(self.set, run["id"], item["fax_id"], state="ready", review=None, decision=None)
            raise Conflict("承認した内容と保存結果が一致しません。再確認が必要です")
        decision = {**item["decision"], "approved_revision": current["revision"], "native_signature": basis["signature"]}
        await run_blocking(self.set, run["id"], item["fax_id"], decision=decision)

    def finish_gate(self, run_id, artifact_ids):
        run = self.store.get(run_id)
        if not self.active(run):
            return
        with self.store.read() as db:
            if not db.execute("SELECT 1 FROM fax_batches WHERE run_id=?", (run_id,)).fetchone():
                raise Conflict("未処理FAXを取得していません")
            rows = db.execute("SELECT rowid,request,result FROM commands WHERE run_id=? AND status='done'", (run_id,)).fetchall()
        for item in self.items(run_id):
            if item["state"] != "completed" or not item["decision"] or not item["decision"].get("approve"):
                raise Conflict("未確定または未承認のFAXが残っています")
            confirms = [row["rowid"] for row in rows if json.loads(row["request"])["name"] == "hospital_confirm_order" and
                str(json.loads(row["request"])["arguments"].get("parameters", {}).get("ids", {}).get("order_id")) == str(item["snapshot"]["order_id"]) and json.loads(row["result"]).get("ok")]
            if not confirms:
                raise Conflict("対象FAXの確定実行の証跡がありません")
            for name in ("hospital_export_labels", "hospital_export_delivery_notes", "hospital_export_aggregate"):
                if not any(row["rowid"] > max(confirms) and json.loads(row["request"])["name"] == name and
                    str(json.loads(row["request"])["arguments"].get("parameters", {}).get("query", {}).get("order_id")) == str(item["snapshot"]["order_id"]) and
                    json.loads(row["result"]).get("artifact", {}).get("id") in artifact_ids for row in rows):
                    raise Conflict("対象FAXの確定後帳票が揃っていません")
