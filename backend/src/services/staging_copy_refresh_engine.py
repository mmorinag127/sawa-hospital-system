"""Read-only production snapshot -> fresh staging databases/files -> verified manifest.

No DROP, UPDATE or DELETE against source/Test/current-copy databases. A partial
attempt stays unpublished; only the registry CAS in the control service activates it.
"""
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import struct
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

import psycopg2
from psycopg2 import sql
from sqlalchemy.engine import make_url

from src import staging_data as datasets
from src.services.staging_copy_refresh_service import RefreshError, job_runtime


def _cloud_session():
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(credentials)


def runtime_environment(service, settings_keys=(), *, credential_keys=frozenset()):
    """Pin the actual serving revision; credentials exist only in this process."""
    if credential_keys and (credential_keys != {"SAWA_API_SERVICE_TOKEN"} or not service.endswith("/services/shift-api-stg")):
        raise RefreshError("refresh_runtime_credential_scope_invalid")
    session = _cloud_session()
    response = session.get("https://run.googleapis.com/v2/" + service, timeout=30)
    if response.status_code != 200:
        raise RefreshError("refresh_runtime_source_unavailable")
    value = response.json()
    traffic = [item for item in value.get("trafficStatuses", []) if item.get("percent", 0) > 0]
    if len(traffic) != 1 or traffic[0].get("percent") != 100 or not traffic[0].get("revision"):
        raise RefreshError("refresh_runtime_revision_ambiguous")
    revision = traffic[0]["revision"]
    if "/" not in revision:
        revision = service + "/revisions/" + revision
    if not revision.startswith(service + "/revisions/") or not re.fullmatch(r"[a-z0-9-]+", revision.rsplit("/", 1)[-1]):
        raise RefreshError("refresh_runtime_revision_ambiguous")
    response = session.get("https://run.googleapis.com/v2/" + revision, timeout=30)
    if response.status_code != 200:
        raise RefreshError("refresh_runtime_revision_unavailable")
    containers = response.json().get("containers", [])
    if len(containers) != 1:
        raise RefreshError("refresh_runtime_container_ambiguous")
    environment = {}
    for item in containers[0].get("env", []):
        key = item["name"]
        if key in environment:
            raise RefreshError("refresh_runtime_setting_duplicate")
        if "valueSource" not in item:
            environment[key] = item.get("value", "")
        elif key in settings_keys and key not in {"DB_URI", "DATABASE_URL", "DB_PASSWORD", "DB_HOST", "DB_NAME", "DB_USER"}:
            raise RefreshError("refresh_business_setting_secret_reference_forbidden")
        elif key in {"DB_URI", "DATABASE_URL", "DB_PASSWORD", "DB_HOST", "DB_NAME", "DB_USER"} | credential_keys:
            reference = item.get("valueSource", {}).get("secretKeyRef", {})
            secret, version = reference.get("secret"), reference.get("version")
            if not secret or not version:
                raise RefreshError("refresh_runtime_secret_unresolved")
            if not secret.startswith("projects/"):
                secret = service.split("/locations/", 1)[0] + "/secrets/" + secret
            import base64
            reply = session.get("https://secretmanager.googleapis.com/v1/" + secret + "/versions/" + version + ":access", timeout=30)
            if reply.status_code != 200:
                raise RefreshError("refresh_runtime_secret_unavailable")
            environment[key] = base64.b64decode(reply.json()["payload"]["data"]).decode()
    return environment, revision


