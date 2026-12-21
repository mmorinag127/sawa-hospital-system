"""Order lifecycle shared by commands, reference checks and screen projection."""
from dataclasses import dataclass

from src.models.order_sheet_draft import OrderSheetDraft


@dataclass(frozen=True, slots=True)
class OrderSource:
    order_id: str
    evidence_id: str | None
    draft_id: str | None
    snapshot_id: str | None

    @classmethod
    def selected(cls, order_id, workflow):
        if workflow is None:
            return cls(order_id, None, None, None)
        if workflow.order_id != order_id:
            raise ValueError("workflow_order_mismatch")
        return cls(order_id, workflow.evidence_run_id, workflow.draft_id, workflow.confirmed_snapshot_id)

    def draft(self, session):
        if not self.draft_id:
            return None
        row = session.get(OrderSheetDraft, self.draft_id)
        return row if row is not None and row.order_id == self.order_id else None

    def lineage(self, meta):
        return {"selected_ocr_result_id": self.evidence_id, "saved_sheet_id": self.draft_id,
                "confirmed_snapshot_id": self.snapshot_id, "bagging_result_id": meta.get("bagging_result_id"),
                "output_bundle_id": meta.get("output_bundle_id")}

    def recovered_state(self, meta, *, confirmed_id, context_ready, previous):
        # Only legacy records enter this path. A partial artifact is never proof.
        if self.snapshot_id or confirmed_id:
            return "confirmed"
        for key, step in (("output_bundle", "output_review"), ("bagging_result", "bagging_ready")):
            if str(meta.get(key + "_id") or "").strip() and isinstance(meta.get(key), dict):
                return step
        if self.draft_id:
            return "sheet_saved"
        if self.evidence_id:
            return "ocr_selected"
        return "context_confirmed" if context_ready else previous or "uploaded"


@dataclass(frozen=True, slots=True)
class Phase:
    screen: int
    scope: str
    ui: tuple[str, str | None] | None = None
    evidence: bool = False
    sheet: bool = False
    bagging: bool = False
    review: bool = False
    confirmed: bool = False


_CONTEXT = Phase(1, "summary")
_PHASES = {
    "context_confirmed": Phase(1, "summary", ("施設・週次・テンプレートが確定しました", "run_ocr")),
    "uploaded": Phase(1, "summary", ("PDFから施設・週次を確認してください", "confirm_context")),
    "ocr_completed": Phase(2, "ocr", ("OCR結果が作成されました。正解OCRを一つ選択してください", "select_ocr")),
    "ocr_selected": Phase(3, "sheet", ("正解OCRが選択されました", "edit_sheet"), evidence=True),
    "sheet_saved": Phase(4, "output", ("シートが保存されました", "run_bagging"), evidence=True, sheet=True),
    "bagging_ready": Phase(4, "output", ("袋分け結果を確認してください", "confirm_bagging"), evidence=True, sheet=True, bagging=True),
    "bagging_confirmed": Phase(4, "output"),
    "output_review": Phase(4, "output", ("出力内容を確認してください", "final_confirm"), evidence=True, sheet=True, bagging=True, review=True),
    # A confirmed order verifies the sealed snapshot instead of the editable draft.
    "confirmed": Phase(4, "output", ("注文が確定されました", None), evidence=True, confirmed=True),
}


def phase(state):
    return _PHASES.get(str(state or "").strip(), _CONTEXT)


def present(payload):
    current = phase(payload.get("state"))
    payload["navigation"] = {"step": current.screen, "scope": current.scope}
    return payload


_WORKFLOW_STATE_UI = {name: item.ui for name, item in _PHASES.items() if item.ui is not None}


def transition(workflow, step, headline, action):
    """The only writer for stage, operator guidance and next action."""
    workflow.state, workflow.headline, workflow.primary_action = step, headline, action
