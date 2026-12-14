
from flask import Flask, jsonify, render_template, request, send_file
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

import sqlite3
import os
import re
import json


app = Flask(__name__)

DB_PATH = "/data/deployx.db"
REPOSITORIES_PATH = "/repositories"
WORKER_API_URL = "http://deployx-worker-api:8000"
GUI_CONTROLLER_URL = "http://deployx-gui:6082"
DOCKER_API_URL = os.environ.get(
    "DOCKER_API_URL",
    "http://docker-monitoring-gateway:8080"
)


def get_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS repositories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                branch TEXT NOT NULL DEFAULT 'main',
                created_at TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS pipeline_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repository_id INTEGER NOT NULL,
                repository_name TEXT NOT NULL,
                branch TEXT NOT NULL,
                stage TEXT NOT NULL DEFAULT 'queued',
                status TEXT NOT NULL DEFAULT 'queued',
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_seconds REAL,
                logs TEXT NOT NULL DEFAULT ''
            )
        """)


init_db()


def valid_github_url(url):
    if not isinstance(url, str):
        return False

    parsed = urlparse(url)

    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        return False

    parts = parsed.path.strip("/").split("/")

    if len(parts) != 2:
        return False

    username, repository = parts

    return all(
        re.fullmatch(r"[A-Za-z0-9-]+", part) is not None
        for part in (username, repository.removesuffix(".git"))
    )


def get_repository_folder(url):
    path = urlparse(url).path.strip("/")
    return path.split("/")[-1].removesuffix(".git")


def get_repository(repository_id):
    with get_db() as db:
        return db.execute(
            """
            SELECT id, name, url, branch, created_at
            FROM repositories
            WHERE id = ?
            """,
            (repository_id,)
        ).fetchone()


def worker_get(endpoint, timeout=30):
    worker_request = Request(
        f"{WORKER_API_URL}/{endpoint}",
        headers={"Accept": "application/json"},
        method="GET"
    )

    try:
        with urlopen(worker_request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
            return jsonify(result), response.status

    except HTTPError as error:
        try:
            result = json.loads(error.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            result = {"error": "The DeployX worker request failed."}
        return jsonify(result), error.code

    except (URLError, TimeoutError, OSError) as error:
        return jsonify({
            "error": "Could not reach the DeployX worker.",
            "details": str(error)
        }), 502

    except (ValueError, UnicodeDecodeError):
        return jsonify({
            "error": "The worker returned an invalid response."
        }), 502


def worker_post(endpoint, payload, timeout=65):
    body = json.dumps(payload).encode("utf-8")

    worker_request = Request(
        f"{WORKER_API_URL}/{endpoint}",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST"
    )

    try:
        with urlopen(worker_request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
            return jsonify(result), response.status

    except HTTPError as error:
        try:
            result = json.loads(error.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            result = {"error": "The DeployX worker request failed."}

        return jsonify(result), error.code

    except (URLError, TimeoutError, OSError) as error:
        return jsonify({
            "error": "Could not reach the DeployX worker.",
            "details": str(error)
        }), 502

    except (ValueError, UnicodeDecodeError):
        return jsonify({
            "error": "The worker returned an invalid response."
        }), 502


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/health")
def health():
    return jsonify({"status": "healthy"}), 200


@app.get("/api/status")
def status():
    with get_db() as db:
        count = db.execute(
            "SELECT COUNT(*) FROM repositories"
        ).fetchone()[0]

    return jsonify({
        "project": "DeployX",
        "status": "running",
        "repositories": count,
        "timestamp": datetime.now(timezone.utc).isoformat()
    })

@app.get("/api/deployments")
def list_managed_deployments():
    return worker_get("deployments", timeout=45)


@app.get("/api/deployments/<repo_name>/logs")
def get_managed_deployment_logs(repo_name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", repo_name):
        return jsonify({"error": "Invalid repository name."}), 400

    tail = request.args.get("tail", "100")
    if not re.fullmatch(r"\d{1,3}", tail):
        return jsonify({"error": "Log tail must be a number from 20 to 500."}), 400
    if not 20 <= int(tail) <= 500:
        return jsonify({"error": "Log tail must be a number from 20 to 500."}), 400

    endpoint = (
        f"deployments/{repo_name}/logs?"
        + urlencode({"tail": tail})
    )
    return worker_get(endpoint, timeout=30)


@app.post("/api/deployments/<repo_name>/action")
def manage_deployment_action(repo_name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", repo_name):
        return jsonify({"error": "Invalid repository name."}), 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("action") not in {"start", "stop", "restart"}:
        return jsonify({"error": "Action must be start, stop, or restart."}), 400

    return worker_post(
        f"deployments/{repo_name}/action",
        {"action": data["action"]},
        timeout=90
    )


@app.get("/api/containers")
def list_docker_containers():
    try:
        docker_request = Request(
            f"{DOCKER_API_URL}/containers/json?all=1",
            headers={"Accept": "application/json"},
            method="GET"
        )

        with urlopen(docker_request, timeout=5) as response:
            containers = json.loads(
                response.read().decode("utf-8")
            )

        if not isinstance(containers, list):
            return jsonify({
                "error": "Unexpected response from Docker API"
            }), 502

        container_list = []

        for container in containers:
            ports = container.get("Ports") or []
            names = container.get("Names") or []

            container_list.append({
                "id": container.get("Id", "")[:12],
                "name": ", ".join(
                    name.lstrip("/")
                    for name in names
                    if isinstance(name, str)
                ),
                "image": container.get("Image", "Unknown"),
                "state": container.get("State", "unknown"),
                "status": container.get("Status", ""),
                "ports": [
                    {
                        "ip": port.get("IP", ""),
                        "private": port.get("PrivatePort"),
                        "public": port.get("PublicPort"),
                        "type": port.get("Type", "")
                    }
                    for port in ports
                    if isinstance(port, dict)
                ]
            })

        return jsonify({
            "containers": container_list,
            "count": len(container_list),
            "timestamp": datetime.now(timezone.utc).isoformat()
        })

    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
        return jsonify({
            "error": "Docker monitoring is unavailable",
            "details": str(error)
        }), 502

def pipeline_run_commands(run):
    """Return reproducible PowerShell and worker commands for a pipeline run."""
    try:
        payload = json.loads(run.get("logs") or "{}")
    except (ValueError, TypeError):
        payload = {}

    if not isinstance(payload, dict):
        payload = {}

    recorded = payload.get("commands")
    if isinstance(recorded, list) and recorded:
        return recorded

    stage = str(run.get("stage") or "").lower()
    repository_id = run.get("repository_id")
    repository_name = str(run.get("repository_name") or "repository")
    repository_url = run.get("repository_url") or ""
    repository_slug = get_repository_folder(repository_url) if repository_url else repository_name
    project_path = f"/workspace/{repository_slug}"

    copyable_worker_command = None
    if payload.get("deployment_url") or stage in {"deployed", "image_deployment", "image_deploy_failed"}:
        action = "deploy-image"
        worker_command = "docker run --detach (managed image deployment)"
        environment = f"DOCKER_HOST=tcp://deployx-builder:2375; image=deployx/{repository_slug.lower()}:latest"
        detail = (
            f"Container: {payload.get('container', 'deployment container')}; "
            f"URL: {payload.get('deployment_url', 'see deployment result')}; "
            f"health: {payload.get('health', run.get('status', 'unknown'))}."
        )
    elif payload.get("image") or "image_build" in stage:
        action = "build-image"
        worker_command = "python /pipeline/build_image.py"
        generated_source = f"/artifacts/generated-configs/{repository_slug}/source"
        environment = (
            f"PROJECT_PATH={generated_source}; IMAGE_NAME={repository_slug}; "
            "DOCKER_HOST=tcp://deployx-builder:2375"
        )
        copyable_worker_command = (
            f"docker exec -e PROJECT_PATH={generated_source} "
            f"-e IMAGE_NAME={repository_slug} deployx-worker-api "
            "python /pipeline/build_image.py"
        )
        detail = (
            f"Image: {payload.get('image', 'deployx/' + repository_slug.lower() + ':latest')}; "
            f"image ID: {payload.get('image_id', 'see run logs')}."
        )
    elif payload.get("generated_files") or "config_generation" in stage:
        action = "generate-configs"
        worker_command = "python /pipeline/generate_configs.py"
        environment = (
            f"PROJECT_PATH={project_path}; "
            f"GENERATED_CONFIG_PATH=/artifacts/generated-configs/{repository_slug}"
        )
        detail = (
            f"Generated files: {', '.join(payload.get('generated_files', [])) or 'see run logs'}. "
            "Use the dashboard API command to repeat this safely because it archives an older bundle first."
        )
    elif payload.get("artifact") or stage in {"build", "build_failed"}:
        action = "build"
        worker_command = "python /pipeline/build_project.py"
        environment = f"PROJECT_PATH={project_path}"
        copyable_worker_command = (
            f"docker exec -e PROJECT_PATH={project_path} deployx-worker-api "
            "python /pipeline/build_project.py"
        )
        detail = (
            f"Artifact: {payload.get('artifact', 'see run logs')}; "
            f"files: {payload.get('file_count', 'see run logs')}."
        )
    elif payload.get("checks") is not None or stage in {"validation", "validation_failed"}:
        action = "test"
        worker_command = "python /pipeline/test_project.py"
        environment = f"PROJECT_PATH={project_path}"
        copyable_worker_command = (
            f"docker exec -e PROJECT_PATH={project_path} deployx-worker-api "
            "python /pipeline/test_project.py"
        )
        detail = (
            f"Checked: {payload.get('checked_count', len(payload.get('checks', [])))} file(s); "
            f"validation status: {payload.get('status', run.get('status'))}."
        )
    else:
        return []

    replay_command = (
        f'Invoke-RestMethod -Method Post -Uri '
        f'"http://localhost:5001/api/repositories/{repository_id}/{action}"'
    )
    outcome = "success" if run.get("status") == "success" else (
        "failed" if run.get("status") == "failed" else "ready"
    )
    commands = [
        {
            "label": "Repeat this action from PowerShell",
            "command": replay_command,
            "status": "ready",
            "executed": False,
            "result": "Re-runs the same operation through the DeployX dashboard API.",
        },
        {
            "label": "Worker command",
            "command": copyable_worker_command or worker_command,
            "copyable": copyable_worker_command is not None,
            "executed_command": worker_command,
            "environment": environment,
            "status": outcome,
            "executed": True,
            "result": detail,
        },
    ]

    if action == "build-image":
        commands.append({
            "label": "Docker image build operation",
            "command": (
                f'docker build --file <temporary-safe-context>/Dockerfile '
                f'--tag deployx/{repository_slug.lower()}:latest '
                f'<temporary-safe-context>'
            ),
            "copyable": False,
            "status": outcome,
            "executed": True,
            "result": (
                "DeployX copied a filtered source snapshot to a temporary build context, "
                "then invoked Docker BuildKit. The temporary context is removed after the run; "
                "use the PowerShell replay command to repeat it safely."
            ),
        })

    return commands


@app.get("/api/pipeline-runs")
def list_pipeline_runs():
    with get_db() as db:
        rows = db.execute("""
            SELECT
                pipeline_runs.id,
                pipeline_runs.repository_id,
                pipeline_runs.repository_name,
                pipeline_runs.branch,
                pipeline_runs.stage,
                pipeline_runs.status,
                pipeline_runs.started_at,
                pipeline_runs.finished_at,
                pipeline_runs.duration_seconds,
                pipeline_runs.logs,
                repositories.url AS repository_url
            FROM pipeline_runs
            LEFT JOIN repositories
                ON repositories.id = pipeline_runs.repository_id
            ORDER BY pipeline_runs.id DESC
            LIMIT 100
        """).fetchall()

    runs = []
    for row in rows:
        run = dict(row)
        run["command_records"] = pipeline_run_commands(run)
        runs.append(run)

    return jsonify(runs), 200


@app.get("/api/pipeline-runs/<int:run_id>/artifact")
def download_pipeline_artifact(run_id):
    with get_db() as db:
        run = db.execute(
            """
            SELECT status, logs
            FROM pipeline_runs
            WHERE id = ?
            """,
            (run_id,)
        ).fetchone()

    if run is None:
        return jsonify({"error": "Pipeline run not found."}), 404

    if run["status"] != "success":
        return jsonify({
            "error": "Only successful pipeline runs can be downloaded."
        }), 409

    try:
        result = json.loads(run["logs"])
    except (ValueError, TypeError):
        return jsonify({
            "error": "Build artifact information is invalid."
        }), 500

    artifact = result.get("artifact")

    if (
        not isinstance(artifact, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,149}\.zip", artifact)
    ):
        return jsonify({
            "error": "This pipeline run has no downloadable ZIP artifact."
        }), 404

    artifact_root = os.path.realpath("/artifacts")
    candidate = os.path.join(artifact_root, artifact)
    artifact_path = os.path.realpath(candidate)

    if (
        os.path.islink(candidate)
        or os.path.commonpath([artifact_root, artifact_path]) != artifact_root
        or not os.path.isfile(artifact_path)
    ):
        return jsonify({
            "error": "Artifact file was not found in storage."
        }), 404

    return send_file(
        artifact_path,
        mimetype="application/zip",
        as_attachment=True,
        download_name=artifact
    )




@app.get("/api/repositories")
def list_repositories():
    with get_db() as db:
        rows = db.execute(
            "SELECT * FROM repositories ORDER BY id DESC"
        ).fetchall()

    return jsonify([dict(row) for row in rows])


@app.delete("/api/repositories/<int:repository_id>")
def remove_repository(repository_id):
    repo = get_repository(repository_id)

    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", repo_name):
        return jsonify({"error": "Repository checkout path is invalid."}), 400

    worker_response, worker_status = worker_post(
        "remove-repository",
        {"repository": repo_name},
        timeout=60
    )
    worker_result = worker_response.get_json(silent=True) or {
        "error": "No valid response from repository cleanup worker."
    }

    if worker_status != 200 or worker_result.get("status") != "success":
        return jsonify(worker_result), worker_status

    with get_db() as db:
        db.execute(
            "DELETE FROM repositories WHERE id = ?",
            (repository_id,)
        )

    return jsonify({
        "status": "success",
        "message": f"{repo['name']} was removed from DeployX.",
        "repository_id": repository_id,
        "checkout_removed": worker_result.get("checkout_removed", False),
        "github_repository_deleted": False,
        "docker_images_preserved": True,
        "deployment_containers_preserved": True,
        "generated_artifacts_preserved": True,
        "pipeline_history_preserved": True,
    }), 200


@app.get("/api/repositories/<int:repository_id>/detect")
def detect_repository_project(repository_id):
    repo = get_repository(repository_id)

    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    root = os.path.join(REPOSITORIES_PATH, repo_name)

    if not os.path.isdir(root):
        return jsonify({
            "error": "Repository has not been checked out yet."
        }), 404

    detected_files = []

    for current_dir, dirs, files in os.walk(root):
        dirs[:] = [
            directory for directory in dirs
            if directory != ".git"
        ]

        for filename in files:
            relative_path = os.path.relpath(
                os.path.join(current_dir, filename),
                root
            )
            detected_files.append(relative_path)

    top_level_files = set(detected_files)

    python_files = sorted(
        filename for filename in detected_files
        if filename.endswith(".py")
    )

    if "package.json" in top_level_files:
        project_type = "nodejs"
        language = "JavaScript"
        detected = ["package.json"]

    elif python_files:
        project_type = "python"
        language = "Python"
        detected = python_files[:20]

    elif "Dockerfile" in top_level_files:
        project_type = "docker"
        language = "Docker"
        detected = ["Dockerfile"]

    else:
        project_type = "unknown"
        language = "unknown"
        detected = sorted(top_level_files)[:20]

    return jsonify({
        "repository_id": repo["id"],
        "repository": repo["name"],
        "branch": repo["branch"],
        "project_type": project_type,
        "language": language,
        "detected_files": detected
    }), 200


@app.post("/api/repositories/<int:repository_id>/checkout")
def checkout_repository(repository_id):
    repo = get_repository(repository_id)

    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    repository_path = os.path.join(REPOSITORIES_PATH, repo_name)

    if os.path.isdir(repository_path):
        git_directory = os.path.join(repository_path, ".git")

        if os.path.isdir(git_directory):
            return jsonify({
                "status": "already_checked_out",
                "repository": repo["name"],
                "branch": repo["branch"],
                "message": (
                    "Repository already exists in persistent storage. "
                    "Duplicate checkout skipped."
                )
            }), 200

        return jsonify({
            "error": (
                "A directory with this repository name already exists, "
                "but it is not a valid Git checkout. Manual review is needed."
            )
        }), 409

    return worker_post(
        "checkout",
        {
            "url": repo["url"],
            "branch": repo["branch"]
        },
        timeout=130
    )


@app.post("/api/repositories/<int:repository_id>/test")
def test_repository(repository_id):
    repo = get_repository(repository_id)

    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    repository_path = os.path.join(REPOSITORIES_PATH, repo_name)

    if not os.path.isdir(repository_path):
        return jsonify({
            "error": "Repository has not been checked out yet."
        }), 404

    started = datetime.now(timezone.utc)

    with get_db() as db:
        cursor = db.execute(
            """
            INSERT INTO pipeline_runs (
                repository_id, repository_name, branch,
                stage, status, started_at, logs
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo["id"],
                repo["name"],
                repo["branch"],
                "validation",
                "running",
                started.isoformat(),
                "Project validation started."
            )
        )
        run_id = cursor.lastrowid

    response, http_status = worker_post(
        "test",
        {"repository": repo_name},
        timeout=65
    )

    result = response.get_json(silent=True) or {
        "error": "No valid response from worker."
    }

    passed = http_status == 200 and result.get("status") == "passed"
    final_status = "success" if passed else "failed"

    finished = datetime.now(timezone.utc)
    duration = round((finished - started).total_seconds(), 2)
    logs = json.dumps(result)[:10000]

    with get_db() as db:
        db.execute(
            """
            UPDATE pipeline_runs
            SET status = ?, stage = ?, finished_at = ?,
                duration_seconds = ?, logs = ?
            WHERE id = ?
            """,
            (
                final_status,
                "completed" if passed else "validation_failed",
                finished.isoformat(),
                duration,
                logs,
                run_id
            )
        )

    result["run_id"] = run_id
    result["pipeline_status"] = final_status
    result["duration_seconds"] = duration

    return jsonify(result), http_status


