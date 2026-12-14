
import json
import os
import re
import subprocess
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from generators.apply_bundle import (
    PreviewError,
    apply_preview,
    create_preview,
    invalidate_previews,
)


WORKSPACE = "/workspace"
ARTIFACT_DIR = "/artifacts"
MAX_REQUEST_SIZE = 16384


def send_json(handler, status, payload):
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


DEPLOYMENT_LOCK = threading.Lock()
DEPLOYMENT_PORT_START = 5002
DEPLOYMENT_PORT_END = 5010


class WorkerHandler(BaseHTTPRequestHandler):

    def read_json_body(self):
        length = int(self.headers.get("Content-Length", "0"))

        if length < 1 or length > MAX_REQUEST_SIZE:
            raise ValueError("Invalid request size.")

        data = json.loads(self.rfile.read(length))

        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object.")

        return data

    def get_repository_path(self, repo_name):
        if (
            not isinstance(repo_name, str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", repo_name)
            or repo_name in {".", ".."}
        ):
            return None

        workspace = os.path.realpath(WORKSPACE)
        candidate = os.path.join(workspace, repo_name)
        project_path = os.path.realpath(candidate)

        if (
            os.path.islink(candidate)
            or os.path.commonpath([workspace, project_path]) != workspace
            or not os.path.isdir(project_path)
            or not os.path.isdir(os.path.join(project_path, ".git"))
        ):
            return None

        return project_path

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path

        if route == "/health":
            send_json(
                self,
                200,
                {"status": "healthy", "worker": "DeployX"}
            )
            return

        if route == "/deployments":
            self.handle_list_deployments()
            return

        parts = route.strip("/").split("/")
        if (
            len(parts) == 3
            and parts[0] == "deployments"
            and parts[2] == "logs"
        ):
            self.handle_deployment_logs(parts[1], parse_qs(parsed.query))
            return

        send_json(self, 404, {"error": "Endpoint not found."})

    def do_POST(self):
        route = urlparse(self.path).path
        parts = route.strip("/").split("/")

        if (
            len(parts) == 3
            and parts[0] == "deployments"
            and parts[2] == "action"
        ):
            self.handle_deployment_action(parts[1])
            return

        if route == "/test":
            self.handle_project_test()
            return

        if route == "/build":
            self.handle_project_build()
            return

        if route == "/build-image":
            self.handle_image_build()
            return

        if route == "/deploy-image":
            self.handle_deploy_image()
            return

        if route == "/preview-configs":
            self.handle_preview_configs()
            return

        if route == "/apply-configs":
            self.handle_apply_configs()
            return

        if route == "/generate-configs":
            self.handle_generate_configs()
            return

        if route == "/checkout":
            self.handle_checkout()
            return

        if route == "/remove-repository":
            self.handle_remove_repository()
            return

        send_json(self, 404, {"error": "Endpoint not found."})

    @staticmethod
    def deployment_container_name(repo_name):
        if (
            not isinstance(repo_name, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", repo_name)
        ):
            return None
        return f"deployx-app-{repo_name.lower()}"

    def inspect_managed_deployment(self, repo_name):
        container_name = self.deployment_container_name(repo_name)
        if not container_name:
            return None, {"error": "Invalid repository name."}, 400

        result = subprocess.run(
            [
                "docker", "inspect", "--format",
                "{{json .}}",
                container_name,
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            return None, {"error": "Managed deployment container not found."}, 404

        try:
            inspected_data = json.loads(result.stdout)
            if isinstance(inspected_data, list):
                inspected = inspected_data[0] if inspected_data else None
            elif isinstance(inspected_data, dict):
                inspected = inspected_data
            else:
                inspected = None
        except (ValueError, TypeError, IndexError):
            inspected = None

        if not isinstance(inspected, dict):
            return None, {"error": "Docker returned invalid container inspection data."}, 502

        labels = inspected.get("Config", {}).get("Labels") or {}
        owner = labels.get("com.deployx.repository", "")
        if (
            labels.get("com.deployx.managed") != "true"
            or owner.lower() != repo_name.lower()
        ):
            return None, {
                "error": "Container is not a DeployX-managed deployment for this repository."
            }, 403

        return inspected, None, 200

    def deployment_summary(self, inspected, include_stats=True):
        config = inspected.get("Config") or {}
        state = inspected.get("State") or {}
        network = inspected.get("NetworkSettings") or {}
        labels = config.get("Labels") or {}
        repo_name = labels.get("com.deployx.repository", "")
        container_name = inspected.get("Name", "").lstrip("/")
        health_data = state.get("Health") or {}
        health = health_data.get("Status", "not_configured")
        published_ports = []

        for container_port, bindings in (network.get("Ports") or {}).items():
            for binding in bindings or []:
                host_port = binding.get("HostPort")
                host_ip = binding.get("HostIp", "127.0.0.1")
                if host_port:
                    published_ports.append({
                        "container_port": container_port,
                        "host_port": int(host_port),
                        "host_ip": host_ip,
                        "url": f"http://localhost:{host_port}",
                    })

        stats = {
            "cpu_percent": "N/A",
            "memory_usage": "N/A",
            "memory_percent": "N/A",
        }
        if include_stats and state.get("Running"):
            stats_result = subprocess.run(
                [
                    "docker", "stats", "--no-stream", "--format",
                    "{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}",
                    container_name,
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if stats_result.returncode == 0:
                values = stats_result.stdout.strip().split("|")
                if len(values) == 3:
                    stats = {
                        "cpu_percent": values[0],
                        "memory_usage": values[1],
                        "memory_percent": values[2],
                    }

        return {
            "name": container_name,
            "repository": repo_name,
            "image": config.get("Image", "unknown"),
            "image_tag": labels.get("com.deployx.image", config.get("Image", "unknown")),
            "version": labels.get("com.deployx.version", "legacy"),
            "image_id": inspected.get("Image", ""),
            "container_id": inspected.get("Id", "")[:12],
            "state": state.get("Status", "unknown"),
            "running": bool(state.get("Running")),
            "health": health,
            "started_at": state.get("StartedAt"),
            "created_at": inspected.get("Created"),
            "ports": published_ports,
            "stats": stats,
        }

    def handle_list_deployments(self):
        try:
            listing = subprocess.run(
                [
                    "docker", "ps", "--all", "--quiet",
                    "--filter", "label=com.deployx.managed=true",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if listing.returncode != 0:
                send_json(self, 502, {
                    "error": "Could not list Docker-managed deployments.",
                    "details": (listing.stderr or "")[-2000:],
                })
                return

            identifiers = [
                value.strip()
                for value in listing.stdout.splitlines()
                if re.fullmatch(r"[a-fA-F0-9]{12,64}", value.strip())
            ]
            deployments = []

            for identifier in identifiers:
                inspected_result = subprocess.run(
                    ["docker", "inspect", identifier],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if inspected_result.returncode != 0:
                    continue

                try:
                    inspected = json.loads(inspected_result.stdout)[0]
                except (ValueError, TypeError, IndexError):
                    continue

                labels = inspected.get("Config", {}).get("Labels") or {}
                if labels.get("com.deployx.managed") != "true":
                    continue

                deployments.append(self.deployment_summary(inspected))

            send_json(self, 200, {
                "status": "success",
                "count": len(deployments),
                "deployments": deployments,
                "commands": [
                    {
                        "label": "List DeployX-managed containers",
                        "command": (
                            "docker exec deployx-worker-api docker ps --all "
                            "--filter label=com.deployx.managed=true"
                        ),
                        "status": "success",
                        "executed": True,
                        "result": f"Found {len(deployments)} DeployX-managed deployment container(s).",
                    },
                    {
                        "label": "Sample container resource usage",
                        "command": (
                            "docker exec deployx-worker-api sh -c "
                            + "'ids=$(docker ps -q --filter label=com.deployx.managed=true); "
                            + '[ -z "$ids" ] || docker stats --no-stream $ids'
                        ),
                        "status": "ready",
                        "executed": False,
                        "result": "Shows a live sample of CPU and memory usage for running managed containers.",
                    },
                ],
            })

        except subprocess.TimeoutExpired:
            send_json(self, 504, {"error": "Listing deployments timed out."})
        except Exception:
            send_json(self, 500, {"error": "Could not list DeployX deployments."})

    def handle_deployment_logs(self, repo_name, query):
        try:
            tail_values = query.get("tail", ["100"])
            tail_text = tail_values[0] if tail_values else "100"
            if not re.fullmatch(r"\d{1,3}", tail_text):
                send_json(self, 400, {"error": "Log tail must be a number from 20 to 500."})
                return

            tail = int(tail_text)
            if not 20 <= tail <= 500:
                send_json(self, 400, {"error": "Log tail must be a number from 20 to 500."})
                return

            inspected, error, status = self.inspect_managed_deployment(repo_name)
            if error:
                send_json(self, status, error)
                return

            container_name = inspected.get("Name", "").lstrip("/")
            result = subprocess.run(
                [
                    "docker", "logs", "--timestamps",
                    "--tail", str(tail), container_name,
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if result.returncode != 0:
                send_json(self, 502, {
                    "error": "Could not read container logs.",
                    "details": (result.stderr or "")[-2000:],
                })
                return

            output = (result.stdout or "") + (result.stderr or "")
            send_json(self, 200, {
                "status": "success",
                "container": container_name,
                "tail": tail,
                "logs": output[-16000:],
                "commands": [{
                    "label": "Read application logs",
                    "command": (
                        "docker exec deployx-worker-api docker logs --timestamps "
                        f"--tail {tail} {container_name}"
                    ),
                    "status": "success",
                    "executed": True,
                    "result": f"Retrieved up to {tail} recent log lines.",
                }],
            })

        except subprocess.TimeoutExpired:
            send_json(self, 504, {"error": "Reading deployment logs timed out."})
        except Exception:
            send_json(self, 500, {"error": "Could not read deployment logs."})

    def handle_deployment_action(self, repo_name):
        try:
            data = self.read_json_body()
            action = data.get("action")
            if not isinstance(action, str) or action not in {"start", "stop", "restart"}:
                send_json(self, 400, {
                    "error": "Action must be start, stop, or restart."
                })
                return

            inspected, error, status = self.inspect_managed_deployment(repo_name)
            if error:
                send_json(self, status, error)
                return

            container_name = inspected.get("Name", "").lstrip("/")
            docker_action = subprocess.run(
                ["docker", action, "--time", "10", container_name]
                if action == "stop"
                else ["docker", action, container_name],
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            if docker_action.returncode != 0:
                send_json(self, 422, {
                    "error": f"Could not {action} the deployment container.",
                    "details": (docker_action.stderr or docker_action.stdout)[-3000:],
                })
                return

            if action in {"start", "restart"}:
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    status_result = subprocess.run(
                        [
                            "docker", "inspect", "--format",
                            "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}}",
                            container_name,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    if status_result.returncode != 0:
                        break

                    values = status_result.stdout.strip().split("|", 1)
                    container_state = values[0] if values else "unknown"
                    container_health = values[1] if len(values) > 1 else "unknown"

                    if (
                        container_state == "running"
                        and container_health in {"healthy", "not_configured"}
                    ):
                        break
                    if container_state in {"exited", "dead"} or container_health == "unhealthy":
                        break
                    time.sleep(2)

            refreshed, inspect_error, inspect_status = self.inspect_managed_deployment(repo_name)
            if inspect_error:
                send_json(self, inspect_status, inspect_error)
                return

            summary = self.deployment_summary(refreshed)
            successful = (
                (
                    summary["state"] == "running"
                    and summary["health"] in {"healthy", "not_configured"}
                )
                if action in {"start", "restart"}
                else summary["state"] in {"exited", "created"}
            )
            if not successful:
                send_json(self, 422, {
                    "error": f"Container did not reach the expected state after {action}.",
                    "deployment": summary,
                })
                return

            send_json(self, 200, {
                "status": "success",
                "action": action,
                "deployment": summary,
                "commands": [{
                    "label": f"{action.title()} deployment container",
                    "command": f"docker exec deployx-worker-api docker {action} {container_name}",
                    "status": "success",
                    "executed": True,
                    "result": f"Container state is now {summary['state']}; health: {summary['health']}.",
                }],
            })

        except subprocess.TimeoutExpired:
            send_json(self, 504, {"error": "Container operation timed out."})
        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {"error": "Invalid JSON request."})
        except Exception:
            send_json(self, 500, {"error": "Container operation failed."})


    def handle_remove_repository(self):
        try:
            data = self.read_json_body()
            repo_name = data.get("repository", "")

            if (
                not isinstance(repo_name, str)
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", repo_name)
                or repo_name in {".", ".."}
            ):
                send_json(self, 400, {"error": "Invalid repository name."})
                return

            workspace = os.path.realpath(WORKSPACE)
            candidate = os.path.join(workspace, repo_name)

            if os.path.islink(candidate):
                send_json(self, 409, {
                    "error": "Repository checkout is a symbolic link. Refusing to remove it."
                })
                return

            repository_path = os.path.realpath(candidate)
            try:
                inside_workspace = (
                    os.path.commonpath([workspace, repository_path]) == workspace
                )
            except ValueError:
                inside_workspace = False

            if not inside_workspace:
                send_json(self, 409, {
                    "error": "Repository path is outside DeployX workspace."
                })
                return

            checkout_removed = False
            if os.path.exists(repository_path):
                if (
                    not os.path.isdir(repository_path)
                    or not os.path.isdir(os.path.join(repository_path, ".git"))
                ):
                    send_json(self, 409, {
                        "error": (
                            "The local path is not a verified Git checkout. "
                            "No files were removed."
                        )
                    })
                    return

                shutil.rmtree(repository_path)
                checkout_removed = True

            send_json(self, 200, {
                "status": "success",
                "repository": repo_name,
                "checkout_removed": checkout_removed,
                "message": (
                    "Local repository checkout removed."
                    if checkout_removed
                    else "No local checkout existed; registration can be removed."
                ),
            })

        except OSError:
            send_json(self, 500, {
                "error": "Could not safely remove the local repository checkout."
            })
        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {"error": "Invalid JSON request."})
        except Exception:
            send_json(self, 500, {"error": "Repository removal failed."})


    def handle_checkout(self):
        try:
            data = self.read_json_body()
            url = data.get("url", "")
            branch = data.get("branch", "main")

            if not isinstance(url, str) or not isinstance(branch, str):
                send_json(self, 400, {
                    "error": "Repository URL and branch must be strings."
                })
                return

            url = url.strip().rstrip("/")
            branch = branch.strip()

            parsed = urlparse(url)
            parts = parsed.path.strip("/").split("/")

            valid_url = (
                parsed.scheme == "https"
                and parsed.netloc.lower() == "github.com"
                and len(parts) == 2
                and all(
                    re.fullmatch(
                        r"[A-Za-z0-9-]+",
                        part.removesuffix(".git")
                    )
                    for part in parts
                )
            )

            if not valid_url:
                send_json(self, 400, {
                    "error": "Invalid HTTPS GitHub repository URL."
                })
                return

            if (
                not branch
                or len(branch) > 100
                or not re.fullmatch(r"[A-Za-z0-9._/-]+", branch)
            ):
                send_json(self, 400, {"error": "Invalid branch name."})
                return

            env = os.environ.copy()
            env["REPOSITORY_URL"] = url
            env["REPOSITORY_BRANCH"] = branch

            result = subprocess.run(
                ["python", "/pipeline/checkout.py"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )

            if result.returncode != 0:
                send_json(self, 409, {
                    "error": "Checkout failed.",
                    "details": (result.stderr or result.stdout)[-2000:]
                })
                return

            repo_name = parts[1].removesuffix(".git")

            send_json(self, 200, {
                "status": "success",
                "repository": repo_name,
                "branch": branch,
                "message": "Repository checkout completed."
            })

        except subprocess.TimeoutExpired:
            send_json(self, 504, {"error": "Checkout timed out."})

        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {"error": "Invalid JSON request."})

        except Exception:
            send_json(self, 500, {"error": "Worker request failed."})

    def handle_project_test(self):
        try:
            data = self.read_json_body()
            repo_name = data.get("repository", "")
            project_path = self.get_repository_path(repo_name)

            if project_path is None:
                send_json(self, 404, {
                    "error": "Valid Git repository not found in persistent storage."
                })
                return

            env = os.environ.copy()
            env["PROJECT_PATH"] = project_path

            result = subprocess.run(
                ["python", "/pipeline/test_project.py"],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )

            try:
                output = json.loads(result.stdout)
            except (ValueError, TypeError):
                send_json(self, 500, {
                    "error": "Project validator returned invalid output.",
                    "details": (result.stderr or result.stdout)[-2000:]
                })
                return

            send_json(
                self,
                200 if result.returncode == 0 else 422,
                output
            )

        except subprocess.TimeoutExpired:
            send_json(self, 504, {
                "error": "Project validation timed out."
            })

        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {"error": "Invalid JSON request."})

        except Exception:
            send_json(self, 500, {
                "error": "Project validation failed."
            })

    def handle_project_build(self):
        try:
            data = self.read_json_body()
            repo_name = data.get("repository", "")
            project_path = self.get_repository_path(repo_name)

            if project_path is None:
                send_json(self, 404, {
                    "error": "Valid Git repository not found in persistent storage."
                })
                return

            if not os.path.isdir(ARTIFACT_DIR):
                send_json(self, 500, {
                    "error": "Persistent artifact storage is unavailable."
                })
                return

            env = os.environ.copy()
            env["PROJECT_PATH"] = project_path

            result = subprocess.run(
                ["python", "/pipeline/build_project.py"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )

            try:
                output = json.loads(result.stdout)
            except (ValueError, TypeError):
                send_json(self, 500, {
                    "error": "Build script returned invalid output.",
                    "details": (result.stderr or result.stdout)[-2000:]
                })
                return

            successful = (
                result.returncode == 0
                and output.get("status") == "success"
            )

            if successful:
                artifact_name = output.get("artifact", "")
                artifact_path = os.path.realpath(
                    os.path.join(ARTIFACT_DIR, artifact_name)
                )
                artifact_root = os.path.realpath(ARTIFACT_DIR)

                if (
                    not artifact_name
                    or os.path.commonpath(
                        [artifact_root, artifact_path]
                    ) != artifact_root
                    or not os.path.isfile(artifact_path)
                    or os.path.islink(artifact_path)
                ):
                    send_json(self, 500, {
                        "error": "Build artifact was not found in artifact storage."
                    })
                    return

            send_json(
                self,
                200 if successful else 422,
                output
            )

        except subprocess.TimeoutExpired:
            send_json(self, 504, {"error": "Build timed out."})

        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {"error": "Invalid JSON request."})

        except Exception:
            send_json(self, 500, {"error": "Project build failed."})



    def handle_image_build(self):
        try:
            data = self.read_json_body()
            repo_name = data.get("repository", "")
            repository_path = self.get_repository_path(repo_name)

            if repository_path is None:
                send_json(self, 404, {
                    "error": "Valid Git repository not found in persistent storage."
                })
                return

            # Prefer a Dockerfile supplied by the repository. If it is missing,
            # use the reviewed source snapshot produced by /generate-configs.
            project_path = repository_path
            root_dockerfile = os.path.join(project_path, "Dockerfile")

            if os.path.islink(root_dockerfile) or not os.path.isfile(root_dockerfile):
                generated_root = os.path.realpath(
                    os.path.join(ARTIFACT_DIR, "generated-configs")
                )
                generated_repo = os.path.join(generated_root, repo_name)
                generated_source = os.path.join(generated_repo, "source")
                resolved_source = os.path.realpath(generated_source)
                generated_dockerfile = os.path.join(
                    resolved_source, "Dockerfile"
                )

                try:
                    source_is_inside_artifacts = (
                        os.path.commonpath(
                            [generated_root, resolved_source]
                        ) == generated_root
                    )
                except ValueError:
                    source_is_inside_artifacts = False

                if (
                    os.path.islink(generated_repo)
                    or os.path.islink(generated_source)
                    or not source_is_inside_artifacts
                    or not os.path.isdir(resolved_source)
                    or os.path.islink(generated_dockerfile)
                    or not os.path.isfile(generated_dockerfile)
                ):
                    send_json(self, 409, {
                        "error": (
                            "No root-level Dockerfile was found. Generate deployment "
                            "configurations first, then review the generated Dockerfile."
                        )
                    })
                    return

                project_path = resolved_source

            commit_result = subprocess.run(
                [
                    "git", "-C", repository_path,
                    "rev-parse", "--short=8", "HEAD",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            commit_suffix = (
                commit_result.stdout.strip()
                if commit_result.returncode == 0
                and re.fullmatch(r"[a-fA-F0-9]{7,12}", commit_result.stdout.strip())
                else f"{time.time_ns() % 1000000:06d}"
            )
            image_version = (
                "v" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                + "-" + commit_suffix.lower()
                + f"-{time.time_ns() % 100000000:08d}"
            )

            result = subprocess.run(
                [ "python", "/pipeline/build_image.py" ],
                env={
                    **os.environ,
                    "PROJECT_PATH": project_path,
                    "IMAGE_NAME": repo_name,
                    "IMAGE_VERSION": image_version,
                },
                capture_output=True,
                text=True,
                timeout=930,
                check=False,
            )

            try:
                output = json.loads(result.stdout)
            except (ValueError, TypeError):
                send_json(self, 500, {
                    "error": "Docker image builder returned invalid output.",
                    "details": (result.stderr or result.stdout)[-4000:]
                })
                return

            successful = (
                result.returncode == 0
                and output.get("status") == "success"
            )
            send_json(self, 200 if successful else 422, output)

        except subprocess.TimeoutExpired:
            send_json(self, 504, {"error": "Docker image build timed out."})
        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {"error": "Invalid JSON request."})
        except Exception:
            send_json(self, 500, {"error": "Docker image build failed."})


    def handle_deploy_image(self):
        try:
            data = self.read_json_body()
            repo_name = data.get("repository", "")
            container_port = data.get("container_port")

            if (
                not isinstance(repo_name, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", repo_name)
            ):
                send_json(self, 400, {"error": "Invalid repository name."})
                return

            if (
                isinstance(container_port, bool)
                or not isinstance(container_port, int)
                or not 1 <= container_port <= 65535
            ):
                send_json(self, 400, {"error": "Invalid application container port."})
                return

            image_prefix = f"deployx/{repo_name.lower()}:"
            image_tag = data.get("image_tag") or (image_prefix + "latest")
            if (
                not isinstance(image_tag, str)
                or not image_tag.startswith(image_prefix)
            ):
                send_json(self, 400, {
                    "error": "Image tag must belong to this DeployX repository."
                })
                return

            image_version = image_tag[len(image_prefix):]
            if not re.fullmatch(
                r"(?:latest|v[0-9A-Za-z][0-9A-Za-z._-]{0,120}|legacy-[0-9A-Za-z][0-9A-Za-z._-]{0,120})",
                image_version,
            ):
                send_json(self, 400, {"error": "Invalid image version tag."})
                return

            container_name = f"deployx-app-{repo_name.lower()}"

            existing = subprocess.run(
                [
                    "docker", "inspect", "--format",
                    '{{index .Config.Labels "com.deployx.managed"}}|'
                    '{{index .Config.Labels "com.deployx.repository"}}',
                    container_name,
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            replacing_existing = existing.returncode == 0
            if replacing_existing:
                ownership = existing.stdout.strip().lower()
                expected_owner = f"true|{repo_name.lower()}"
                if ownership != expected_owner:
                    send_json(self, 409, {
                        "error": (
                            f"Container name '{container_name}' is already used by a "
                            "container that DeployX does not own. It was left untouched."
                        ),
                        "container": container_name,
                    })
                    return

            image_inspect = subprocess.run(
                ["docker", "image", "inspect", image_tag, "--format", "{{.Id}}"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if image_inspect.returncode != 0:
                send_json(self, 404, {
                    "error": "Docker image not found. Build the image before deploying."
                })
                return

            image_id = image_inspect.stdout.strip()
            image_labels_result = subprocess.run(
                [
                    "docker", "image", "inspect", image_tag,
                    "--format", "{{json .Config.Labels}}",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            try:
                image_labels = json.loads(image_labels_result.stdout) if image_labels_result.returncode == 0 else {}
            except (ValueError, TypeError):
                image_labels = {}
            if not isinstance(image_labels, dict):
                image_labels = {}

            if image_version == "latest":
                image_version = image_labels.get("com.deployx.version", "legacy")
            candidate_name = (
                f"{container_name}-candidate-{time.time_ns()}"
                if replacing_existing
                else container_name
            )
            host_port = None
            run_result = None

            # Serialize port selection and container creation so two API
            # requests cannot claim the same published port at the same time.
            with DEPLOYMENT_LOCK:
                for candidate in range(
                    DEPLOYMENT_PORT_START,
                    DEPLOYMENT_PORT_END + 1
                ):
                    occupied = subprocess.run(
                        [
                            "docker", "ps", "-aq",
                            "--filter", f"publish={candidate}",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    if occupied.returncode != 0:
                        send_json(self, 502, {
                            "error": "Could not inspect Docker port usage.",
                            "details": (occupied.stderr or "")[-2000:],
                        })
                        return
                    if not occupied.stdout.strip():
                        host_port = candidate
                        break

                if host_port is None:
                    send_json(self, 503, {
                        "error": (
                            "No deployment ports are available. The configured "
                            f"range is {DEPLOYMENT_PORT_START}-{DEPLOYMENT_PORT_END}."
                        )
                    })
                    return

                command = [
                    "docker", "run", "--detach",
                    "--name", candidate_name,
                    "--restart", "unless-stopped",
                    "--label", "com.deployx.managed=true",
                    "--label", f"com.deployx.repository={repo_name}",
                    "--label", f"com.deployx.version={image_version}",
                    "--label", f"com.deployx.image={image_tag}",
                    "--publish", f"{host_port}:{container_port}",
                    "--memory", "512m",
                    "--cpus", "1.0",
                    "--pids-limit", "256",
                    "--security-opt", "no-new-privileges",
                    image_tag,
                ]

                run_result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=90,
                    check=False,
                )

            if run_result.returncode != 0:
                send_json(self, 422, {
                    "error": "Docker could not start the deployment container.",
                    "details": (run_result.stderr or run_result.stdout)[-4000:],
                })
                return

            deadline = time.monotonic() + 75
            last_state = "created"
            last_health = "starting"

            while time.monotonic() < deadline:
                status_result = subprocess.run(
                    [
                        "docker", "inspect", "--format",
                        "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                        candidate_name,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )

                if status_result.returncode != 0:
                    break

                values = status_result.stdout.strip().split("|", 1)
                last_state = values[0] if values else "unknown"
                last_health = values[1] if len(values) > 1 else "unknown"

                if last_state == "running" and last_health == "healthy":
                    promotion_commands = []
                    if replacing_existing:
                        remove_old = subprocess.run(
                            ["docker", "rm", "--force", container_name],
                            capture_output=True,
                            text=True,
                            timeout=30,
                            check=False,
                        )
                        if remove_old.returncode != 0:
                            subprocess.run(
                                ["docker", "rm", "--force", candidate_name],
                                capture_output=True,
                                text=True,
                                timeout=30,
                                check=False,
                            )
                            send_json(self, 502, {
                                "error": "The new container is healthy, but the previous managed container could not be replaced.",
                                "details": (remove_old.stderr or "")[-2000:],
                            })
                            return

                        rename_result = subprocess.run(
                            ["docker", "rename", candidate_name, container_name],
                            capture_output=True,
                            text=True,
                            timeout=30,
                            check=False,
                        )
                        if rename_result.returncode != 0:
                            send_json(self, 502, {
                                "error": "The old container was removed, but DeployX could not assign the stable container name to the new healthy container.",
                                "candidate_container": candidate_name,
                                "deployment_url": f"http://localhost:{host_port}",
                                "details": (rename_result.stderr or "")[-2000:],
                            })
                            return

                        promotion_commands.extend([
                            {
                                "label": "Remove previous managed container after replacement passed health",
                                "command": (
                                    "docker exec deployx-worker-api docker rm --force "
                                    + container_name
                                ),
                                "status": "success",
                                "executed": True,
                                "result": "The old DeployX-managed container was removed only after the candidate container became healthy.",
                            },
                            {
                                "label": "Promote healthy replacement container",
                                "command": (
                                    "docker exec deployx-worker-api docker rename "
                                    + candidate_name + " " + container_name
                                ),
                                "status": "success",
                                "executed": True,
                                "result": "The healthy candidate received the stable DeployX container name.",
                            },
                        ])

                    docker_run_command = "docker exec deployx-worker-api " + " ".join(command)
                    deployment_commands = [
                        {
                            "label": "Start application container",
                            "command": docker_run_command,
                            "status": "success",
                            "executed": True,
                            "result": "Docker created the container and it passed its health check.",
                        },
                        {
                            "label": "Check container health",
                            "command": (
                                "docker exec deployx-worker-api docker inspect --format "
                                + '"Status: {{.State.Status}} | Health: {{if .State.Health}}{{.State.Health.Status}}{{else}}No healthcheck{{end}}" '
                                + container_name
                            ),
                            "status": "success",
                            "executed": True,
                            "result": f"Status: {last_state}; health: {last_health}.",
                        },
                        {
                            "label": "View application logs",
                            "command": f"docker exec deployx-worker-api docker logs --tail 100 {container_name}",
                            "status": "ready",
                            "executed": False,
                            "result": "Run this command whenever you need the latest container logs.",
                        },
                        {
                            "label": "Stop application",
                            "command": f"docker exec deployx-worker-api docker stop {container_name}",
                            "status": "ready",
                            "executed": False,
                            "result": "Stops the deployed application container without deleting it.",
                        },
                        {
                            "label": "Restart application",
                            "command": f"docker exec deployx-worker-api docker restart {container_name}",
                            "status": "ready",
                            "executed": False,
                            "result": "Restarts the deployed application container.",
                        },
                    ]
                    deployment_commands.extend(promotion_commands)
                    send_json(self, 200, {
                        "status": "success",
                        "container": container_name,
                        "image": image_tag,
                        "image_tag": image_tag,
                        "version": image_version,
                        "image_id": image_id,
                        "container_port": container_port,
                        "host_port": host_port,
                        "deployment_url": f"http://localhost:{host_port}",
                        "state": last_state,
                        "health": last_health,
                        "replaced_existing": replacing_existing,
                        "message": "Application container deployed and healthy.",
                        "commands": deployment_commands,
                    })
                    return

                if last_state in {"exited", "dead"} or last_health == "unhealthy":
                    break

                time.sleep(2)

            logs = subprocess.run(
                ["docker", "logs", "--tail", "60", candidate_name],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if replacing_existing:
                subprocess.run(
                    ["docker", "rm", "--force", candidate_name],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            send_json(self, 422, {
                "status": "failed",
                "error": "Deployment container did not become healthy. Any previous healthy managed container was preserved.",
                "container": container_name,
                "state": last_state,
                "health": last_health,
                "host_port": host_port,
                "logs": (logs.stdout or "")[-5000:],
                "details": (logs.stderr or "")[-2000:],
            })

        except subprocess.TimeoutExpired:
            send_json(self, 504, {"error": "Docker deployment operation timed out."})
        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {"error": "Invalid JSON request."})
        except Exception:
            send_json(self, 500, {"error": "Docker image deployment failed."})


    def handle_preview_configs(self):
        try:
            data = self.read_json_body()
            repo_name = data.get("repository", "")
            project_path = self.get_repository_path(repo_name)

            if project_path is None:
                send_json(self, 404, {
                    "error": "Valid Git repository not found."
                })
                return

            artifact_root = os.path.realpath(ARTIFACT_DIR)
            generated_root = os.path.join(artifact_root, "generated-configs")
            bundle_path = os.path.join(generated_root, repo_name)

            if (
                not os.path.isdir(artifact_root)
                or os.path.islink(ARTIFACT_DIR)
                or os.path.islink(generated_root)
                or not os.path.isdir(generated_root)
            ):
                send_json(self, 404, {
                    "error": "Generated configuration storage is unavailable."
                })
                return

            try:
                safe_bundle = os.path.commonpath(
                    [generated_root, os.path.realpath(bundle_path)]
                ) == generated_root
            except ValueError:
                safe_bundle = False

            if not safe_bundle or os.path.islink(bundle_path):
                send_json(self, 409, {
                    "error": "Generated configuration path is unsafe."
                })
                return

            result = create_preview(
                repo_name,
                project_path,
                bundle_path,
            )
            send_json(self, 200, result)

        except PreviewError as error:
            send_json(self, error.status_code, {"error": str(error)})
        except (ValueError, UnicodeDecodeError, TypeError):
            send_json(self, 400, {"error": "Invalid preview request."})
        except Exception:
            send_json(self, 500, {"error": "Configuration preview failed."})

    def handle_apply_configs(self):
        try:
            data = self.read_json_body()
            repo_name = data.get("repository", "")
            project_path = self.get_repository_path(repo_name)

            if project_path is None:
                send_json(self, 404, {
                    "error": "Valid Git repository not found."
                })
                return

            result = apply_preview(
                repository=repo_name,
                preview_id=data.get("preview_id"),
                approved_files=data.get("approved_files"),
                overwrite_files=data.get("overwrite_files", []),
                project_path=project_path,
            )
            send_json(self, 200, result)

        except PreviewError as error:
            send_json(self, error.status_code, {"error": str(error)})
        except (ValueError, UnicodeDecodeError, TypeError):
            send_json(self, 400, {"error": "Invalid apply request."})
        except Exception:
            send_json(self, 500, {"error": "Configuration apply failed."})

    def handle_generate_configs(self):
        try:
            data = self.read_json_body()
            repo_name = data.get("repository", "")
            project_path = self.get_repository_path(repo_name)

            if project_path is None:
                send_json(self, 404, {
                    "error": "Valid Git repository not found."
                })
                return

            artifact_root = os.path.realpath(ARTIFACT_DIR)
            if (
                not os.path.isdir(artifact_root)
                or os.path.islink(ARTIFACT_DIR)
            ):
                send_json(self, 500, {
                    "error": "Persistent artifact storage is unavailable."
                })
                return

            generated_root = os.path.join(artifact_root, "generated-configs")
            os.makedirs(generated_root, exist_ok=True)
            generated_root = os.path.realpath(generated_root)

            try:
                root_is_safe = (
                    os.path.commonpath(
                        [artifact_root, generated_root]
                    ) == artifact_root
                )
            except ValueError:
                root_is_safe = False

            if not root_is_safe or os.path.islink(
                os.path.join(artifact_root, "generated-configs")
            ):
                send_json(self, 500, {
                    "error": "Generated configuration storage path is unsafe."
                })
                return

            output_path = os.path.join(generated_root, repo_name)
            archived_path = None
            invalidate_previews(repo_name)

            # Preserve older generated bundles instead of making regeneration
            # impossible or deleting user data. The latest bundle always lives
            # at generated-configs/<repository>/ for the image builder.
            if os.path.lexists(output_path):
                if os.path.islink(output_path) or not os.path.isdir(output_path):
                    send_json(self, 409, {
                        "error": "Generated configuration path is not a safe directory."
                    })
                    return

                if os.listdir(output_path):
                    archive_root = os.path.join(generated_root, "_archive")
                    os.makedirs(archive_root, exist_ok=True)
                    if os.path.islink(archive_root):
                        send_json(self, 409, {
                            "error": "Generated configuration archive path is unsafe."
                        })
                        return

                    archived_path = os.path.join(
                        archive_root,
                        f"{repo_name}-{time.time_ns()}"
                    )
                    os.rename(output_path, archived_path)

            env = os.environ.copy()
            env["PROJECT_PATH"] = project_path
            env["GENERATED_CONFIG_PATH"] = output_path

            result = subprocess.run(
                ["python", "/pipeline/generate_configs.py"],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )

            try:
                output = json.loads(result.stdout)
            except (ValueError, TypeError):
                send_json(self, 500, {
                    "error": "Configuration generator returned invalid output.",
                    "details": (result.stderr or result.stdout)[-2000:],
                    "previous_bundle_archived": archived_path,
                })
                return

            successful = (
                result.returncode == 0
                and output.get("status") == "success"
            )

            if successful:
                required_files = [
                    os.path.join(output_path, "Dockerfile"),
                    os.path.join(output_path, "source", "Dockerfile"),
                ]
                if any(
                    os.path.islink(path) or not os.path.isfile(path)
                    for path in required_files
                ):
                    send_json(self, 500, {
                        "error": (
                            "Configuration generation reported success, but the "
                            "bundle is missing its root or source Dockerfile."
                        ),
                        "previous_bundle_archived": archived_path,
                    })
                    return

            if archived_path:
                output["previous_bundle_archived"] = archived_path

            send_json(
                self,
                200 if successful else 422,
                output
            )

        except subprocess.TimeoutExpired:
            send_json(self, 504, {
                "error": "Configuration generation timed out."
            })

        except (ValueError, UnicodeDecodeError):
            send_json(self, 400, {
                "error": "Invalid JSON request."
            })

        except Exception:
            send_json(self, 500, {
                "error": "Configuration generation failed."
            })


    def log_message(self, format_string, *args):
        print("DeployX worker:", format_string % args)


if __name__ == "__main__":
    server = ThreadingHTTPServer(
        ("0.0.0.0", 8000),
        WorkerHandler
    )
    print("DeployX worker API listening on port 8000")
    server.serve_forever()