def runtime_source(service, settings_keys=()):
    environment, revision = runtime_environment(service, settings_keys)
    uris = [make_url(environment[key]) for key in ("DB_URI", "DATABASE_URL") if environment.get(key)]
    if any(key in environment for key in ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")):
        from sqlalchemy.engine import URL
        if not all(environment.get(key) for key in ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")):
            raise RefreshError("refresh_runtime_database_incomplete")
        uris.append(URL.create("postgresql+psycopg2", username=environment["DB_USER"], password=environment["DB_PASSWORD"],
                              database=environment["DB_NAME"], query={"host": environment["DB_HOST"]}))
    if not uris or any(uri != uris[0] for uri in uris):
        raise RefreshError("refresh_runtime_database_ambiguous")
    return uris[0].render_as_string(hide_password=False), environment, revision


def _database(uri, environment):
    value = make_url(uri)
    host = value.query.get("host", value.host or "")
    if (value.get_backend_name() != "postgresql" or not value.username or not value.password
            or not value.database or not host.startswith("/cloudsql/")
            or not re.fullmatch(r"[a-z0-9-]+:[a-z0-9-]+:[a-z0-9-]+-" + environment, host.removeprefix("/cloudsql/"))
            or value.database.startswith("sawa_replay_")):
        raise RefreshError("refresh_database_" + environment + "_configuration_invalid")
    return {"instance": host.removeprefix("/cloudsql/"), "user": value.username,
            "password": value.password, "database": value.database}


@contextmanager
def _proxy(config):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(["/usr/local/bin/cloud-sql-proxy", "--address=127.0.0.1", "--port=" + str(port), config["instance"]],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RefreshError("refresh_database_proxy_failed")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(.2)
        else:
            raise RefreshError("refresh_database_proxy_timeout")
        yield port
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _connect(config, port, *, database=None, readonly=True):
    connection = psycopg2.connect(host="127.0.0.1", port=port, user=config["user"], password=config["password"],
                                  dbname=database or config["database"], connect_timeout=30)
    if readonly:
        connection.set_session(isolation_level="REPEATABLE READ", readonly=True)
    return connection


def _pg_tool(name, major):
    binary = Path("/usr/lib/postgresql") / str(major) / "bin" / name
    if not binary.is_file():
        # Portable native test installation; verify the same explicit major.
        import shutil
        found = shutil.which(name)
        if not found:
            raise RefreshError("refresh_postgres_client_unavailable")
        binary = Path(found)
    reply = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=10)
    match = re.search(r"PostgreSQL\) (\d+)\.", reply.stdout)
    if reply.returncode or not match or int(match[1]) != major:
        raise RefreshError("refresh_postgres_client_version_mismatch")
    return str(binary)


def _record_timing(stage, started):
    if job_runtime():
        print(json.dumps({"event": "staging_copy_timing", "stage": stage,
                          "seconds": round(time.monotonic() - started, 3)}), flush=True)


def _prepare_projection_restore(cursor):
    cursor.execute("ALTER FUNCTION public.sawa_ocr_display_projection_v2(json, json)"
                   " SET search_path TO pg_catalog, public, pg_temp")


def _run(command, *, config, port, readonly=False, stage):
    started = time.monotonic()
    environment = {**os.environ, "PGPASSWORD": config["password"], "PGHOST": "127.0.0.1", "PGPORT": str(port), "PGUSER": config["user"]}
    environment.pop("PGOPTIONS", None)
    if readonly:
        environment["PGOPTIONS"] = "-c default_transaction_read_only=on"
    with subprocess.Popen(command, env=environment, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, start_new_session=True) as process:
        try:
            # The Cloud Run task owns the deadline in the dedicated job.
            status = process.wait(timeout=None if job_runtime() else 1200)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise RefreshError(f"refresh_database_{stage}_timeout") from None
    if status:
        raise RefreshError(f"refresh_database_{stage}_failed")
    _record_timing(stage, started)


_LEGACY_CANONICAL_SCRATCH = re.compile(r"^/tmp/hakodate_canonical_[^/]+/")


def _legacy_canonical_scratch(value):
    pipeline = value.get("hakodate_canonical_pipeline")
    if not isinstance(pipeline, dict) or pipeline.get("artifact_packet") is not None:
        return {}
    outputs = pipeline.get("outputs")
    if not isinstance(outputs, dict):
        return {}
    from src.services.canonical_ocr_artifact_service import REQUIRED_OUTPUTS
    # Before artifact packets existed, these fields pointed to the producer's
    # TemporaryDirectory. Keep their raw values, but do not treat them as originals.
    return {key: path for key in REQUIRED_OUTPUTS
            if isinstance(path := outputs.get(key), str)
            and _LEGACY_CANONICAL_SCRATCH.match(path) and datasets.local_source_reference(path)}


def _references(value):
    if isinstance(value, dict):
        scratch = _legacy_canonical_scratch(value)
        for key, item in value.items():
            if scratch and key == "hakodate_canonical_pipeline":
                for field, content in item.items():
                    if field == "outputs":
                        for output, path in content.items():
                            if output not in scratch:
                                yield from _references(path)
                    else:
                        yield from _references(content)
                continue
            if scratch and key == "hakodate_ocr_evidence_records" and isinstance(item, list):
                scratch_records = tuple(scratch[field] for field in ("records", "ocr_regions") if field in scratch)
                for record in item:
                    if isinstance(record, dict) and record.get("raw_payload_ref") in scratch_records:
                        for field, content in record.items():
                            if field != "raw_payload_ref":
                                yield from _references(content)
                    else:
                        yield from _references(record)
                continue
            yield from _references(item)
    elif isinstance(value, list):
        for item in value:
            yield from _references(item)
    elif isinstance(value, str):
        if value.startswith(("{", "[")):
            try:
                nested = json.loads(value)
            except ValueError:
                pass
            else:
                yield from _references(nested)
        if value.startswith(("gs://", "file://")) or (value.startswith("/") and re.search(r"\.(?:pdf|xlsx?|json|ya?ml|png|jpe?g)$", value, re.I)):
            yield value


def _collect_local_receipts(value, receipts):
    if isinstance(value, str) and value.startswith(("{", "[")):
        try:
            value = json.loads(value)
        except ValueError:
            return
    if isinstance(value, dict):
        reference = value.get("pdf_reference")
        version = value.get("storage_version")
        digest = value.get("pdf_sha256")
        if isinstance(reference, str) and isinstance(version, dict) and version.get("mode") == "local":
            required = {"mode", "device", "inode", "size", "mtime_ns"}
            if (set(version) != required or not re.fullmatch(r"[0-9a-f]{64}", str(digest))
                    or any(type(version[key]) is not int or version[key] < 0 for key in required - {"mode"})):
                raise RefreshError("refresh_saved_local_source_proof_invalid")
            receipt = {"storage_version": version, "pdf_sha256": digest}
            if reference in receipts and receipts[reference] != receipt:
                raise RefreshError("refresh_saved_local_source_ambiguous")
            receipts[reference] = receipt
        for item in value.values():
            _collect_local_receipts(item, receipts)
    elif isinstance(value, list):
        for item in value:
            _collect_local_receipts(item, receipts)


def _copy_raw_rows(connection, schema, table, path, exclude=None):
    """Stream exact row JSON without one database round trip per row."""
    try:
        with path.open('wb') as output, connection.cursor() as cursor:
            where = sql.SQL(" WHERE NOT ({})").format(exclude) if exclude is not None else sql.SQL("")
            statement = sql.SQL('COPY (SELECT row_to_json(t)::text FROM {} t{}) TO STDOUT WITH (FORMAT binary)').format(sql.Identifier(schema, table), where)
            cursor.copy_expert(statement.as_string(connection), output)
        with path.open('rb') as source:
            def read_exact(length):
                value = source.read(length)
                if len(value) != length:
                    raise RefreshError('refresh_database_copy_stream_invalid')
                return value
            if read_exact(11) != b'PGCOPY\n\xff\r\n\x00' or read_exact(8) != b'\x00' * 8:
                raise RefreshError('refresh_database_copy_stream_invalid')
            while True:
                fields = struct.unpack('!h', read_exact(2))[0]
                if fields == -1:
                    if source.read(1):
                        raise RefreshError('refresh_database_copy_stream_invalid')
                    break
                if fields != 1:
                    raise RefreshError('refresh_database_copy_stream_invalid')
                length = struct.unpack('!i', read_exact(4))[0]
                if length < 0:
                    raise RefreshError('refresh_database_copy_stream_invalid')
                yield read_exact(length).decode(psycopg2.extensions.encodings[connection.encoding])
    finally:
        path.unlink(missing_ok=True)


class _SnapshotMap:
    def __init__(self, directory):
        with tempfile.NamedTemporaryFile(dir=directory, prefix="snapshot-index-", suffix=".sqlite") as temporary:
            self.path = Path(temporary.name)
        self.writer = None
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TABLE receipts (reference TEXT PRIMARY KEY, proof TEXT NOT NULL)")

    @contextmanager
    def collecting(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            self.writer = connection
            try:
                yield
            finally:
                self.writer = None

    def get(self, reference):
        if self.writer is not None:
            row = self.writer.execute("SELECT proof FROM receipts WHERE reference=?", (reference,)).fetchone()
        else:
            with closing(sqlite3.connect(self.path)) as connection:
                row = connection.execute("SELECT proof FROM receipts WHERE reference=?", (reference,)).fetchone()
        return json.loads(row[0]) if row else None

    def __contains__(self, reference):
        return self.get(reference) is not None

    def __getitem__(self, reference):
        value = self.get(reference)
        if value is None:
            raise KeyError(reference)
        return value

    def __setitem__(self, reference, value):
        values = (reference, json.dumps(value, separators=(",", ":")))
        statement = "INSERT INTO receipts VALUES (?,?) ON CONFLICT(reference) DO UPDATE SET proof=excluded.proof"
        if self.writer is not None:
            self.writer.execute(statement, values)
        else:
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.execute(statement, values)

    def items(self):
        with closing(sqlite3.connect(self.path)) as connection:
            for reference, proof in connection.execute("SELECT reference, proof FROM receipts ORDER BY rowid"):
                yield reference, json.loads(proof)

    def __iter__(self):
        with closing(sqlite3.connect(self.path)) as connection:
            for row in connection.execute("SELECT reference FROM receipts ORDER BY reference"):
                yield row[0]

    def values(self):
        for _reference, proof in self.items():
            yield proof

    def __len__(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]


class _SnapshotKeys:
    def __init__(self, mapping):
        self.mapping = mapping

    def __iter__(self):
        return iter(self.mapping)

    def __len__(self):
        return len(self.mapping)


def _manifest_chunks(value):
    if isinstance(value, (dict, _SnapshotMap, datasets._ManifestObjects)):
        yield b"{"
        for index, (key, item) in enumerate(value.items()):
            if index:
                yield b","
            yield json.dumps(key, ensure_ascii=False).encode()
            yield b":"
            yield from _manifest_chunks(item)
        yield b"}"
    elif isinstance(value, (list, tuple, _SnapshotKeys)):
        yield b"["
        for index, item in enumerate(value):
            if index:
                yield b","
            yield from _manifest_chunks(item)
        yield b"]"
    else:
        yield json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


class _SortedReferences:
    def __init__(self, path):
        self.path = path

    def __iter__(self):
        with self.path.open("r", encoding="ascii") as source:
            for line in source:
                yield bytes.fromhex(line.rstrip("\n")).decode("utf-8", "surrogatepass")


def fingerprints(connection, directory, local_receipts=None, *, collect_references=True, exclusions=None):
    started = time.monotonic()
    if not collect_references:
        if local_receipts is not None:
            raise ValueError("Local receipts require source reference collection")
        result = _fingerprints(connection, directory, None, None)
        _record_timing("destination_fingerprint", started)
        return result, ()

    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=directory,
                                     prefix="references-", delete=False) as references:
        path = Path(references.name)
        try:
            collecting = local_receipts.collecting() if isinstance(local_receipts, _SnapshotMap) else nullcontext()
            with collecting:
                result = _fingerprints(connection, directory, references, local_receipts, exclusions)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    try:
        subprocess.run(["sort", "-u", "-S", "16M", "-T", str(directory), "-o", str(path), str(path)],
                       env={**os.environ, "LC_ALL": "C"}, check=True, timeout=300, capture_output=True)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    _record_timing("source_fingerprint", started)
    return result, _SortedReferences(path)


def _copy_reference_row(schema, table, row):
    if (schema, table) == ("public", "audit_logs"):
        metadata = row.get("metadata")
        if isinstance(metadata, dict):
            reference = metadata.get("output_ref")
            if (row.get("action") == "ocr_job_started" and isinstance(reference, str)
                    and reference.startswith("gs://sawahospitalsystem-stg-raw/output/")):
                # The start event records a destination, not a completed OCR artifact.
                return {**row, "metadata": {k: v for k, v in metadata.items() if k != "output_ref"}}
            if row.get("action") == "menu_upload":
                from src.services.staging_legacy_menu_archive import missing_legacy_menu_archive

                if missing_legacy_menu_archive(row.get("id"), metadata):
                    return {**row, "metadata": {k: v for k, v in metadata.items() if k != "file_uri"}}
    return row


def _fingerprints(connection, directory, references, local_receipts, exclusions=None):
    """Full raw rows sorted on disk: bounded memory even for large OCR JSON."""
    result = {}
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM information_schema.foreign_tables")
        if cursor.fetchone()[0]:
            raise RefreshError("refresh_foreign_database_source_unsupported")
        cursor.execute("SELECT schemaname,tablename FROM pg_tables WHERE schemaname<>'information_schema' AND schemaname !~ '^pg_' UNION ALL SELECT schemaname,matviewname FROM pg_matviews WHERE schemaname<>'information_schema' AND schemaname !~ '^pg_' ORDER BY 1,2")
        tables = cursor.fetchall()
    for index, (schema, table) in enumerate(tables):
        raw_path = directory / (str(index) + ".rows")
        count = 0
        with raw_path.open("w", encoding="utf-8", newline="\n") as output:
            excluded = (exclusions or {}).get((schema, table))
            args = (connection, schema, table, directory / (str(index) + '.copy'))
            stream = _copy_raw_rows(*args) if excluded is None else _copy_raw_rows(*args, exclude=excluded)
            for row in stream:
                output.write(row + "\n")
                if references is not None:
                    decoded = json.loads(row)
                    for reference in _references(_copy_reference_row(schema, table, decoded)):
                        # Hex preserves string ordering without newline/NUL delimiter ambiguity.
                        references.write(reference.encode("utf-8", "surrogatepass").hex() + "\n")
                    if local_receipts is not None:
                        _collect_local_receipts(decoded, local_receipts)
                count += 1
        subprocess.run(["sort", "-S", "16M", "-T", str(directory), "-o", str(raw_path), str(raw_path)],
                       env={**os.environ, "LC_ALL": "C"}, check=True, timeout=300, capture_output=True)
        digest = hashlib.sha256()
        with raw_path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        result[schema + "." + table] = {"rows": count, "sha256": digest.hexdigest()}
        raw_path.unlink()
    return result


def _heads(connection):
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.alembic_version')")
        if cursor.fetchone() == (None,):
            return []
        cursor.execute("SELECT version_num FROM alembic_version ORDER BY version_num")
        return [row[0] for row in cursor.fetchall()]


def clone_database(source, destination, target, directory, expected_heads, *, source_heads=None, upgrade=None, receipt=None, snapshot_callback=None, references_callback=None, exclude_may_cohort=False, verify_catalog=None, verify_same_head=False):
    if not re.fullmatch(r"sawa_replay_[a-f0-9_]{1,40}", target) or target == destination["database"]:
        raise RefreshError("refresh_destination_not_isolated")
    if source["instance"].split(":")[0] != destination["instance"].split(":")[0]:
        raise RefreshError("refresh_database_project_mismatch")
    original_heads = sorted(expected_heads if source_heads is None else source_heads)
    projection_restore = original_heads in (["0039"], ["0042"])
    if exclude_may_cohort and (not projection_restore
            or source["instance"] != "sawahospitalsystem:asia-northeast2:orders-prod"
            or destination["instance"] != "sawahospitalsystem:asia-northeast2:orders-stg"):
        raise RefreshError("refresh_may_cohort_copy_scope_invalid")
    needs_upgrade_proof = verify_same_head or original_heads != sorted(expected_heads)
    if needs_upgrade_proof and upgrade is None:
        raise RefreshError("refresh_copy_upgrade_required")
    dump = directory / "snapshot.dump"
    with _proxy(source) as source_port, closing(_connect(source, source_port)) as original:
        with original.cursor() as cursor:
            cursor.execute("SHOW transaction_read_only")
            if cursor.fetchone() != ("on",):
                raise RefreshError("refresh_source_must_be_readonly")
            cursor.execute("SELECT pg_export_snapshot()")
            exported_snapshot = cursor.fetchone()[0]
        local_receipts = _SnapshotMap(directory)
        exclusions = None
        if exclude_may_cohort:
            from src.services.staging_copy_may_cohort import read_exclusion_predicates
            exclusions = read_exclusion_predicates(original)
        before, references = fingerprints(original, directory, local_receipts, exclusions=exclusions)
        if references_callback is not None:
            references_callback(references)
        if snapshot_callback is not None:
            snapshot_callback(exported_snapshot)
        if _heads(original) != original_heads:
            raise RefreshError("refresh_source_schema_incompatible")
        major = original.server_version // 10000
        dump_tool, restore_tool = _pg_tool("pg_dump", major), _pg_tool("pg_restore", major)
        _run([dump_tool, "--dbname=" + source["database"], "--format=custom", "--no-owner", "--no-privileges",
              "--snapshot=" + exported_snapshot, "--file=" + str(dump)], config=source, port=source_port,
             readonly=True, stage="dump")
        original.rollback()
    with _proxy(destination) as destination_port:
        admin = _connect(destination, destination_port, database="postgres", readonly=False)
        try:
            if admin.server_version // 10000 < major:
                raise RefreshError("refresh_database_server_version_incompatible")
            admin.autocommit = True
            with admin.cursor() as cursor:
                cursor.execute("SELECT datname FROM pg_database WHERE datname=%s", (target,))
                if cursor.fetchone():
                    raise RefreshError("refresh_destination_already_exists")
                cursor.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(target)))
        finally:
            admin.close()
        restore = [restore_tool, "--dbname=" + target, "--no-owner", "--no-privileges", "--exit-on-error"]
        if projection_restore:
            _run([*restore, "--single-transaction", "--section=pre-data", str(dump)],
                 config=destination, port=destination_port, stage="restore_schema")
            # pg_restore clears search_path before COPY evaluates the generated column.
            with closing(_connect(destination, destination_port, database=target, readonly=False)) as restored:
                with restored.cursor() as cursor:
                    _prepare_projection_restore(cursor)
                restored.commit()
            # Only a fresh, unpublished database can reach this point. A failed
            # parallel restore cannot pass the fingerprint check or be published.
            sections = ["--section=data"] if exclusions else ["--section=data", "--section=post-data"]
            _run([*restore, "--jobs=2", *sections, str(dump)], config=destination, port=destination_port, stage="restore_data")
            if exclusions:
                with closing(_connect(destination, destination_port, database=target, readonly=False)) as restored:
                    with restored.cursor() as cursor:
                        for (schema, table), predicate in exclusions.items():
                            cursor.execute(sql.SQL("DELETE FROM {} WHERE {}").format(sql.Identifier(schema, table), predicate))
                    restored.commit()
                _run([*restore, "--jobs=2", "--section=post-data", str(dump)],
                     config=destination, port=destination_port, stage="restore_constraints")
        else:
            _run([*restore, "--single-transaction", str(dump)],
                 config=destination, port=destination_port, stage="restore")
        with closing(_connect(destination, destination_port, database=target)) as copied:
            after, _ = fingerprints(copied, directory, collect_references=False)
            if before != after or _heads(copied) != original_heads:
                if job_runtime():
                    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
                    print(json.dumps({"event": "staging_copy_fingerprint_mismatch", "tables": changed}), flush=True)
                raise RefreshError("refresh_database_verification_failed")
            copied.rollback()
        if needs_upgrade_proof:
            from sqlalchemy import create_engine
            from sqlalchemy.engine import URL
            from src.services.staging_copy_migration import upgrade_hospital
            from src import staging_copy_schema as preservation
            verification = create_engine(URL.create('postgresql+psycopg2', username=destination['user'],
                password=destination['password'], host='127.0.0.1', port=destination_port, database=target), hide_parameters=True)
            try:
                if upgrade is upgrade_hospital:
                    # The restored rows already matched the source before migration.
                    with verification.connect() as connection:
                        original_columns = preservation.columns(connection)
                    preserved = {k: v for k, v in before.items() if k != "public.alembic_version"}
                    upgrade(destination, destination_port, target, before, original_heads, expected_heads)
                else:
                    with verification.connect().execution_options(postgresql_readonly=True) as connection:
                        original_columns, preserved = preservation.preserve_before(connection, before)
                    proof = upgrade(destination, destination_port, target, before, original_heads, expected_heads)
                    if (not isinstance(proof, dict) or proof.get("existing_values_preserved") is not True
                            or proof.get('preserved_tables') != preserved):
                        raise RefreshError("refresh_copy_upgrade_unverified")
                    # Independently verify the remote migration's receipt from the copied DB itself.
                    with verification.connect().execution_options(postgresql_readonly=True) as connection:
                        preservation.require_preserved(connection, original_columns, preserved)
                with closing(_connect(destination, destination_port, database=target)) as copied:
                    after, _ = fingerprints(copied, directory, collect_references=False)
                    if _heads(copied) != sorted(expected_heads):
                        raise RefreshError("refresh_copy_upgrade_head_mismatch")
                    copied.rollback()
                if upgrade is upgrade_hospital:
                    with verification.connect() as connection:
                        current = preservation.columns(connection)
                        changed = {k: cols for k, cols in original_columns.items() if current.get(k) != cols}
                        projected = preservation.fingerprints(connection, changed)
                    for name, digest in preserved.items():
                        if projected.get(name, after.get(name)) != digest:
                            raise RefreshError("refresh_copy_upgrade_values_changed")
                    proof = {"existing_values_preserved": True, "preserved_tables": preserved}
            finally:
                verification.dispose()
            if receipt is not None:
                receipt.update(proof, source_tables=before, source_heads=original_heads, target_heads=sorted(expected_heads))
            before = after
        if verify_catalog is not None:
            from sqlalchemy import create_engine

            verification = create_engine("postgresql+psycopg2://", hide_parameters=True,
                creator=lambda: _connect(destination, destination_port, database=target))
            try:
                with verification.connect() as connection:
                    verify_catalog(connection)
            finally:
                verification.dispose()
    dump.unlink()
    return before, references, local_receipts