@app.post("/api/repositories/<int:repository_id>/build")
def build_repository(repository_id):
    repo = get_repository(repository_id)

    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    repository_path = os.path.join(REPOSITORIES_PATH, repo_name)

    if not os.path.isdir(repository_path):
        return jsonify({
            "error": "Repository has not been checked out yet."
        }), 404

    started = datetime.now(timezone.utc)

    with get_db() as db:
        cursor = db.execute(
            """
            INSERT INTO pipeline_runs (
                repository_id, repository_name, branch,
                stage, status, started_at, logs
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo["id"],
                repo["name"],
                repo["branch"],
                "build",
                "running",
                started.isoformat(),
                "Source bundle build started."
            )
        )
        run_id = cursor.lastrowid

    response, http_status = worker_post(
        "build",
        {"repository": repo_name},
        timeout=125
    )

    result = response.get_json(silent=True) or {
        "error": "No valid response from worker."
    }

    successful = (
        http_status == 200
        and result.get("status") == "success"
    )

    finished = datetime.now(timezone.utc)
    duration = round((finished - started).total_seconds(), 2)

    final_status = "success" if successful else "failed"
    final_stage = "completed" if successful else "build_failed"
    logs = json.dumps(result)[:10000]

    with get_db() as db:
        db.execute(
            """
            UPDATE pipeline_runs
            SET status = ?, stage = ?, finished_at = ?,
                duration_seconds = ?, logs = ?
            WHERE id = ?
            """,
            (
                final_status,
                final_stage,
                finished.isoformat(),
                duration,
                logs,
                run_id
            )
        )

    result["run_id"] = run_id
    result["pipeline_status"] = final_status
    result["duration_seconds"] = duration

    return jsonify(result), http_status


@app.post("/api/repositories/<int:repository_id>/generate-configs")
def generate_repository_configs(repository_id):
    repo = get_repository(repository_id)
    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    repository_path = os.path.join(REPOSITORIES_PATH, repo_name)
    if not os.path.isdir(repository_path):
        return jsonify({"error": "Repository has not been checked out yet."}), 404

    started = datetime.now(timezone.utc)
    with get_db() as db:
        cursor = db.execute(
            """
            INSERT INTO pipeline_runs (
                repository_id, repository_name, branch,
                stage, status, started_at, logs
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo["id"], repo["name"], repo["branch"],
                "config_generation", "running", started.isoformat(),
                "Deployment configuration generation started."
            )
        )
        run_id = cursor.lastrowid

    response, http_status = worker_post(
        "generate-configs",
        {"repository": repo_name},
        timeout=70
    )
    result = response.get_json(silent=True) or {
        "error": "No valid response from worker."
    }
    successful = http_status == 200 and result.get("status") == "success"
    finished = datetime.now(timezone.utc)
    duration = round((finished - started).total_seconds(), 2)

    with get_db() as db:
        db.execute(
            """
            UPDATE pipeline_runs
            SET status = ?, stage = ?, finished_at = ?,
                duration_seconds = ?, logs = ?
            WHERE id = ?
            """,
            (
                "success" if successful else "failed",
                "config_generation" if successful else "config_generation_failed",
                finished.isoformat(), duration,
                json.dumps(result)[:10000], run_id
            )
        )

    result["run_id"] = run_id
    result["pipeline_status"] = "success" if successful else "failed"
    result["duration_seconds"] = duration
    return jsonify(result), http_status


