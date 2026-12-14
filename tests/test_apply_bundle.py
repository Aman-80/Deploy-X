"""Regression tests for generated bundle preview, diff and apply safety."""

from pathlib import Path
import tempfile
import unittest

from pipeline.generators.apply_bundle import (
    PreviewError,
    apply_preview,
    create_preview,
)


class ApplyBundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.repository = base / "repository"
        self.bundle = base / "bundle"
        self.repository.mkdir()
        (self.repository / ".git").mkdir()
        (self.repository / ".gitignore").write_text(
            ".venv\n__pycache__/\n.DS_Store\n*.sqlite3",
            encoding="utf-8",
        )
        (self.bundle / "scripts").mkdir(parents=True)
        (self.bundle / "source").mkdir()

        (self.bundle / "Dockerfile").write_text(
            "FROM nginx:alpine\nCOPY . /usr/share/nginx/html\n",
            encoding="utf-8",
        )
        (self.bundle / "Jenkinsfile").write_text(
            "pipeline {\n"
            "  stages {\n"
            "    stage('Preflight') {\n"
            "      steps {\n"
            "        sh '''\n"
            "          test -f Dockerfile\n"
            "          test -f docker-compose.yml\n"
            "          test -f source/Dockerfile\n"
            "          test -f nginx.conf\n"
            "          test -d source\n"
            "        '''\n"
            "      }\n"
            "    }\n"
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        (self.bundle / "scripts" / "validate.sh").write_text(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            "test -f docker-compose.yml\n"
            "test -f Dockerfile\n"
            "test -f nginx.conf\n"
            "test -f source/Dockerfile\n"
            "docker compose config -q\n",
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
            "# Generated deployment\n"
            "- `source/`: separate source snapshot used as the Docker build context.\n"
            "- `source/.dockerignore`: excludes secrets, caches and environment files from image build context.\n",
            encoding="utf-8",
        )
        (self.bundle / "scripts" / "build.sh").write_text(
            "docker compose build app\n",
            encoding="utf-8",
        )
        # The source snapshot is deliberately not part of the apply set.
        (self.bundle / "source" / "Dockerfile").write_text(
            "FROM nginx:alpine\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_preview_is_read_only_and_rebases_compose_build_context(self):
        preview = create_preview("demo-repo", self.repository, self.bundle)

        self.assertEqual(preview["status"], "success")
        self.assertEqual(preview["summary"]["create"], 7)
        compose_preview = next(
            item for item in preview["files"]
            if item["path"] == "docker-compose.yml"
        )
        self.assertIn("context: .", compose_preview["content_preview"])
        self.assertNotIn("context: ./source", compose_preview["content_preview"])
        readme_preview = next(
            item for item in preview["files"]
            if item["path"] == "DEPLOYMENT-README.md"
        )
        self.assertIn(
            "applied Compose file builds from the repository root",
            readme_preview["content_preview"],
        )
        self.assertNotIn("- `source/`:", readme_preview["content_preview"])
        self.assertFalse((self.repository / "Dockerfile").exists())
        self.assertFalse((self.repository / "source").exists())

    def test_apply_adapts_jenkins_and_validation_preflight_to_repository_root(self):
        preview = create_preview("demo-repo", self.repository, self.bundle)
        jenkins = next(item for item in preview["files"] if item["path"] == "Jenkinsfile")
        validation = next(
            item for item in preview["files"]
            if item["path"] == "scripts/validate.sh"
        )

        for content in (jenkins["content_preview"], validation["content_preview"]):
            self.assertIn("test -f .dockerignore", content)
            self.assertNotIn("source/Dockerfile", content)
            self.assertNotIn("test -d source", content)

        applied = apply_preview(
            "demo-repo",
            preview["preview_id"],
            ["Jenkinsfile", "scripts/validate.sh"],
        )
        self.assertEqual(applied["status"], "success")

        applied_jenkins = (self.repository / "Jenkinsfile").read_text(encoding="utf-8")
        applied_validation = (
            self.repository / "scripts" / "validate.sh"
        ).read_text(encoding="utf-8")
        for content in (applied_jenkins, applied_validation):
            self.assertIn("test -f .dockerignore", content)
            self.assertNotIn("source/Dockerfile", content)
            self.assertNotIn("test -d source", content)

    def test_gitignore_preview_merges_rules_and_preserves_existing_file(self):
        preview = create_preview("demo-repo", self.repository, self.bundle)
        entry = next(item for item in preview["files"] if item["path"] == ".gitignore")

        self.assertEqual(entry["status"], "merge")
        for rule in (".venv", "__pycache__/", ".DS_Store", "*.sqlite3",
                     ".env", ".env.*", "!.env.example", "*.log", ".deployx-backup/"):
            self.assertIn(rule, entry["content_preview"])
        self.assertIn("\\ No newline at end of existing file", entry["diff"])
        self.assertNotIn("\\ No newline at end of generated file", entry["diff"])
        self.assertNotIn("*.sqlite3+!", entry["diff"])
        self.assertEqual(
            (self.repository / ".gitignore").read_text(encoding="utf-8"),
            ".venv\n__pycache__/\n.DS_Store\n*.sqlite3",
        )

        applied = apply_preview(
            "demo-repo",
            preview["preview_id"],
            [".gitignore"],
        )
        self.assertEqual(applied["status"], "success")
        self.assertIn(".gitignore", applied["applied_files"])
        final_text = (self.repository / ".gitignore").read_text(encoding="utf-8")
        for rule in (".venv", "__pycache__/", ".DS_Store", "*.sqlite3",
                     ".env", ".env.*", "!.env.example", "*.log", ".deployx-backup/"):
            self.assertIn(rule, final_text)

        backup = (
            self.repository
            / ".deployx-backup"
            / preview["preview_id"]
            / ".gitignore"
        )
        self.assertEqual(
            backup.read_text(encoding="utf-8"),
            ".venv\n__pycache__/\n.DS_Store\n*.sqlite3",
        )

    def test_existing_file_requires_explicit_overwrite_and_is_backed_up(self):
        existing_compose = self.repository / "docker-compose.yml"
        existing_compose.write_text("services:\n  old-app: {}\n", encoding="utf-8")

        preview = create_preview("demo-repo", self.repository, self.bundle)
        compose_entry = next(
            item for item in preview["files"]
            if item["path"] == "docker-compose.yml"
        )
        self.assertEqual(compose_entry["status"], "conflict")
        self.assertIn("--- existing/docker-compose.yml", compose_entry["diff"])
        self.assertIn("+++ generated/docker-compose.yml", compose_entry["diff"])

        selected = ["Dockerfile", "docker-compose.yml"]
        with self.assertRaises(PreviewError):
            apply_preview("demo-repo", preview["preview_id"], selected)

        # The rejected attempt must not partially create Dockerfile.
        self.assertFalse((self.repository / "Dockerfile").exists())
        self.assertEqual(
            existing_compose.read_text(encoding="utf-8"),
            "services:\n  old-app: {}\n",
        )

        applied = apply_preview(
            "demo-repo",
            preview["preview_id"],
            selected,
            overwrite_files=["docker-compose.yml"],
        )
        self.assertEqual(applied["status"], "success")
        self.assertIn("Dockerfile", applied["applied_files"])
        self.assertIn("docker-compose.yml", applied["applied_files"])
        self.assertIn("context: .", existing_compose.read_text(encoding="utf-8"))

        backup = (
            self.repository
            / ".deployx-backup"
            / preview["preview_id"]
            / "docker-compose.yml"
        )
        self.assertTrue(backup.is_file())
        self.assertEqual(
            backup.read_text(encoding="utf-8"),
            "services:\n  old-app: {}\n",
        )
        self.assertFalse((self.repository / "source").exists())

    def test_apply_rejects_files_changed_after_preview(self):
        preview = create_preview("demo-repo", self.repository, self.bundle)
        (self.repository / "Dockerfile").write_text(
            "# added after preview\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(PreviewError, "changed after preview"):
            apply_preview(
                "demo-repo",
                preview["preview_id"],
                ["Dockerfile"],
            )

        self.assertEqual(
            (self.repository / "Dockerfile").read_text(encoding="utf-8"),
            "# added after preview\n",
        )

    def test_apply_rejects_paths_outside_generated_file_allowlist(self):
        preview = create_preview("demo-repo", self.repository, self.bundle)

        with self.assertRaisesRegex(PreviewError, "path is not safe"):
            apply_preview(
                "demo-repo",
                preview["preview_id"],
                ["../outside.txt"],
            )

    def test_alternate_compose_filename_blocks_generated_compose_apply(self):
        (self.repository / "compose.yaml").write_text(
            "services:\\n  original: {}\\n",
            encoding="utf-8",
        )
        preview = create_preview("demo-repo", self.repository, self.bundle)
        compose_entry = next(
            item for item in preview["files"]
            if item["path"] == "docker-compose.yml"
        )

        self.assertEqual(compose_entry["status"], "blocked")
        self.assertIn("compose.yaml", compose_entry["reason"])

        with self.assertRaisesRegex(PreviewError, "Other Compose file"):
            apply_preview(
                "demo-repo",
                preview["preview_id"],
                ["Dockerfile", "docker-compose.yml"],
            )
        self.assertFalse((self.repository / "Dockerfile").exists())

    def test_new_preview_invalidates_previous_approval_token(self):
        old_preview = create_preview("demo-repo", self.repository, self.bundle)
        create_preview("demo-repo", self.repository, self.bundle)

        with self.assertRaisesRegex(PreviewError, "expired or not found"):
            apply_preview(
                "demo-repo",
                old_preview["preview_id"],
                ["Dockerfile"],
            )
        self.assertFalse((self.repository / "Dockerfile").exists())


if __name__ == "__main__":
    unittest.main()