from src.services.staging_prod_settings_transport import export_runtime_settings


class ObjectCopier:
    def __init__(self, client, bucket, prefix, source_buckets, aliases, local_receipts=None, *, source_environment=None, directory=None):
        self.client, self.bucket, self.prefix = client, bucket, prefix
        self.allowed = set(source_buckets)
        self.aliases = aliases
        self.objects = _SnapshotMap(directory) if directory is not None else {}
        self.missing_at_source = _SnapshotMap(directory) if directory is not None else {}
        self.local_receipts = local_receipts if local_receipts is not None else {}
        self.source_environment = source_environment or {}

    def copy_exported_setting(self, key, exported):
        import base64
        receipt = exported["settings"][key]
        content = base64.b64decode(receipt["content_base64"], validate=True)
        logical = "production-settings://" + exported["revision"] + "/" + key
        digest = hashlib.sha256(content).hexdigest()
        if digest != receipt["sha256"]:
            raise RefreshError("refresh_production_settings_export_mismatch")
        physical = self.bucket.blob(self.prefix + "/objects/" + hashlib.sha256(logical.encode()).hexdigest())
        physical.upload_from_string(content, if_generation_match=0, timeout=120)
        generation = int(physical.generation)
        actual = physical.download_as_bytes(if_generation_match=generation, timeout=120)
        if hashlib.sha256(actual).hexdigest() != digest:
            raise RefreshError("refresh_object_verification_failed")
        entry = {"uri": "gs://" + self.bucket.name + "/" + physical.name, "generation": str(generation), "sha256": digest,
            "source_export": {"revision": exported["revision"], "setting": key, "path": receipt["path"],
                              "raw_file_sha256": receipt["raw_file_sha256"], "database_snapshot": exported["database_snapshot"]}}
        self.objects[logical] = self.objects[entry["uri"]] = entry
        for reference in _references(json.loads(content)):
            self.copy(reference)
        return entry["uri"]

    def _source_location(self, original):
        if original in self.aliases and not datasets.local_source_reference(original):
            raise RefreshError("refresh_alias_original_not_local")
        alias = self.aliases.get(original, original)
        configured_receipt = None
        if isinstance(alias, dict):
            if set(alias) != {"uri", "source_identity", "sha256"}:
                raise RefreshError("refresh_local_source_receipt_invalid")
            identity = alias["source_identity"]
            required_identity = {"mode", "device", "inode", "size", "mtime_ns"}
            if (not isinstance(identity, dict) or set(identity) != required_identity or identity.get("mode") != "local"
                    or not re.fullmatch(r"[0-9a-f]{64}", str(alias["sha256"]))
                    or any(type(identity[key]) is not int or identity[key] < 0 for key in required_identity - {"mode"})):
                raise RefreshError("refresh_local_source_receipt_invalid")
            configured_receipt = {"storage_version": identity, "pdf_sha256": alias["sha256"]}
            source_uri = alias["uri"]
        else:
            source_uri = alias
        if not isinstance(source_uri, str):
            raise RefreshError("refresh_original_object_source_unresolved")
        def source_bucket(match):
            key = match.group(1)
            value = self.source_environment.get(key)
            if key != 'TEMPLATE_BUCKET' or value not in self.allowed:
                raise RefreshError('refresh_source_uri_environment_unresolved')
            return value
        source_uri = re.sub(r'\$\{([A-Z0-9_]+)\}', source_bucket, source_uri)
        parsed = urlsplit(source_uri)
        if parsed.scheme != "gs" or parsed.netloc not in self.allowed or parsed.fragment:
            raise RefreshError("refresh_original_object_source_unresolved")
        query = parse_qs(parsed.query, strict_parsing=True)
        if set(query) - {"generation"} or len(query.get("generation", [])) > 1:
            raise RefreshError("refresh_object_generation_invalid")
        generation = (query.get("generation") or [None])[0]
        if original in self.aliases and generation is None:
            raise RefreshError("refresh_local_source_generation_required")
        if generation is not None and not re.fullmatch(r"[1-9][0-9]*", generation):
            raise RefreshError("refresh_object_generation_invalid")
        return parsed, generation, configured_receipt

    def preflight(self, references):
        started = time.monotonic()
        for reference in references:
            self._source_location(reference)
        _record_timing("source_reference_preflight", started)

    def copy(self, original, *, required=False):
        if original in self.objects:
            return self.objects[original]["uri"]
        if original in self.missing_at_source:
            if required:
                raise RefreshError("refresh_required_setting_missing_at_source")
            return None
        parsed, generation, configured_receipt = self._source_location(original)
        blob = self.client.bucket(parsed.netloc).blob(unquote(parsed.path.lstrip("/")), generation=int(generation) if generation else None)
        from google.api_core.exceptions import NotFound
        try:
            blob.reload(timeout=30)
            content = blob.download_as_bytes(if_generation_match=int(blob.generation), timeout=120)
        except NotFound:
            # Absence is source data, not a reason to inject an old/different file.
            if original in self.aliases or required:
                raise RefreshError("refresh_required_original_missing_at_source") from None
            self.missing_at_source[original] = True
            return None
        digest = hashlib.sha256(content).hexdigest()
        local_proof = None
        if original.startswith(("/", "file://")):
            receipt = self.local_receipts.get(original)
            if receipt and configured_receipt and receipt != configured_receipt:
                raise RefreshError("refresh_local_original_proof_mismatch")
            receipt = receipt or configured_receipt
            if not receipt:
                raise RefreshError("refresh_local_original_proof_mismatch")
            if receipt["pdf_sha256"] != digest or receipt["storage_version"]["size"] != len(content):
                raise RefreshError("refresh_local_original_proof_mismatch")
            local_proof = dict(receipt["storage_version"])
        physical = self.bucket.blob(self.prefix + "/objects/" + hashlib.sha256(original.encode()).hexdigest())
        physical.upload_from_string(content, if_generation_match=0, timeout=120)
        physical_generation = int(physical.generation)
        actual = physical.download_as_bytes(if_generation_match=physical_generation, timeout=120)
        if hashlib.sha256(actual).hexdigest() != digest:
            raise RefreshError("refresh_object_verification_failed")
        entry = {"uri": "gs://" + self.bucket.name + "/" + physical.name,
                 "generation": str(physical_generation), "sha256": digest}
        if local_proof is not None:
            entry["source_identity"] = local_proof
        # Save identity before recursion; repeated/self-referencing JSON does not loop.
        self.objects[original] = entry
        self.objects[entry["uri"]] = entry
        base = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        self.objects[base + "?generation=" + str(blob.generation)] = entry
        if original not in self.aliases and generation is None:
            self.objects[base] = entry
        try:
            document = json.loads(content)
        except (UnicodeDecodeError, ValueError):
            document = None
        for reference in _references(document):
            self.copy(reference)
        return entry["uri"]


