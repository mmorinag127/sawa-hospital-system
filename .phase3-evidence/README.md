Phase 3 other-services split

Base: 0b2e7d75bdc3e64994cbe40732514e234b864e78
Branch: phase3/other-services-split

Static-only validation is recorded in static.log. No pytest, build, CI, push or deploy was run.
files.txt lists every changed production/test file and its line count.
check.py validates facade symbol exports, package import DAG, real function inspect.getsource and compilation.
parity.py compares every original function/class AST with its new owner, normalizing only explicit live-state qualification.

Updated tests:
- test_order_output_isolation.py: scans facade plus output package; normalizes state.OUTPUT_DIR for its isolated AST evaluation.
- test_output_read_import_policy.py: scans output package for moved definitions; leaves other module sources unchanged.
- test_stg_ocr_verification_quad.py: scans workflow_v2 package for response contract.
- test_stg_recognition_review_verification.py: scans workflow_v2 package for scoped retrieval contract.
- test_menu_normalization_import.py: follows direct normalization aliases into menu/state.py.
- test_runtime_schema_mutation_guard.py: scans all three packages alongside original flat services.
- test_modernization_menu_owner_session.py: scans workflow_v2 package for explicit session forwarding.

Six additional candidates inspected:
- test_inspection_demand_read.py: reads historical git source and current function exports; unchanged.
- test_modernization_geometry_diagnostic_sources.py: parses diagnostic scripts, not these service sources; unchanged.
- test_modernization_menu_owner_session.py: directly reads workflow facade source; updated as above.
- test_workflow_demand_parity.py: scans parity script, not these service sources; unchanged.
- test_snapshot_serialization_db_free.py: scans snapshot/contact-sheet modules; unchanged.
- test_output_menu_metadata_validation.py: inspect.getsource on the real reexported function remains supported; unchanged.

Coordinator-owned source scanners requiring integration updates (not edited):
- test_workflow_recorded_job_status.py:50-52 directly expects _serialize_workflow in old workflow facade.
- test_order_workflow_revision_contract.py:200,300,309,319,338,350,381 directly scans workflow facade source.
- test_ocr_read_projection_ownership.py:244-245 pins call counts to old flat service filenames; new package ownership requires coordinator review.

Mutable module globals:
- output/state.py owns OUTPUT_DIR and all constants/caches. Functions resolve OUTPUT_DIR via state.OUTPUT_DIR; facade live_attrs points to this owner. DATA_DIR parents adjusted to preserve original backend/src/data path.
- menu/state.py owns _MENU_SCHEMA_INITIALIZED and _MENU_SCHEMA_LOCK. Schema reads/writes state._MENU_SCHEMA_INITIALIZED; facade live_attrs points to owner.
- workflow_v2/commands.py owns ContextVars and workflow constants. AST found no reassigned module scalar globals requiring additional live_attrs; shared objects are imported by identity.

Unmodified: _compat_facade.py and order_service.py.
