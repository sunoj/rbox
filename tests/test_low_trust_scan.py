# The scan view must hold every shipped byte, and the API key must not follow a redirect.
# Real git bundles and a loopback HTTP server; no security-guard or network beyond 127.0.0.1.
import http.server
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import trust
from rbox.instabox import api
from rbox.tasks import snapshot


def git(directory: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(directory), "-c", "user.name=t", "-c",
                           "user.email=t@example.com", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class ScanViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.root)])
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")

    def commit(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", name)
        return git(self.repo, "rev-parse", "HEAD")

    def test_export_ignore_files_stay_in_the_scan_view(self) -> None:
        (self.repo / ".gitattributes").write_text("deploy.env export-ignore\n")
        head = self.commit("deploy.env", "TOKEN=fixture-marker\n")
        payload = self.root / "payload"
        payload.mkdir()
        snapshot.bundle(self.repo, payload, head)
        trust.expand(payload / "checkout.bundle", self.root / "view")
        self.assertEqual((self.root / "view/deploy.env").read_text(), "TOKEN=fixture-marker\n")

    def test_user_smudge_filter_cannot_rewrite_the_scan_view(self) -> None:
        (self.repo / ".gitattributes").write_text("*.env filter=hide\n")
        head = self.commit("deploy.env", "TOKEN=fixture-marker\n")
        payload = self.root / "payload"
        payload.mkdir()
        snapshot.bundle(self.repo, payload, head)
        config = self.root / "gitconfig"
        config.write_text("[filter \"hide\"]\n\tsmudge = sed s/fixture-marker/XXXX/\n\tclean = cat\n")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            trust.expand(payload / "checkout.bundle", self.root / "view")
        self.assertEqual((self.root / "view/deploy.env").read_text(), "TOKEN=fixture-marker\n")

    def test_shallow_file_cannot_disguise_history(self) -> None:
        self.commit("old", "removed secret\n")
        head = self.commit("new", "current\n")
        payload = self.root / "payload"
        payload.mkdir()
        git(self.repo, "bundle", "create", str(payload / "checkout.bundle"), "HEAD")
        (payload / "shallow").write_text(head + "\n")
        with self.assertRaisesRegex(ValueError, "history"):
            trust.expand(payload / "checkout.bundle", self.root / "view")


class RedirectTests(unittest.TestCase):
    def test_machine_read_retries_transient_failures_only(self) -> None:
        body = (b'{"id": "m_example00000", "name": "box-c", "state": "running", '
                b'"createdAt": "2026-10-01T00:00:00Z", "guestUser": "user"}')
        client = api.Client("ibk_example0000")
        with patch.object(api.time, "sleep") as sleep, patch.object(api, "transport", side_effect=[
            api.ApiError("HTTP 502", transient=True), body
        ]) as call:
            self.assertEqual(client.machine("m_example00000").state, "running")
        self.assertEqual((call.call_count, sleep.call_count), (2, 1))
        with patch.object(api.time, "sleep"), patch.object(
            api, "transport", side_effect=api.ApiError("HTTP 404")
        ) as call, self.assertRaisesRegex(api.ApiError, "404"):
            client.machine("m_example00000")
        self.assertEqual(call.call_count, 1)

    def test_api_key_never_follows_a_redirect(self) -> None:
        seen: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append(self.path + " " + str(self.headers.get("X-API-Key")))
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with patch.object(api, "BASE_URL", f"http://127.0.0.1:{server.server_port}"), \
                self.assertRaisesRegex(api.ApiError, "HTTP 302"):
            api.Client("ibk_example0000").machine("m_example00000")
        self.assertEqual(seen, ["/v1/machines/m_example00000 ibk_example0000"])


if __name__ == "__main__":
    unittest.main()
