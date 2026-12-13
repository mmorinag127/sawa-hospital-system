"""Reclaim only published weekly copies. Never force-disconnect a database."""
from contextlib import ExitStack, closing
import hashlib
import re
import uuid
from urllib.parse import urlsplit

from google.api_core.exceptions import NotFound
from psycopg2 import sql

from src import staging_data as datasets
from src.services import staging_copy_refresh_service as refresh

AUTO = re.compile(r"replay-auto-[0-9a-f]{32}")
PIN_COOKIE = "__Host-sawa_copy_pin"
BUCKETS = {"order": "sawahospitalsystem-stg-raw", "shift": "sawahospitalsystem-shift-stg",
           "school-lunch": "sawahospitalsystem-school-lunch-stg-ocr"}
INSTANCES = {"order": "orders-stg", "shift": "shift-stg", "school-lunch": "school-lunch-stg"}


@refresh.retry_registry_update
def update_selection(identity, token, old_token):
    # Selection and retirement use the same registry generation. Neither can
    # commit a stale decision after the other one has succeeded.
    registry, generation = datasets.read_registry()
    pins = registry.setdefault("selection_pins", {})
    if token:
        if not AUTO.fullmatch(identity) or identity not in registry["snapshots"]:
            raise datasets.DatasetUnavailable("copy_retired")
        key = hashlib.sha256(token.encode()).hexdigest()
        now = refresh.now().timestamp()
        from src.services.portal_session_service import configured_seconds
        idle = configured_seconds("PORTAL_SESSION_IDLE_SECONDS")
        if token == old_token:
            pin = pins.get(key)
            if not pin or pin["dataset"] != identity:
                raise datasets.DatasetUnavailable("copy_selection_changed")
            if pin["expires"] > now + idle - 60:
                return
        pins[key] = {"dataset": identity, "expires": now + idle}
    if old_token and old_token != token:
        pins.pop(hashlib.sha256(old_token.encode()).hexdigest(), None)
    refresh.write_registry(registry, generation)


def select(request, response, identity):
    old = request.cookies.get(PIN_COOKIE, "")
    token = uuid.uuid4().hex if AUTO.fullmatch(identity) else ""
    if token or old:
        update_selection(identity, token, old)
        if token:
            response.set_cookie(PIN_COOKIE, token, secure=True, httponly=True, samesite="strict")
        else:
            response.delete_cookie(PIN_COOKIE, secure=True, httponly=True, samesite="strict")


def _live_pins(registry):
    now = refresh.now().timestamp()
    return {key: pin for key, pin in registry.get("selection_pins", {}).items()
            if pin["expires"] > now and pin["dataset"] in registry["snapshots"]}


def candidates(registry, config):
    protected = {registry["active"]}
    protected.update(pin["dataset"] for pin in _live_pins(registry).values())
    protected.update(e["snapshot"]["id"] for e in config["components"].values() if e.get("mode") == "retain")
    entries = registry["snapshots"]
    for entry in entries.values():
        protected.update(entry.get("dependencies", []))
    weekly = sorted((key for key in entries if AUTO.fullmatch(key) and entries[key].get("scheduled") is True),
                    key=lambda key: entries[key]["snapshot_at"], reverse=True)
    return [key for key in weekly[3:] if key not in protected]


