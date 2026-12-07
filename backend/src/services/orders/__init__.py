"""Hospital order service implementation.

Internal import layers, from lowest to highest:
    primitives, sheet_review
    order_config, sheet_cells
    menu_position
    geometry, runtime
    hakodate, pipeline_payload, revisions
    projection, repository
    daily_outputs, drafts, ingest
    current_sheet
    hakodate_assignment, reparse_quality, selection
    reparse_prompts, workflow
    confirmation, llm_review, previews
    review_apply
    reparse

Import the order_service facade when patching shared bindings.
"""
