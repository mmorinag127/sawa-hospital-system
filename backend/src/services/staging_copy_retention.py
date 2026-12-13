"""Reclaim only published weekly copies. Never force-disconnect a database."""
from contextlib import ExitStack, closing
import hashlib
import json
import re
import uuid
from urllib.parse import urlsplit

from google.api_core.exceptions import NotFound, PreconditionFailed
from psycopg2 import sql

from src import staging_data as datasets
from src.services import staging_copy_refresh_service as refresh

AUTO = re.compile(r"replay-auto-[0-9a-f]{32}")
PIN_COOKIE = "__Host-sawa_copy_pin"
BUCKETS = {"order": "sawahospitalsystem-stg-raw", "shift": "sawahospitalsystem-shift-stg",
           "school-lunch": "sawahospitalsystem-school-lunch-stg-ocr"}
INSTANCES = {"order": "orders-stg", "shift": "shift-stg", "school-lunch": "school-lunch-stg"}


def change_pin(identity, *, add=None, release=None, retire=False):
    # One CAS record per dataset serializes new browser selections with retirement.
    if not AUTO.fullmatch(identity):
        raise datasets.DatasetUnavailable("not_automatic")
    blob = refresh._blob("pins/" + identity + ".json")
    for _ in range(4):
        try:
            try:
                blob.reload()
                generation = int(blob.generation)
                value = json.loads(blob.download_as_bytes(if_generation_match=generation))
            except NotFound:
                generation, value = 0, {"pins": [], "retired": False}
            if value["retired"]:
                if add:
                    raise datasets.DatasetUnavailable("copy_retired")
                return True
            pins = set(value["pins"])
            if retire and pins:
                return False
            if add:
                pins.add(add)
            if release:
                pins.discard(release)
            blob.upload_from_string(json.dumps({"pins": sorted(pins), "retired": retire}),
                                    content_type="application/json", if_generation_match=generation)
            return True
        except PreconditionFailed:
            continue
    raise datasets.DatasetUnavailable("copy_selection_changed")


def select(request, response, identity):
    old = request.cookies.get(PIN_COOKIE, "")
    if AUTO.fullmatch(identity):
        token = uuid.uuid4().hex
        change_pin(identity, add=hashlib.sha256(token.encode()).hexdigest())
        response.set_cookie(PIN_COOKIE, identity + "." + token, secure=True, httponly=True, samesite="strict")
    elif old:
        response.delete_cookie(PIN_COOKIE, secure=True, httponly=True, samesite="strict")
    previous, _, token = old.partition(".")
    if AUTO.fullmatch(previous) and re.fullmatch("[0-9a-f]{32}", token):
        change_pin(previous, release=hashlib.sha256(token.encode()).hexdigest())


def candidates(registry, config):
    protected = {registry["active"]}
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
    # Keep the control manifest until every dependent object has been reclaimed.
    for bucket in reversed(list(BUCKETS.values())):
        blob = client.bucket(bucket).blob(path)
        try:
            blob.reload()
            blob.delete(if_generation_match=int(blob.generation))
        except NotFound:
            pass
    return True


def cleanup(config, published):
    if not refresh.job_runtime() or not AUTO.fullmatch(published):
        raise refresh.RefreshError("retention_requires_staging_job")
    registry, _ = datasets.read_registry()
    if registry["refresh"]["phase"] != "succeeded" or registry["active"] != published:
        raise refresh.RefreshError("retention_requires_success")
    work = dict(registry.get("retiring", {}))
    work.update({key: registry["snapshots"][key] for key in candidates(registry, config)})
    for identity, entry in work.items():
        def retire(identity=identity, entry=entry):
            current, generation = datasets.read_registry()
            if (current["active"] != published or identity == published
                    or current["refresh"]["phase"] != "succeeded"):
                return False
            if current.get("retiring", {}).get(identity) == entry:
                return identity not in current["snapshots"]
            if (identity not in candidates(current, config) or current["snapshots"][identity] != entry
                    or not change_pin(identity, retire=True)):
                return False
            current.setdefault("retiring", {})[identity] = current["snapshots"].pop(identity)
            refresh.write_registry(current, generation)
            return True

        if _remove(identity, entry, config, retire):
            current, generation = datasets.read_registry()
            if current["retiring"].get(identity) == entry:
                del current["retiring"][identity]
                refresh.write_registry(current, generation)
    current, generation = datasets.read_registry()
    if current["refresh"]["dataset"] == published:
        current["refresh"]["retention_complete"] = True
        refresh.write_registry(current, generation)