def _remove(identity, entry, config, retire):
    from google.cloud import storage
    from src.services import staging_copy_refresh_engine as engine
    if not refresh.job_runtime() or not AUTO.fullmatch(identity) or entry.get("scheduled") is not True:
        raise refresh.RefreshError("retention_invalid_source")
    path = f"stg-replay/{identity}/manifests/{entry['sha256']}.json"
    if entry["uri"] != f"gs://{BUCKETS['order']}/{path}":
        raise refresh.RefreshError("retention_invalid_manifest")
    manifest = datasets._read_manifest(entry["uri"], entry["sha256"])
    if manifest["id"] != identity or manifest.get("retained_components"):
        raise refresh.RefreshError("retention_shared_database")
    client = storage.Client()
    objects = set()
    with ExitStack() as stack:
        targets = []
        for feature, bucket in BUCKETS.items():
            component = manifest["components"][feature]
            database = component["database"]
            if not re.fullmatch("sawa_replay_" + identity.removeprefix("replay-auto-")[:24] + "_[0-9a-f]{8}", database):
                raise refresh.RefreshError("retention_database_mismatch")
            dest = config["components"][feature]
            uri, _, _ = engine.runtime_source(dest["destination_service"])
            db = engine._database(uri, "stg")
            if (db["instance"] != "sawahospitalsystem:asia-northeast2:" + INSTANCES[feature]
                    or dest["destination_bucket"] != bucket):
                raise refresh.RefreshError("retention_target_mismatch")
            port = stack.enter_context(engine._proxy(db))
            conn = stack.enter_context(closing(engine._connect(db, port, readonly=False)))
            conn.autocommit = True
            cursor = stack.enter_context(conn.cursor())
            cursor.execute("SELECT 1 FROM pg_stat_activity WHERE datname = %s", (database,))
            if cursor.fetchone():
                return False
            targets.append((cursor, database))
            for _, proof in component["objects"].items():
                parsed = urlsplit(proof["uri"])
                if (parsed.scheme != "gs" or parsed.netloc != bucket or not re.fullmatch(
                        f"/stg-replay/{identity}/[0-9a-f]{{32}}/{feature}/objects/[0-9a-f]{{64}}", parsed.path)):
                    raise refresh.RefreshError("retention_object_mismatch")
                objects.add((bucket, parsed.path[1:], int(proof["generation"])))
        if not retire():
            return False
        for cursor, database in targets:
            cursor.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)))
    for bucket, key, generation in objects:
        try:
            client.bucket(bucket).blob(key).delete(if_generation_match=generation)
        except NotFound:
            pass
    return True


def _remove_manifests(identity, entry):
    if not AUTO.fullmatch(identity) or not entry.get("scheduled") or not re.fullmatch("[0-9a-f]{64}", entry["sha256"]):
        raise refresh.RefreshError("retention_invalid_manifest")
    from google.cloud import storage
    client = storage.Client()
    path = f"stg-replay/{identity}/manifests/{entry['sha256']}.json"
    for bucket in BUCKETS.values():
        blob = client.bucket(bucket).blob(path)
        try:
            blob.reload()
            blob.delete(if_generation_match=int(blob.generation))
        except NotFound:
            pass


@refresh.retry_registry_update
def _record_progress(identity, entry, *, complete=False):
    registry, generation = datasets.read_registry()
    if registry["retiring"].get(identity) != entry or identity in registry["snapshots"]:
        raise refresh.RefreshError("retention_state_changed")
    if complete:
        del registry["retiring"][identity]
    else:
        registry["retiring"][identity]["objects_removed"] = True
    refresh.write_registry(registry, generation)


@refresh.retry_registry_update
def _finish(published):
    current, generation = datasets.read_registry()
    if current["refresh"]["dataset"] == published:
        current["selection_pins"] = _live_pins(current)
        current["refresh"]["retention_complete"] = True
        refresh.write_registry(current, generation)


def cleanup(config, published):
    if not refresh.job_runtime() or not AUTO.fullmatch(published):
        raise refresh.RefreshError("retention_requires_staging_job")
    registry, _ = datasets.read_registry()
    if registry["refresh"]["phase"] != "succeeded" or registry["active"] != published:
        raise refresh.RefreshError("retention_requires_success")
    work = dict(registry.get("retiring", {}))
    work.update({key: registry["snapshots"][key] for key in candidates(registry, config)})
    for identity, entry in work.items():
        @refresh.retry_registry_update
        def retire(identity=identity, entry=entry):
            current, generation = datasets.read_registry()
            if (current["active"] != published or identity == published
                    or current["refresh"]["phase"] != "succeeded"):
                return False
            if current.get("retiring", {}).get(identity) == entry:
                return identity not in current["snapshots"]
            if (identity not in candidates(current, config) or current["snapshots"][identity] != entry):
                return False
            current.setdefault("retiring", {})[identity] = current["snapshots"].pop(identity)
            refresh.write_registry(current, generation)
            return True

        if not entry.get("objects_removed"):
            if not _remove(identity, entry, config, retire):
                continue
            _record_progress(identity, entry)
            entry = {**entry, "objects_removed": True}
        if retire(identity, entry):
            _remove_manifests(identity, entry)
            _record_progress(identity, entry, complete=True)
    _finish(published)
