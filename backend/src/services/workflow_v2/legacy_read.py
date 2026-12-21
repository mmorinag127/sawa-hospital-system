"""Read historical order states without changing stored references."""

_WORKFLOW_V2_LEGACY_STATES = {
    "apply_ready",
    "draft_ready",
    "draft_blocked",
    "review_required",
    "evidence_ready",
    "semantic_shell_only",
    "identity_choice_required",
    "layout_choice_required",
    "recovery_required",
    "rerun_in_progress",
    "rerun_failed_keep_current",
}


def recovered_state(source, meta, *, confirmed_id, context_ready, previous):
    # Only legacy records enter this path. A partial artifact is never proof.
    if source.snapshot_id or confirmed_id:
        return "confirmed"
    for key, step in (("output_bundle", "output_review"), ("bagging_result", "bagging_ready")):
        if str(meta.get(key + "_id") or "").strip() and isinstance(meta.get(key), dict):
            return step
    if source.draft_id:
        return "sheet_saved"
    if source.evidence_id:
        return "ocr_selected"
    return "context_confirmed" if context_ready else previous or "uploaded"
