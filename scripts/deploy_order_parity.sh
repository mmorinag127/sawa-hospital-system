# Shared by both deployment stages, including checks against the previous Web revision.
fetch_order_json() {
  curl --compressed -sS "$@"
}

normalize_workflow_v2_json() {
  jq -eSs '
    if length != 1 or (.[0] | type) != "object" then error("expected one workflow object") else .[0] end |
    walk(
      if type == "object" then
        (if has("overlay_url") then .overlay_url = "<signed-url>" else . end)
        | (if has("preview_url") then .preview_url = "<signed-url>" else . end)
        | (if has("pdf_url") then .pdf_url = "<signed-url>" else . end)
        | (if has("sheet_review_base_url") then .sheet_review_base_url = "<signed-url>" else . end)
        | (if has("context_suggestion") and (.context_suggestion | type) == "object" and (.context_suggestion | has("created_at")) then .context_suggestion.created_at = "<timestamp>" else . end)
      else
        .
      end
    )
  ' "$1"
}

compare_workflow_v2_json() (
  local tmp
  tmp="$(mktemp -d)" || return 1
  trap 'rm -f "$tmp/worker" "$tmp/web"; rmdir "$tmp"' EXIT
  normalize_workflow_v2_json "$1" >"$tmp/worker" &&
    normalize_workflow_v2_json "$2" >"$tmp/web" &&
    cmp -s "$tmp/worker" "$tmp/web"
)