@app.post("/api/repositories/<int:repository_id>/preview-configs")
def preview_repository_configs(repository_id):
    repo = get_repository(repository_id)
    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    repository_path = os.path.join(REPOSITORIES_PATH, repo_name)
    if not os.path.isdir(repository_path):
        return jsonify({"error": "Repository has not been checked out yet."}), 404

    return worker_post(
        "preview-configs",
        {"repository": repo_name},
        timeout=35
    )


@app.post("/api/repositories/<int:repository_id>/apply-configs")
def apply_repository_configs(repository_id):
    repo = get_repository(repository_id)
    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "A JSON approval object is required."}), 400

    preview_id = data.get("preview_id")
    approved_files = data.get("approved_files")
    overwrite_files = data.get("overwrite_files", [])

    if (
        not isinstance(preview_id, str)
        or not isinstance(approved_files, list)
        or not isinstance(overwrite_files, list)
    ):
        return jsonify({
            "error": "A preview ID and approved file lists are required."
        }), 400

    repo_name = get_repository_folder(repo["url"])
    repository_path = os.path.join(REPOSITORIES_PATH, repo_name)
    if not os.path.isdir(repository_path):
        return jsonify({"error": "Repository has not been checked out yet."}), 404

    return worker_post(
        "apply-configs",
        {
            "repository": repo_name,
            "preview_id": preview_id,
            "approved_files": approved_files,
            "overwrite_files": overwrite_files,
        },
        timeout=45
    )


