"""HTTP-level tests for the worker's generated-config preview/apply endpoints."""

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PIPELINE_ROOT = REPOSITORY_ROOT / "pipeline"
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

import worker_api


class WorkerPreviewApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.workspace = base / "workspace"
        self.artifacts = base / "artifacts"
        self.repository = self.workspace / "demo-repo"
        self.bundle = self.artifacts / "generated-configs" / "demo-repo"

        self.repository.mkdir(parents=True)
        (self.repository / ".git").mkdir()
        (self.repository / ".gitignore").write_text(
            ".venv\n__pycache__/\n.DS_Store\n*.sqlite3",
            encoding="utf-8",
        )
        (self.bundle / "source").mkdir(parents=True)
        (self.bundle / "scripts").mkdir(parents=True)
        (self.bundle / "Dockerfile").write_text(
            "FROM python:3.12-slim\n",
            encoding="utf-8",
        )
        (self.bundle / "Jenkinsfile").write_text(
            "pipeline {\n"
            "  sh '''\n"
            "    test -f Dockerfile\n"
            "    test -f docker-compose.yml\n"
            "    test -f source/Dockerfile\n"
            "    test -d source\n"
            "  '''\n"
            "}\n",
            encoding="utf-8",
        )
        (self.bundle / "scripts" / "validate.sh").write_text(
            "test -f Dockerfile\n"
            "test -f docker-compose.yml\n"
            "test -f source/Dockerfile\n",
            encoding="utf-8",
        )
        (self.bundle / ".dockerignore").write_text(
            ".git\n.env\n.env.*\n",
            encoding="utf-8",
        )
        (self.bundle / ".gitignore").write_text(
            ".env\n.env.*\n!.env.example\n*.log\n.deployx-backup/\n",
            encoding="utf-8",
        )
        (self.bundle / "docker-compose.yml").write_text(
            "services:\n"
            "  app:\n"
            "    build:\n"
            "      context: ./source\n"
            "      dockerfile: Dockerfile\n",
            encoding="utf-8",
        )
        (self.bundle / "DEPLOYMENT-README.md").write_text(
            "# Generated deployment\n",
            encoding="utf-8",
        )

        self.previous_workspace = worker_api.WORKSPACE
        self.previous_artifacts = worker_api.ARTIFACT_DIR
        worker_api.WORKSPACE = str(self.workspace)
        worker_api.ARTIFACT_DIR = str(self.artifacts)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), worker_api.WorkerHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        worker_api.WORKSPACE = self.previous_workspace
        worker_api.ARTIFACT_DIR = self.previous_artifacts
        self.temp.cleanup()

    def post_json(self, path, payload):
        request = Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_preview_and_apply_work_through_worker_http_api(self):
        status, preview = self.post_json(
            "/preview-configs",
            {"repository": "demo-repo"},
        )

        self.assertEqual(status, 200)
        self.assertEqual(preview["status"], "success")
        self.assertEqual(preview["summary"]["create"], 6)
        self.assertEqual(preview["summary"]["merge"], 1)
        self.assertTrue(preview["preview_id"])

        status, applied = self.post_json(
            "/apply-configs",
            {
                "repository": "demo-repo",
                "preview_id": preview["preview_id"],
                "approved_files": [
                    "Dockerfile",
                    "docker-compose.yml",
                    "DEPLOYMENT-README.md",
                    "Jenkinsfile",
                    "scripts/validate.sh",
                    ".gitignore",
                ],
                "overwrite_files": [],
            },
        )

        self.assertEqual(status, 200)
        self.assertEqual(applied["status"], "success")
        self.assertTrue((self.repository / "Dockerfile").is_file())
        self.assertIn(
            "context: .",
            (self.repository / "docker-compose.yml").read_text(encoding="utf-8"),
        )
        self.assertFalse((self.repository / "source").exists())
        applied_jenkins = (self.repository / "Jenkinsfile").read_text(encoding="utf-8")
        applied_validate = (
            self.repository / "scripts" / "validate.sh"
        ).read_text(encoding="utf-8")
        for content in (applied_jenkins, applied_validate):
            self.assertIn("test -f .dockerignore", content)
            self.assertNotIn("source/Dockerfile", content)
            self.assertNotIn("test -d source", content)
        merged_ignore = (self.repository / ".gitignore").read_text(encoding="utf-8")
        for rule in (".venv", "__pycache__/", ".DS_Store", "*.sqlite3",
                     ".env", ".env.*", "!.env.example", "*.log", ".deployx-backup/"):
            self.assertIn(rule, merged_ignore)
        ignore_backup = (
            self.repository
            / ".deployx-backup"
            / preview["preview_id"]
            / ".gitignore"
        )
        self.assertTrue(ignore_backup.is_file())

    def test_worker_api_requires_explicit_overwrite_approval(self):
        existing = self.repository / "docker-compose.yml"
        existing.write_text("services:\n  existing: {}\n", encoding="utf-8")

        _, preview = self.post_json(
            "/preview-configs",
            {"repository": "demo-repo"},
        )
        compose_entry = next(
            item for item in preview["files"]
            if item["path"] == "docker-compose.yml"
        )
        self.assertEqual(compose_entry["status"], "conflict")

        payload = {
            "repository": "demo-repo",
            "preview_id": preview["preview_id"],
            "approved_files": ["Dockerfile", "docker-compose.yml"],
            "overwrite_files": [],
        }
        with self.assertRaises(HTTPError) as error:
            self.post_json("/apply-configs", payload)
        self.assertEqual(error.exception.code, 409)
        self.assertFalse((self.repository / "Dockerfile").exists())

        payload["overwrite_files"] = ["docker-compose.yml"]
        status, applied = self.post_json("/apply-configs", payload)
        self.assertEqual(status, 200)
        self.assertEqual(applied["status"], "success")
        backup = (
            self.repository
            / ".deployx-backup"
            / preview["preview_id"]
            / "docker-compose.yml"
        )
        self.assertEqual(
            backup.read_text(encoding="utf-8"),
            "services:\n  existing: {}\n",
        )


if __name__ == "__main__":
    unittest.main()
