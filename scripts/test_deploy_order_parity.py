import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest


class OrderParityTest(unittest.TestCase):
    def run_check(self, script, *args):
        return subprocess.run(
            ["bash", "-eu", "-c", 'source ./deploy_order_parity.sh\n' + script, "test", *args],
            cwd=Path(__file__).parent, capture_output=True,
        )

    def test_old_web_gzip_and_plain_worker(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"quantity":"12","pdf_url":"worker"}'
                self.send_response(200)
                if self.path == "/web":
                    body = gzip.compress(body.replace(b"worker", b"web"))
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(body)

        with HTTPServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as tmp:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                result = self.run_check("""
                    fetch_order_json --noproxy '*' "$1/worker" -o "$2/worker"
                    fetch_order_json --noproxy '*' "$1/web" -o "$2/web"
                    compare_workflow_v2_json "$2/worker" "$2/web"
                """, f"http://127.0.0.1:{server.server_port}", tmp)
                self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                server.shutdown()
                thread.join()

    def test_invalid_or_different_payloads_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            left, right = Path(tmp, "worker"), Path(tmp, "web")
            for a, b in [("", ""), ("{", "{"), ("null", "null"), ("{}{}", "{}{}"),
                         ("{}", "{"), ('{"quantity":"12"}', '{"quantity":"13"}')]:
                with self.subTest(a=a, b=b):
                    left.write_text(a)
                    right.write_text(b)
                    result = self.run_check('compare_workflow_v2_json "$1" "$2"', left, right)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, b"")
