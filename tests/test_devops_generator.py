"""Focused unit tests for the generated Docker deployment bundle.

Run with: python -m unittest discover -s tests
These tests do not invoke Docker, Jenkins or application code.
"""

from pathlib import Path
import sys
import tempfile
import unittest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from pipeline.generate_configs import generate_configs
from pipeline.generators.devops_assets import (
    compose_environment_block,
    detect_environment_variables,
    render_env_example,
    write_support_files,
)


class DevOpsAssetTests(unittest.TestCase):
    def test_detects_python_and_node_runtime_environment_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app.py").write_text(
                'import os\nDATABASE_URL = os.getenv("DATABASE_URL")\n',
                encoding="utf-8",
            )
            (root / "server.js").write_text(
                'const port = process.env.PORT;\n',
                encoding="utf-8",
            )

            detected = detect_environment_variables(root, "Express", 3000)

        self.assertEqual(
            detected,
            {
                "DATABASE_URL": "",
                "NODE_ENV": "production",
                "PORT": "3000",
            },
        )

    def test_environment_template_uses_placeholders_not_secrets(self):
        environment = {
            "DATABASE_URL": "",
            "NODE_ENV": "production",
            "PORT": "3000",
        }

        example = render_env_example(environment)
        compose = compose_environment_block(environment)

        self.assertIn("DATABASE_URL=CHANGE_ME", example)
        self.assertIn("NODE_ENV=production", example)
        self.assertIn('DATABASE_URL: "${DATABASE_URL:-}"', compose)
        self.assertIn('PORT: "${PORT:-3000}"', compose)

    def test_support_files_are_written_to_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "bundle"
            generated = write_support_files(
                bundle,
                image_name="sample-app",
                host_port=8081,
                environment_variables={"API_KEY": ""},
            )

            for relative_path in generated:
                self.assertTrue((bundle / relative_path).is_file(), relative_path)

            self.assertIn("API_KEY=CHANGE_ME", (bundle / ".env.example").read_text())
            self.assertIn(".env", (bundle / ".gitignore").read_text())
            self.assertIn("docker compose build app", (bundle / "scripts/build.sh").read_text())
            self.assertIn("DEPLOYX_TEST_COMMAND", (bundle / "scripts/test.sh").read_text())
            self.assertIn("ROLLBACK_IMAGE", (bundle / "scripts/rollback.sh").read_text())

    def test_static_project_generates_complete_review_bundle_without_modifying_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "demo-site"
            bundle = Path(directory) / "generated"
            root.mkdir()
            (root / "index.html").write_text(
                "<html><body>Demo</body></html>",
                encoding="utf-8",
            )

            result = generate_configs(
                project_path=str(root),
                output_path=str(bundle),
                detection={
                    "project_type": "static",
                    "framework": "Static Website",
                    "entry_point": "index.html",
                    "recommendations": [],
                },
            )

            expected = {
                "Dockerfile",
                ".dockerignore",
                "docker-compose.yml",
                "Jenkinsfile",
                "nginx.conf",
                ".env.example",
                ".gitignore",
                "Makefile",
                "scripts/validate.sh",
                "scripts/test.sh",
                "scripts/build.sh",
                "scripts/deploy.sh",
                "scripts/healthcheck.sh",
                "scripts/rollback.sh",
                "DEPLOYMENT-README.md",
                "source/Dockerfile",
                "source/.dockerignore",
            }

            self.assertEqual(result["status"], "success")
            self.assertTrue(expected.issubset(set(result["generated_files"])))
            dockerignore = (bundle / ".dockerignore").read_text(encoding="utf-8")
            self.assertIn(".deployx-backup", dockerignore)
            self.assertIn("docker-compose.yml", dockerignore)
            self.assertIn("DEPLOYMENT-README.md", dockerignore)
            self.assertIn("scripts/deploy.sh", dockerignore)
            compose = (bundle / "docker-compose.yml").read_text(encoding="utf-8")
            self.assertIn(
                'image: "${DEPLOYX_IMAGE:-deployx/demo-site:generated}"',
                compose,
            )
            self.assertEqual(
                (root / "index.html").read_text(encoding="utf-8"),
                "<html><body>Demo</body></html>",
            )
            self.assertIn(
                "bash scripts/healthcheck.sh",
                (bundle / "Jenkinsfile").read_text(encoding="utf-8"),
            )


    def test_flask_project_generates_reverse_proxy_environment_and_persistent_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "flask-demo"
            bundle = Path(directory) / "generated"
            root.mkdir()
            app_source = (
                'import os\n'
                'from flask import Flask\n'
                'app = Flask(__name__)\n'
                'DB_PATH = "/data/app.db"\n'
                'DATABASE_URL = os.getenv("DATABASE_URL")\n'
                'PORT = int(os.getenv("PORT", "5000"))\n'
                '@app.route("/")\n'
                'def home():\n'
                '    return "hello"\n'
            )
            (root / "app.py").write_text(app_source, encoding="utf-8")
            (root / "requirements.txt").write_text("Flask\n", encoding="utf-8")
            (root / ".env").write_text(
                "DATABASE_URL=must-not-be-copied\n",
                encoding="utf-8",
            )

            result = generate_configs(
                project_path=str(root),
                output_path=str(bundle),
                detection={
                    "project_type": "python",
                    "framework": "Flask",
                    "entry_point": "app.py",
                    "recommendations": [],
                },
            )

            compose = (bundle / "docker-compose.yml").read_text(encoding="utf-8")
            nginx = (bundle / "nginx.conf").read_text(encoding="utf-8")
            dockerfile = (bundle / "source" / "Dockerfile").read_text(encoding="utf-8")
            env_example = (bundle / ".env.example").read_text(encoding="utf-8")

            self.assertEqual(result["status"], "success")
            self.assertIn('image: "${DEPLOYX_IMAGE:-deployx/flask-demo:generated}"', compose)
            self.assertIn('      - "5000"', compose)
            self.assertIn('DATABASE_URL: "${DATABASE_URL:-}"', compose)
            self.assertIn('PORT: "${PORT:-5000}"', compose)
            self.assertIn("app-data:/data", compose)
            self.assertIn("app-data:", compose)
            self.assertIn('proxy_pass http://app:5000;', nginx)
            self.assertIn('proxy_set_header X-Forwarded-For', nginx)
            self.assertIn('CMD ["gunicorn"', dockerfile)
            self.assertIn("USER app", dockerfile)
            self.assertIn("mkdir -p /data", dockerfile)
            self.assertIn("DATABASE_URL=CHANGE_ME", env_example)
            self.assertFalse((bundle / "source" / ".env").exists())
            self.assertEqual((root / "app.py").read_text(encoding="utf-8"), app_source)
            self.assertFalse(result["application_code_executed"])
            self.assertFalse(result["build_or_deploy_executed"])


if __name__ == "__main__":
    unittest.main()