@app.get("/api/repositories/<int:repository_id>/versions")
def list_repository_image_versions(repository_id):
    repo = get_repository(repository_id)
    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repository_name = get_repository_folder(repo["url"])
    image_prefix = f"deployx/{repository_name.lower()}:"

    with get_db() as db:
        rows = db.execute(
            """
            SELECT id, started_at, logs
            FROM pipeline_runs
            WHERE repository_id = ?
              AND stage = 'image_build'
              AND status = 'success'
            ORDER BY id DESC
            LIMIT 100
            """,
            (repository_id,)
        ).fetchall()

        deployment = db.execute(
            """
            SELECT logs
            FROM pipeline_runs
            WHERE repository_id = ?
              AND stage IN ('deployed', 'rollback')
              AND status = 'success'
            ORDER BY id DESC
            LIMIT 1
            """,
            (repository_id,)
        ).fetchone()

    deployed_version = None
    if deployment:
        try:
            deployment_data = json.loads(deployment["logs"])
            deployed_version = deployment_data.get("version")
        except (ValueError, TypeError):
            deployed_version = None

    versions = []
    seen = set()

    for row in rows:
        try:
            build_data = json.loads(row["logs"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(build_data, dict):
            continue

        entries = [{
            "image": build_data.get("versioned_image"),
            "version": build_data.get("version"),
            "image_id": build_data.get("image_id"),
            "legacy": False,
            "source": "image_build",
        }]

        previous = build_data.get("previous_image")
        if isinstance(previous, dict):
            entries.append({
                "image": previous.get("image"),
                "version": previous.get("version"),
                "image_id": previous.get("image_id"),
                "legacy": bool(previous.get("legacy")),
                "source": "preserved_previous_image",
            })

        for entry in entries:
            image = entry.get("image")
            version = entry.get("version")
            if (
                not isinstance(image, str)
                or not image.startswith(image_prefix)
                or not isinstance(version, str)
                or image in seen
            ):
                continue

            tag = image[len(image_prefix):]
            if not re.fullmatch(
                r"(?:v[0-9A-Za-z][0-9A-Za-z._-]{0,120}|legacy-[0-9A-Za-z][0-9A-Za-z._-]{0,120})",
                tag,
            ):
                continue

            seen.add(image)
            versions.append({
                "image": image,
                "version": version,
                "image_id": entry.get("image_id"),
                "legacy": entry.get("legacy", False),
                "run_id": row["id"],
                "created_at": row["started_at"],
                "is_current": version == deployed_version,
            })

    return jsonify({
        "repository_id": repository_id,
        "repository": repository_name,
        "deployed_version": deployed_version,
        "count": len(versions),
        "versions": versions,
    }), 200


@app.post("/api/repositories/<int:repository_id>/rollback")
def rollback_repository_image(repository_id):
    repo = get_repository(repository_id)
    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object with an image version is required."}), 400

    selected_image = data.get("image")
    repository_name = get_repository_folder(repo["url"])
    image_prefix = f"deployx/{repository_name.lower()}:"

    if (
        not isinstance(selected_image, str)
        or not selected_image.startswith(image_prefix)
    ):
        return jsonify({"error": "Selected image does not belong to this repository."}), 400

    selected_tag = selected_image[len(image_prefix):]
    if not re.fullmatch(
        r"(?:v[0-9A-Za-z][0-9A-Za-z._-]{0,120}|legacy-[0-9A-Za-z][0-9A-Za-z._-]{0,120})",
        selected_tag,
    ):
        return jsonify({"error": "Invalid immutable image version."}), 400

    with get_db() as db:
        build_rows = db.execute(
            """
            SELECT id, logs
            FROM pipeline_runs
            WHERE repository_id = ?
              AND stage = 'image_build'
              AND status = 'success'
            ORDER BY id DESC
            LIMIT 100
            """,
            (repository_id,)
        ).fetchall()

        config_run = db.execute(
            """
            SELECT id, logs
            FROM pipeline_runs
            WHERE repository_id = ?
              AND stage = 'config_generation'
              AND status = 'success'
            ORDER BY id DESC
            LIMIT 1
            """,
            (repository_id,)
        ).fetchone()

    recorded_images = set()
    for row in build_rows:
        try:
            build_data = json.loads(row["logs"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(build_data, dict):
            continue

        if isinstance(build_data.get("versioned_image"), str):
            recorded_images.add(build_data["versioned_image"])
        previous = build_data.get("previous_image")
        if isinstance(previous, dict) and isinstance(previous.get("image"), str):
            recorded_images.add(previous["image"])

    if selected_image not in recorded_images:
        return jsonify({
            "error": "This image version is not recorded as a successful DeployX build."
        }), 404

    if config_run is None:
        return jsonify({
            "error": "No successful deployment configuration is available for this repository."
        }), 409

    try:
        config_data = json.loads(config_run["logs"] or "{}")
    except (ValueError, TypeError):
        return jsonify({"error": "The deployment configuration record is invalid."}), 500

    ports = config_data.get("ports")
    container_port = ports.get("application_container_port") if isinstance(ports, dict) else None
    if (
        isinstance(container_port, bool)
        or not isinstance(container_port, int)
        or not 1 <= container_port <= 65535
    ):
        return jsonify({"error": "The saved application container port is invalid."}), 409

    started = datetime.now(timezone.utc)
    with get_db() as db:
        cursor = db.execute(
            """
            INSERT INTO pipeline_runs (
                repository_id, repository_name, branch,
                stage, status, started_at, logs
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo["id"], repo["name"], repo["branch"],
                "rollback", "running", started.isoformat(),
                json.dumps({
                    "message": "Rolling back to a previously successful immutable image.",
                    "image": selected_image,
                })
            )
        )
        rollback_run_id = cursor.lastrowid

    response, http_status = worker_post(
        "deploy-image",
        {
            "repository": repository_name,
            "container_port": container_port,
            "image_tag": selected_image,
        },
        timeout=180
    )
    result = response.get_json(silent=True) or {
        "error": "No valid response from the deployment worker."
    }
    successful = (
        http_status == 200
        and result.get("status") == "success"
        and result.get("health") == "healthy"
    )
    finished = datetime.now(timezone.utc)
    duration = round((finished - started).total_seconds(), 2)
    result["rollback"] = True
    result["rolled_back_to"] = selected_image
    result["rollback_run_id"] = rollback_run_id

    with get_db() as db:
        db.execute(
            """
            UPDATE pipeline_runs
            SET status = ?, stage = ?, finished_at = ?,
                duration_seconds = ?, logs = ?
            WHERE id = ?
            """,
            (
                "success" if successful else "failed",
                "rollback" if successful else "rollback_failed",
                finished.isoformat(), duration,
                json.dumps(result)[:10000], rollback_run_id
            )
        )

    result["pipeline_status"] = "success" if successful else "failed"
    result["duration_seconds"] = duration
    return jsonify(result), http_status


@app.post("/api/repositories/<int:repository_id>/deploy-image")
def deploy_repository_image(repository_id):
    repo = get_repository(repository_id)
    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    repository_path = os.path.join(REPOSITORIES_PATH, repo_name)
    if not os.path.isdir(repository_path):
        return jsonify({"error": "Repository has not been checked out yet."}), 404

    with get_db() as db:
        image_run = db.execute(
            """
            SELECT id, status, logs
            FROM pipeline_runs
            WHERE repository_id = ?
              AND stage IN ('image_build', 'image_build_failed')
            ORDER BY id DESC
            LIMIT 1
            """,
            (repository_id,)
        ).fetchone()

        config_run = db.execute(
            """
            SELECT id, status, logs
            FROM pipeline_runs
            WHERE repository_id = ?
              AND stage IN ('config_generation', 'config_generation_failed')
            ORDER BY id DESC
            LIMIT 1
            """,
            (repository_id,)
        ).fetchone()

    if image_run is None:
        return jsonify({
            "error": "No successful Docker image build found. Build the image first."
        }), 409

    if config_run is None:
        return jsonify({
            "error": "No deployment configuration run found. Generate configs first."
        }), 409

    if config_run["status"] != "success":
        return jsonify({
            "error": "The latest configuration generation failed. Generate configs successfully before deploying."
        }), 409

    if image_run["status"] != "success":
        return jsonify({
            "error": "The latest Docker image build failed. Build the image successfully before deploying."
        }), 409

    if image_run["id"] <= config_run["id"]:
        return jsonify({
            "error": "Deployment configuration is newer than the Docker image. Build a fresh image before deploying."
        }), 409

    try:
        image_result = json.loads(image_run["logs"])
        config_result = json.loads(config_run["logs"])
    except (ValueError, TypeError):
        return jsonify({"error": "Previous build or configuration records are invalid."}), 500

    expected_image = f"deployx/{repo_name.lower()}:latest"
    if image_result.get("image") != expected_image:
        return jsonify({
            "error": "The latest successful image record does not match this repository."
        }), 409

    ports = config_result.get("ports")
    container_port = ports.get("application_container_port") if isinstance(ports, dict) else None
    if (
        isinstance(container_port, bool)
        or not isinstance(container_port, int)
        or not 1 <= container_port <= 65535
    ):
        return jsonify({
            "error": "Generated configuration does not contain a valid application port."
        }), 409

    started = datetime.now(timezone.utc)
    with get_db() as db:
        cursor = db.execute(
            """
            INSERT INTO pipeline_runs (
                repository_id, repository_name, branch,
                stage, status, started_at, logs
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo["id"], repo["name"], repo["branch"],
                "image_deployment", "running", started.isoformat(),
                f"Deploying {expected_image} from image build run #{image_run['id']}."
            )
        )
        deployment_run_id = cursor.lastrowid

    response, http_status = worker_post(
        "deploy-image",
        {
            "repository": repo_name,
            "container_port": container_port,
        },
        timeout=180
    )
    result = response.get_json(silent=True) or {
        "error": "No valid response from deployment worker."
    }

    successful = http_status == 200 and result.get("status") == "success"
    finished = datetime.now(timezone.utc)
    duration = round((finished - started).total_seconds(), 2)

    with get_db() as db:
        db.execute(
            """
            UPDATE pipeline_runs
            SET status = ?, stage = ?, finished_at = ?,
                duration_seconds = ?, logs = ?
            WHERE id = ?
            """,
            (
                "success" if successful else "failed",
                "deployed" if successful else "image_deploy_failed",
                finished.isoformat(), duration,
                json.dumps(result)[:10000], deployment_run_id
            )
        )

    result["deployment_run_id"] = deployment_run_id
    result["source_image_run_id"] = image_run["id"]
    result["pipeline_status"] = "success" if successful else "failed"
    result["duration_seconds"] = duration
    return jsonify(result), http_status


@app.post("/api/repositories/<int:repository_id>/build-image")
def build_repository_image(repository_id):
    repo = get_repository(repository_id)
    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    repo_name = get_repository_folder(repo["url"])
    repository_path = os.path.join(REPOSITORIES_PATH, repo_name)
    if not os.path.isdir(repository_path):
        return jsonify({"error": "Repository has not been checked out yet."}), 404

    started = datetime.now(timezone.utc)
    with get_db() as db:
        cursor = db.execute(
            """
            INSERT INTO pipeline_runs (
                repository_id, repository_name, branch,
                stage, status, started_at, logs
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo["id"], repo["name"], repo["branch"],
                "image_build", "running", started.isoformat(),
                "Docker image build started in isolated builder."
            )
        )
        run_id = cursor.lastrowid

    response, http_status = worker_post(
        "build-image",
        {"repository": repo_name},
        timeout=935
    )
    result = response.get_json(silent=True) or {
        "error": "No valid response from worker."
    }
    successful = http_status == 200 and result.get("status") == "success"
    finished = datetime.now(timezone.utc)
    duration = round((finished - started).total_seconds(), 2)

    with get_db() as db:
        db.execute(
            """
            UPDATE pipeline_runs
            SET status = ?, stage = ?, finished_at = ?,
                duration_seconds = ?, logs = ?
            WHERE id = ?
            """,
            (
                "success" if successful else "failed",
                "image_build" if successful else "image_build_failed",
                finished.isoformat(), duration,
                json.dumps(result)[:10000], run_id
            )
        )

    result["run_id"] = run_id
    result["pipeline_status"] = "success" if successful else "failed"
    result["duration_seconds"] = duration
    return jsonify(result), http_status


@app.post("/api/repositories")
def add_repository():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A valid JSON object is required."}), 400

    url = data.get("url", "")
    branch = data.get("branch", "main")
    name = data.get("name", "")

    if not all(
        isinstance(value, str)
        for value in (url, branch, name)
    ):
        return jsonify({
            "error": "Repository URL, branch, and name must be strings."
        }), 400

    url = url.strip().rstrip("/")
    branch = branch.strip()
    name = name.strip()

    if not valid_github_url(url):
        return jsonify({
            "error": "Enter a valid HTTPS GitHub repository URL."
        }), 400

    if not branch or len(branch) > 100:
        return jsonify({
            "error": "Enter a valid branch name."
        }), 400

    if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch):
        return jsonify({
            "error": "Branch name contains invalid characters."
        }), 400

    if not name:
        name = get_repository_folder(url)

    if len(name) > 100:
        return jsonify({
            "error": "Repository name is too long."
        }), 400

    try:
        with get_db() as db:
            cursor = db.execute(
                """
                INSERT INTO repositories (name, url, branch, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    name,
                    url,
                    branch,
                    datetime.now(timezone.utc).isoformat()
                )
            )
            repository_id = cursor.lastrowid

    except sqlite3.IntegrityError:
        return jsonify({
            "error": "This repository has already been added."
        }), 409

    return jsonify({
        "message": "Repository saved successfully.",
        "repository": {
            "id": repository_id,
            "name": name,
            "url": url,
            "branch": branch
        }
    }), 201


@app.post("/api/repositories/<int:repository_id>/deploy")
def deploy_repository(repository_id):
    repo = get_repository(repository_id)

    if repo is None:
        return jsonify({"error": "Repository not found."}), 404

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required."}), 400

    source_run_id = data.get("run_id")

    if (
        isinstance(source_run_id, bool)
        or not isinstance(source_run_id, int)
        or source_run_id < 1
    ):
        return jsonify({
            "error": "Provide a valid successful build run_id."
        }), 400

    with get_db() as db:
        source_run = db.execute(
            """
            SELECT id, logs
            FROM pipeline_runs
            WHERE id = ?
              AND repository_id = ?
              AND status = 'success'
            """,
            (source_run_id, repository_id)
        ).fetchone()

    if source_run is None:
        return jsonify({
            "error": "Successful build run not found for this repository."
        }), 404

    try:
        build_result = json.loads(source_run["logs"])
    except (ValueError, TypeError):
        return jsonify({
            "error": "Build run logs are invalid."
        }), 400

    artifact = build_result.get("artifact")

    if (
        not isinstance(artifact, str)
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,149}\.zip",
            artifact
        )
    ):
        return jsonify({
            "error": "Selected run does not contain a valid ZIP artifact."
        }), 400

    started = datetime.now(timezone.utc)

    with get_db() as db:
        cursor = db.execute(
            """
            INSERT INTO pipeline_runs (
                repository_id, repository_name, branch,
                stage, status, started_at, logs
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo["id"],
                repo["name"],
                repo["branch"],
                "deployment",
                "running",
                started.isoformat(),
                f"Deploying {artifact} from build run #{source_run_id}."
            )
        )
        deployment_run_id = cursor.lastrowid

    payload = json.dumps({"artifact": artifact}).encode("utf-8")
    controller_request = Request(
        f"{GUI_CONTROLLER_URL}/deploy",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST"
    )

    try:
        with urlopen(controller_request, timeout=30) as response:
            controller_status = response.status
            result = json.loads(response.read().decode("utf-8"))

    except HTTPError as error:
        controller_status = error.code
        try:
            result = json.loads(error.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            result = {"error": "Deployment controller rejected the request."}

    except (URLError, TimeoutError, OSError) as error:
        controller_status = 502
        result = {
            "error": "Could not reach the GUI deployment controller.",
            "details": str(error)
        }

    successful = (
        controller_status == 200
        and result.get("status") == "deployed"
    )

    finished = datetime.now(timezone.utc)
    duration = round((finished - started).total_seconds(), 2)
    final_status = "success" if successful else "failed"
    final_stage = "deployed" if successful else "deploy_failed"
    logs = json.dumps(result)[:10000]

    with get_db() as db:
        db.execute(
            """
            UPDATE pipeline_runs
            SET status = ?, stage = ?, finished_at = ?,
                duration_seconds = ?, logs = ?
            WHERE id = ?
            """,
            (
                final_status,
                final_stage,
                finished.isoformat(),
                duration,
                logs,
                deployment_run_id
            )
        )

    result["deployment_run_id"] = deployment_run_id
    result["source_build_run_id"] = source_run_id
    result["pipeline_status"] = final_status
    result["duration_seconds"] = duration

    return jsonify(result), (
        200 if successful else
        controller_status if controller_status >= 400 else 502
    )



@app.get("/api/health")
def api_health():
    return health()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
