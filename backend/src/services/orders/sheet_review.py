"""Shared operator-facing review reason messages."""




_REVIEW_REASON_MESSAGES: dict[str, str] = {
    "weekly_menu_missing": "対象週の月次メニューが未登録です。",
    "monthly_menu_object_missing": "対象月の月次メニュー本体が見つかりません。",
    "menu_entries_missing": "対象週のメニュー行が不足しています。",
    "monthly_menu_facility_scope_missing": "対象施設向けのメニュー行が不足しています。",
    "monthly_menu_lookup_failed": "月次メニュー照合で内部エラーが発生しました。",
    "week_unresolved": "週情報が確定していません。",
    "sheet_fields_not_found": "シート列の割り当てが不足しています。",
    "sheet_fields_duplicate": "シート列の割り当てが重複しています。",
    "sheet_template_field_invalid": "施設テンプレートの列定義に不整合があります。",
    "sheet_quantity_columns_missing": "数量列が見つかりませんでした。",
    "sheet_quantity_column_unmapped": "数量列の一部がシート列へ対応付けできていません。",
    "sheet_week_dates_incomplete": "週の日付が揃っていません。",
    "week_menu_date_mismatch": "週メニューの日付とOCR結果が一致していません。",
    "sheet_date_mismatch": "シートの日付列に不一致があります。",
    "sheet_canonical_mismatch": "メニューと数量の並びに不一致があります。",
    "sheet_suspicious_blank_row": "空行の位置が不自然です。",
    "sheet_structural_projection_corrupted": "OCR表の列射影が壊れており、日付・区分・献立の対応が信用できません。",
    "draft_newer_than_lines": "保存済みの下書きが現在の明細より新しい状態です。",
    "auto_apply_blocked": "自動反映は監査または検証で保留されています。",
    "draft_rows_empty": "保存済みの下書きに行がありません。",
    "rows_empty": "シートに行がありません。",
    "ocr_review_required": "OCR結果の確認が必要です。",
    "ocr_table_fallback": "暫定OCRテーブルを表示しています。",
    "reparse_stale": "再解析ジョブが停止しているため、再実行が必要です。",
    "sheet_order_lines_suppressed_reparse_failed": "失敗した再解析の明細は採用せず、OCRの下書きを表示しています。",
    "sheet_structural_projection_requires_review": "広範囲の数量投影が必要だったため、自動反映を止めています。",
    "sheet_payload_mapping_blocked_unresolved_template": "テンプレートまたは数量列対応が未解決のため、OCR数量をシートへ投影していません。",
    "sheet_payload_mapping_blocked_numeric_review_required": "数量OCRの信頼度が低いため、自動投影を止めています。",
    "sheet_payload_mapping_low_confidence": "数量OCRの信頼度が低いため、候補値として表示しています。確認してから反映してください。",
    "ocr_evidence_recovery_required": "OCR成果物が不足しているため、まず復旧が必要です。",
    "template_resolution_blocked": "施設テンプレートの判定が不安定なため、先に確認が必要です。",
    "template_mismatch": "OCRが選んだテンプレートと施設設定が一致していません。",
    "template_confidence_low": "施設テンプレートの判定信頼度が低いため、自動採用を止めています。",
}


def _review_reason_message(code: object) -> str:
    normalized = str(code or "").strip()
    if not normalized:
        return ""
    return _REVIEW_REASON_MESSAGES.get(normalized, normalized.replace("_", " "))


def _review_reason_details(codes: list[str] | None, *, severity: str) -> list[dict[str, str]]:
    details: list[dict[str, str]] = []
    seen: set[str] = set()
    for code in codes or []:
        normalized = str(code or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        details.append(
            {
                "code": normalized,
                "message": _review_reason_message(normalized),
                "severity": severity,
            }
        )
    return details
