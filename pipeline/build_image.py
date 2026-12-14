import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from .generate_configs import copy_project_source
except ImportError:
    from generate_configs import copy_project_source


PROJECT_PATH = Path(os.environ.get("PROJECT_PATH", "")).resolve()
DOCKER_HOST = os.environ.get("DOCKER_HOST", "tcp://deployx-builder:2375")


def build_image():
    if not PROJECT_PATH.is_dir():
        raise ValueError("Repository directory not found.")

    repo_name = PROJECT_PATH.name
    image_name = os.environ.get("IMAGE_NAME", repo_name).strip().lower()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", image_name):
        raise ValueError("Invalid image name for tagging.")

    dockerfile = PROJECT_PATH / "Dockerfile"
    if dockerfile.is_symlink() or not dockerfile.is_file():
        raise ValueError(
            "A root-level Dockerfile is required. Generate and review deployment "
            "configuration before building this repository."
        )

    image_tag = f"deployx/{image_name}:latest"
    version = os.environ.get("IMAGE_VERSION", "").strip()
    if not version:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        version = f"v{timestamp}-{time.time_ns() % 1000000:06d}"
    if not re.fullmatch(r"v[0-9A-Za-z][0-9A-Za-z._-]{0,120}", version):
        raise ValueError("Invalid immutable Docker image version.")

    versioned_image = f"deployx/{image_name}:{version}"
    previous_image = None
    preserve = subprocess.run(
        [
            "docker", "image", "inspect", image_tag,
            "--format", "{{json .}}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={**os.environ, "DOCKER_HOST": DOCKER_HOST},
    )

    if preserve.returncode == 0:
        try:
            old_data = json.loads(preserve.stdout)
            if isinstance(old_data, list):
                old_image = old_data[0] if old_data else None
            else:
                old_image = old_data
        except (ValueError, TypeError, IndexError):
            old_image = None

        if isinstance(old_image, dict):
            old_id = old_image.get("Id", "")
            old_labels = (old_image.get("Config") or {}).get("Labels") or {}
            old_version = old_labels.get("com.deployx.version")
            if old_version and re.fullmatch(r"v[0-9A-Za-z][0-9A-Za-z._-]{0,120}", old_version):
                old_tag = f"deployx/{image_name}:{old_version}"
                previous_version = old_version
                legacy = False
            else:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                previous_version = f"legacy-{stamp}-{time.time_ns() % 1000000:06d}"
                old_tag = f"deployx/{image_name}:{previous_version}"
                legacy = True

            tag_result = subprocess.run(
                ["docker", "image", "tag", image_tag, old_tag],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                env={**os.environ, "DOCKER_HOST": DOCKER_HOST},
            )
            if tag_result.returncode != 0:
                raise RuntimeError(
                    "Could not preserve the previously deployed image before build: "
                    + (tag_result.stderr or "")[-2000:]
                )
            previous_image = {
                "image": old_tag,
                "version": previous_version,
                "image_id": old_id,
                "legacy": legacy,
            }

    with tempfile.TemporaryDirectory(prefix="deployx-build-") as temporary:
        context = Path(temporary) / "context"
        copy_result = copy_project_source(PROJECT_PATH, context)

        safe_dockerfile = context / "Dockerfile"
        if not safe_dockerfile.is_file() or safe_dockerfile.is_symlink():
            raise ValueError("Dockerfile was not included in the safe build context.")

        command = [
            "docker", "build",
            "--file", str(safe_dockerfile),
            "--tag", image_tag,
            "--tag", versioned_image,
            "--label", "com.deployx.managed=true",
            "--label", f"com.deployx.repository={image_name}",
            "--label", f"com.deployx.version={version}",
            str(context),
        ]

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
            env={**os.environ, "DOCKER_HOST": DOCKER_HOST},
        )

        output = (result.stdout or "") + "\n" + (result.stderr or "")
        if result.returncode != 0:
            raise RuntimeError(output[-8000:] or "Docker image build failed.")

        inspect = subprocess.run(
            ["docker", "image", "inspect", versioned_image, "--format", "{{.Id}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "DOCKER_HOST": DOCKER_HOST},
        )
        if inspect.returncode != 0:
            raise RuntimeError("Image build completed but image inspection failed.")

        return {
            "status": "success",
            "image": image_tag,
            "version": version,
            "versioned_image": versioned_image,
            "previous_image": previous_image,
            "image_id": inspect.stdout.strip(),
            "build_context_files": copy_result["copied_files"],
            "excluded_files": copy_result["skipped_files"],
            "builder": "isolated-docker-in-docker",
            "message": "Docker image built successfully in the isolated DeployX builder.",
            "commands": [
                {
                    "label": "Build Docker image",
                    "command": (
                        "docker exec -e PROJECT_PATH=" + str(PROJECT_PATH)
                        + " -e IMAGE_NAME=" + image_name
                        + " deployx-worker-api python /pipeline/build_image.py"
                    ),
                    "executed_command": " ".join(command),
                    "status": "success",
                    "executed": True,
                    "result": (
                        f"Image {image_tag} built successfully. "
                        f"Context files: {copy_result['copied_files']}; "
                        f"excluded files: {copy_result['skipped_files']}."
                    ),
                    "note": (
                        "The repeatable command runs the same safe build script. "
                        "The internal docker build uses a temporary sanitized context."
                    ),
                },
                {
                    "label": "Preserve previous image",
                    "command": (
                        "docker exec deployx-worker-api docker image tag "
                        + image_tag + " " + previous_image["image"]
                        if previous_image
                        else "No previous image was present; no preservation command was run."
                    ),
                    "copyable": bool(previous_image),
                    "status": "success" if previous_image else "skipped",
                    "executed": bool(previous_image),
                    "result": (
                        f"Previous image preserved as {previous_image['image']}."
                        if previous_image
                        else "No previous latest image existed."
                    ),
                },
                {
                    "label": "Verify immutable image version",
                    "command": (
                        "docker exec deployx-worker-api docker image inspect "
                        + versioned_image + " --format \"Image: {{.RepoTags}} | ID: {{.Id}} | Size: {{.Size}} bytes\""
                    ),
                    "executed_command": "docker image inspect " + versioned_image + " --format {{.Id}}",
                    "status": "success",
                    "executed": True,
                    "result": f"Version {version} is available as {versioned_image}.",
                },
            ],
        }


if __name__ == "__main__":
    try:
        print(json.dumps(build_image(), indent=2))
    except subprocess.TimeoutExpired:
        print(json.dumps({"status": "failed", "error": "Docker image build timed out."}))
        sys.exit(1)
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"status": "failed", "error": str(error)}))
        sys.exit(1)
