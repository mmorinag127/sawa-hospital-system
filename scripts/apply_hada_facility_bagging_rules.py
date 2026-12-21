"""Inspect local facility master or FacilityConfig JSON. Write only with --apply."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys
import unicodedata

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from src.services.separate_sauce_policy import SEPARATE_SAUCE_FACILITIES as TARGETS, SEPARATE_SAUCE_SPECS
from src.services.config_validator import (
    _validate_bagging_exceptions,
    validate_facility_master,
)

TEMPLATE = Path(__file__).resolve().parents[1] / "backend/src/data/facility_master.template.json"


def _load_validated_rules(template_path: Path = TEMPLATE) -> dict[str, list[dict]]:
    master = json.loads(template_path.read_text(encoding="utf-8"))
    master_errors = validate_facility_master(master)["errors"]
    if master_errors:
        raise ValueError("; ".join(master_errors))
    rules = {
        fac["facility_id"]: [
            r
            for r in fac.get("bagging_exceptions", [])
            if isinstance(r, dict) and r.get("type") == "separate_sauce_components"
        ]
        for fac in master.get("facilities", [])
        if isinstance(fac, dict) and fac.get("facility_id") in TARGETS
    }
    for fid in sorted(TARGETS):
        if fid not in rules:
            raise ValueError(f"{fid}: missing from template")
        errors: list[str] = []
        _validate_bagging_exceptions(
            {"facility_id": fid, "bagging_exceptions": rules[fid]},
            f"template.{fid}",
            errors,
        )
        if errors:
            raise ValueError("; ".join(errors))
        patterns = {
            "".join(unicodedata.normalize("NFKC", r["menu_pattern"]).split())
            for r in rules[fid]
        }
        if len(rules[fid]) != len(SEPARATE_SAUCE_SPECS) or len(patterns) != len(SEPARATE_SAUCE_SPECS):
            raise ValueError(f"{fid}: template must define exact 5 distinct separate-sauce rules")
    return rules


def _patch_config(config: dict, fid: str | None, rules: dict[str, list[dict]]) -> None:
    if isinstance(config, dict) and "facility_id" in config and config["facility_id"] != fid:
        raise ValueError(f"{fid}: conflicting facility_id {config.get('facility_id')}")
    if fid not in TARGETS:
        if (
            isinstance(config, dict)
            and isinstance(config.get("bagging_exceptions"), list)
            and any(
                isinstance(r, dict) and r.get("type") == "separate_sauce_components"
                for r in config["bagging_exceptions"]
            )
        ):
            raise ValueError(f"{fid}: separate_sauce_components is only allowed for FAC00004 or FAC00014")
        return
    if not isinstance(config, dict):
        raise ValueError(f"{fid}: invalid config_json or conflicting facility_id")
    existing = config.get("bagging_exceptions", [])
    if not isinstance(existing, list):
        raise ValueError(f"{fid}: invalid bagging_exceptions")
    config["bagging_exceptions"] = [
        r for r in existing
        if not (isinstance(r, dict) and r.get("type") == "separate_sauce_components")
    ] + deepcopy(rules[fid])
    errors: list[str] = []
    _validate_bagging_exceptions(config, str(fid), errors, facility_id=fid)
    if errors:
        raise ValueError("; ".join(errors))


def _patch_facility_entry(entry: dict, fid: str | None, rules: dict[str, list[dict]]) -> None:
    if "facility_id" in entry and entry["facility_id"] != fid:
        raise ValueError(f"{fid}: conflicting facility_id {entry.get('facility_id')}")
    if "config_json" in entry:
        _patch_config(entry["config_json"], fid, rules)
        if "bagging_exceptions" in entry:
            _patch_config(entry, fid, rules)
    else:
        _patch_config(entry, fid, rules)
    version_lists = (
        (entry.get("versions"),)
        if not isinstance(entry.get("config_json"), dict)
        else (entry.get("versions"), entry["config_json"].get("versions"))
    )
    for versions in version_lists:
        if not isinstance(versions, list):
            continue
        for version in versions:
            if isinstance(version, dict) and isinstance(version.get("facility"), dict):
                _patch_facility_entry(version["facility"], fid, rules)


def patch_snapshot(snapshot: dict, *, template_path: Path = TEMPLATE) -> dict:
    result = deepcopy(snapshot)
    rules = _load_validated_rules(template_path)
    for facility in result.get("facilities", [result]):
        if not isinstance(facility, dict):
            continue
        _patch_facility_entry(facility, facility.get("facility_id"), rules)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    original = json.loads(args.snapshot.read_text(encoding="utf-8"))
    updated = patch_snapshot(original)
    if original == updated:
        print("No changes")
        return
    for before, after in zip(original.get("facilities", [original]), updated.get("facilities", [updated])):
        if before != after:
            print(after["facility_id"], "apply" if args.apply else "dry-run", "5 separate sauce rules")
    if args.apply:
        args.snapshot.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
