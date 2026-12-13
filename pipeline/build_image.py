import json
import os
import re
import subprocess
import sys
import tempfile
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
            ["docker", "image", "inspect", image_tag, "--format", "{{.Id}}"],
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
            "image_id": inspect.stdout.strip(),
            "build_context_files": copy_result["copied_files"],
            "excluded_files": copy_result["skipped_files"],
            "builder": "isolated-docker-in-docker",
            "message": "Docker image built successfully in the isolated DeployX builder.",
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
