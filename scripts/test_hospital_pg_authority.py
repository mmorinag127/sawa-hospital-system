"""Local authority runner contracts. No PostgreSQL service required."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import uuid

ROOT = Path(__file__).resolve().parents[1]
for directory in ("scripts", "backend", "backend/tests", "backend/tests/integration"):
    sys.path.insert(0, str(ROOT / directory))

import run_readonly_pg_tests as runner
import test_portal_admin_write_authority as authority


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        run = str(uuid.uuid4().int)[:15]
        self.root = runner.owned_root(run, "1", runner.AUTHORITY)
        self.root.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, self.root)
        pg = self.root / "pg"
        self.data = pg / "pgdata"
        self.sock = pg / "socket"
        self.evidence = self.root / "evidence"
        for directory in (self.data, self.sock, self.evidence):
            directory.mkdir(parents=True)
        for directory in (self.root, pg):
            (directory / "OWNER").write_text(str(ROOT))
        (self.data / "PG_VERSION").write_text("16")
        (self.data / "postmaster.pid").write_text(f"{os.getpid()}\n{self.data}\n0\n55471\n{self.sock}\n")
        (self.evidence / "git-sha.txt").write_text("a" * 40)
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.sock / ".s.PGSQL.55471"))
        self.env = dict(SAWA_LOCAL_RUN_ID=run, SAWA_OWNED_PG_ROOT=str(pg),
                        SAWA_OWNED_PG_SOURCE=str(ROOT), SAWA_OWNED_PG_PORT="55471",
                        SAWA_OWNED_PG_PID=str(os.getpid()), SAWA_LOCAL_PG_HEAD="a" * 40,
                        SAWA_LOCAL_PG_EVIDENCE_DIR=str(self.evidence),
                        TEST_BOOTSTRAP_DB_URI="postgresql+psycopg2://mmorinag@/bootstrap_test?" +
                        urlencode(dict(host=str(self.sock), port="55471")))

    def test_suite(self):
        self.assertEqual(runner.MODULES["hospital-authority"], [
            f"backend/tests/integration/test_{name}.py" for name in (
                "delivery_admission_hardening", "current_actor_authority",
                "portal_admin_write_authority", "portal_formal_writer")])
        self.assertEqual(runner.DATABASES["hospital-authority"],
                         {"TEST_BOOTSTRAP_DB_URI": "bootstrap_test", "C2_FORMAL_PG_URI": "postgres"})
        self.assertNotIn("-k", runner.pytest_command(self.root, runner.AUTHORITY))

    def reject(self, **changes):
        with patch.dict(os.environ, {**self.env, **changes}, clear=True), patch.object(
                authority.sa, "create_engine") as engine:
            with self.assertRaises(ValueError):
                next(authority.owned_pg.__wrapped__(self.root, None))
            engine.assert_not_called()

    def test_profile(self):
        uri = self.env["TEST_BOOTSTRAP_DB_URI"]
        self.assertEqual(authority._resolve_owned_pg_profile(self.env)[:2], (uri, "mmorinag"))
        self.reject(CI="true", GITHUB_ACTIONS="true")
        self.reject(TEST_BOOTSTRAP_DB_URI=uri.replace("@/", "@example.invalid/"))
        self.reject(TEST_BOOTSTRAP_DB_URI=uri + "&options=bad")
        self.reject(SAWA_OWNED_PG_PID="999999")
        self.reject(SAWA_LOCAL_RUN_ID="0")
        self.reject(SAWA_LOCAL_PG_EVIDENCE_DIR=str(ROOT))
        marker = self.root / "OWNER"
        marker.write_text("foreign")
        self.reject()
        marker.write_text(str(ROOT))
        pid = self.data / "postmaster.pid"
        original = pid.read_text()
        pid.write_text(original.replace(str(self.sock), "/foreign"))
        self.reject()
        pid.write_text(original)
        target = self.sock.rename(self.sock.with_name("other"))
        self.sock.symlink_to(target)
        self.reject()

    def test_redacted_receipt(self):
        with patch.dict(os.environ, self.env, clear=True):
            _, owner, directory, metadata = authority._case_profile("r39-pg-ownership")
            path = directory / "case.json"
            authority._record_pg_receipt(dict(metadata, owner=owner), (path,))
            self.assertEqual(directory.parent, self.evidence)
            self.assertNotIn("postgresql", path.read_text())
            self.assertEqual(json.loads(path.read_text())["owner"], "mmorinag")

    def test_inherited(self):
        for key in ("PGHOST", "PGPASSWORD", "C1_POSTGRES_URI", "C2_FORMAL_PG_URI",
                    "TEST_BOOTSTRAP_DB_URI", "CI", "GITHUB_ACTIONS"):
            with self.assertRaises(ValueError):
                runner.reject_inherited_profile({key: ""})

    def test_ids(self):
        ids = json.loads((ROOT / "scripts/hospital_authority_ids.json").read_text())
        self.assertEqual(len(set(ids)), 158)
        runner.require_authority_results(ids, ids, [])
        for actual, skipped in ((ids[:-1], []), (ids[:-1] + ids[:1], []), (ids, ids[:1])):
            with self.assertRaises(ValueError):
                runner.require_authority_results(ids, actual, skipped)

    def test_runner_propagates_failure_and_dirty_socket(self):
        for dirty in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve() / "run"

                def fail(*args, **kwargs):
                    if dirty:
                        (root / "pg/socket/leftover").touch()
                    raise subprocess.CalledProcessError(7, "git")

                with patch.dict(os.environ, {}, clear=True), patch.object(
                        runner, "owned_root", return_value=root), patch.object(
                        subprocess, "check_output", side_effect=fail):
                    with self.assertRaises(RuntimeError if dirty else subprocess.CalledProcessError):
                        runner.run(ROOT, "1", "1", runner.AUTHORITY)
                self.assertEqual((root / "evidence/cleanup-error.log").exists(), dirty)


if __name__ == "__main__":
    unittest.main()