def build_snapshot(job, config, progress):
    from google.cloud import storage
    client = storage.Client()
    control = urlsplit(datasets.refresh_control_uri())
    value = {"schema": 1, "id": job["dataset"], "state": "ready", "snapshot_at": datetime.now(timezone.utc).isoformat(), "runtime_settings_provenance": "production_environment", "components": {}}
    # A fresh attempt has distinct DBs/files; a late worker cannot touch a successor.
    target = "sawa_replay_" + job["id"][:24] + "_" + job["attempt"][:8]
    with tempfile.TemporaryDirectory(prefix="sawa-copy-refresh-") as temporary:
        for name in ("order", "shift", "school-lunch"):
            entry = config["components"][name]
            if entry.get("mode") == "retain":
                retained = datasets.retained_snapshot(entry["snapshot"])
                parent = datasets._runtime_manifest(retained)
                if parent["id"] != retained["id"] or parent["snapshot_at"] != retained["snapshot_at"]:
                    raise RefreshError("refresh_retained_snapshot_mismatch")
                value["components"][name] = parent["components"][name]
                value.setdefault("retained_components", {})[name] = parent.get("retained_components", {}).get(name, retained)
                continue
            progress("copying_database", name)
            source_uri, source_environment, source_revision = runtime_source(entry["source_service"], set(entry["settings_keys"]) | (set(datasets.RUNTIME_BACKEND_KEYS) if name == "order" else datasets.RUNTIME_SETTING_KEYS[name]))
            runtime_keys = set(datasets.RUNTIME_BACKEND_KEYS) if name == "order" else set(datasets.RUNTIME_SETTING_KEYS[name])
            runtime_settings = {key: source_environment.get(key) for key in runtime_keys}
            producer_revision = None
            producer_runtime_settings = {}
            if name == "order":
                producer_environment, producer_revision = runtime_environment(entry["producer_service"], datasets.RUNTIME_PRODUCER_KEYS)
                producer_runtime_settings = {key: producer_environment.get(key) for key in datasets.RUNTIME_PRODUCER_KEYS}
            for key in ("GEMINI_API_BASE", "OPENAI_API_BASE"):
                if runtime_settings.get(key):
                    endpoint = urlsplit(runtime_settings[key])
                    if endpoint.scheme not in {"https", "http"} or not endpoint.netloc or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
                        raise RefreshError("refresh_business_endpoint_contains_credentials_or_invalid")
            destination_uri, destination_environment, _ = runtime_source(entry["destination_service"])
            source = _database(source_uri, "prod")
            destination = _database(destination_uri, "stg")
            runtime_manifest_uri = destination_environment.get("SAWA_STG_REPLAY_MANIFEST_URI", "")
            if urlsplit(runtime_manifest_uri).netloc != entry["destination_bucket"]:
                raise RefreshError("refresh_destination_runtime_bucket_mismatch")
            directory = Path(temporary) / name
            directory.mkdir(mode=0o700)
            destination_bucket = client.bucket(entry["destination_bucket"])
            copier = ObjectCopier(client, destination_bucket, "stg-replay/" + job["dataset"] + "/" + job["attempt"] + "/" + name,
                                  entry["source_buckets"], entry["local_objects"],
                                  source_environment={'TEMPLATE_BUCKET': source_environment.get('TEMPLATE_BUCKET')}, directory=directory)
            migration = {}
            exported_settings = {}
            clone_options = {"references_callback": copier.preflight}
            if name == "order":
                from src.maintenance.formal_migration_schema import require_formal_head

                clone_options["verify_catalog"] = require_formal_head
            if entry.get("exclude_may_cohort"):
                clone_options["exclude_may_cohort"] = True
            if "source_migration_heads" in entry or name == "shift":
                from src.services.staging_copy_migration import upgrade_hospital, upgrade_shift
                clone_options.update(source_heads=entry.get("source_migration_heads"), receipt=migration,
                    upgrade=upgrade_hospital if name == "order" else
                        lambda *args: upgrade_shift(entry["destination_service"], job, *args))
                if name == "shift":
                    clone_options["verify_same_head"] = True
            if entry.get("settings_mode") == "runtime_export":
                clone_options["snapshot_callback"] = lambda snapshot: exported_settings.update(export_runtime_settings(source_revision, snapshot))
            tables, references, local_receipts = clone_database(source, destination, target, directory, entry["expected_migration_heads"], **clone_options)
            copier.local_receipts = local_receipts
            progress("copying_files_and_settings", name)
            if entry.get("settings_mode") == "runtime_export":
                settings_source = exported_settings["settings"]
            else:
                if any(key not in source_environment for key in entry["settings_keys"]):
                    raise RefreshError("refresh_runtime_setting_missing")
                settings_source = {key: source_environment[key] for key in entry["settings_keys"]}
            if not isinstance(settings_source, dict) or (not exported_settings and any(not isinstance(v, str) or not v for v in settings_source.values())):
                raise RefreshError("refresh_settings_source_invalid")
            if name == "order" and not {"FACILITY_MASTER_URI", "INGEST_POLICY_URI", "OCR_PIPELINE_STATE_URI"} <= set(settings_source):
                raise RefreshError("refresh_order_settings_incomplete")
            settings = {}
            with copier.objects.collecting(), copier.missing_at_source.collecting():
                for key, setting in settings_source.items():
                    if exported_settings and key in {"FACILITY_MASTER_URI", "INGEST_POLICY_URI"} and isinstance(setting, dict):
                        settings[key] = copier.copy_exported_setting(key, exported_settings)
                    elif key == "GCS_BUCKET_NAME":
                        if setting not in entry["source_buckets"]:
                            raise RefreshError("refresh_storage_setting_source_mismatch")
                        settings[key] = destination_bucket.name
                    else:
                        settings[key] = copier.copy(setting, required=True)
                for reference in references:
                    copier.copy(reference)
                if name == "order" and runtime_settings.get("SHIPPING_TEMPLATE_PATH"):
                    copier.copy(runtime_settings["SHIPPING_TEMPLATE_PATH"], required=True)
                for reference in sorted(entry["local_objects"]):
                    copier.copy(reference, required=True)
            value["components"][name] = {"database": target, "verified": True,
                "runtime_settings": runtime_settings, "producer_runtime_settings": producer_runtime_settings, "producer_revision": producer_revision,
                "table_digests": {table: proof["sha256"] for table, proof in tables.items()},
                "settings": settings, "objects": copier.objects,
                "table_counts": {table: proof["rows"] for table, proof in tables.items()},
                "migration": migration,
                "source_instance": source["instance"], "source_database": source["database"],
                "source_configuration_sha256": job["source_configuration_sha256"], "source_revision": source_revision,
                "missing_at_source": _SnapshotKeys(copier.missing_at_source)}
        progress("verifying_manifest")
        datasets._validate_manifest(value, object_map_type=(dict, _SnapshotMap, datasets._ManifestObjects))
        manifest_path = Path(temporary) / "manifest.json"
        digest_state = hashlib.sha256()
        with manifest_path.open("wb") as output:
            for chunk in _manifest_chunks(value):
                output.write(chunk)
                digest_state.update(chunk)
        digest = digest_state.hexdigest()
        destinations = {entry["destination_bucket"] for entry in config["components"].values()}
        if len(destinations) != 3 or control.netloc not in destinations:
            raise RefreshError("refresh_destination_buckets_invalid")
        published = {}
        for destination in sorted(destinations):
            mirror = client.bucket(destination)
            manifest = mirror.blob("stg-replay/" + job["dataset"] + "/manifests/" + digest + ".json")
            manifest.upload_from_filename(str(manifest_path), if_generation_match=0, content_type="application/json")
            uri = "gs://" + mirror.name + "/" + manifest.name
            received = Path(temporary) / "received-manifest.json"
            with received.open("wb") as output:
                manifest.download_to_file(output, if_generation_match=int(manifest.generation), timeout=120)
            actual = hashlib.sha256()
            with received.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    actual.update(chunk)
            if actual.hexdigest() != digest or received.stat().st_size != manifest_path.stat().st_size:
                raise RefreshError("refresh_manifest_verification_failed")
            received.unlink()
            published[destination] = {"uri": uri, "sha256": digest, "snapshot_at": value["snapshot_at"]}
        # Registry activation follows verification of every complete, immutable replica.
        return {"id": job["dataset"], **published[control.netloc],
                "dependencies": sorted({ref["id"] for ref in value.get("retained_components", {}).values()}),
                "missing_at_source": {name: len(component["missing_at_source"]) for name, component in value["components"].items() if name not in value.get("retained_components", {})}}
