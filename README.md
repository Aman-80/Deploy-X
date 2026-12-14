# DeployX — Automated DevOps Setup, CI/CD & Deployment Platform

**Connect a GitHub repository. Generate its DevOps setup. Build, deploy, monitor and roll back the application.**

DeployX is a portfolio-focused DevOps automation platform in active development. Its goal is to reduce the manual work required to prepare an application for deployment by analyzing a repository and generating the Docker, Docker Compose, Nginx and Jenkins configuration that fits the detected project.

## Product workflow

```text
GitHub Repository
       |
       v
Repository Checkout & Project Detection
       |
       v
Deployment Strategy Selection
       |
       v
Generate DevOps Bundle
(Dockerfile, Compose, Nginx, Jenkinsfile, scripts, env template)
       |
       v
Preview Files & Compare Existing Content
       |
       v
Explicit Per-File Approval
       |
       v
Apply Selected Files (Back Up Overwrites)
       |
       v
Validate Configuration
       |
       v
Build Docker Image
       |
       v
Deploy Application
       |
       v
Nginx Reverse Proxy
       |
       v
Live Application + Health Checks
       |
       v
Logs, Version History & Rollback
```

## Current capabilities

- Register GitHub repositories and check them out into DeployX-managed storage.
- Detect supported project types, frameworks and application characteristics.
- Select a deployment strategy for supported web applications and static sites.
- Generate a reviewable deployment bundle outside the original source checkout.
- Preview generated files, compare existing files with unified diffs, and classify files as new, unchanged or conflicting.
- Apply only explicitly selected generated files to the checkout; conflicting files require separate overwrite approval and are backed up under `.deployx-backup/`.
- Generate versioned Docker images and deploy them using an isolated Docker-in-Docker builder.
- Maintain a Deployment Manager with application status, health, published ports, logs and Start / Stop / Restart controls.
- Preserve immutable image versions and support operator-triggered rollback after a health check.
- Record pipeline runs and deployment commands in the dashboard.

## Generated DevOps bundle

For supported projects, the generator produces a set of deployment files tailored to the detected framework:

| File | Purpose |
|---|---|
| `Dockerfile` | Build the application image |
| `.dockerignore` | Exclude secrets, caches and local files from repository-root Docker build contexts |
| `docker-compose.yml` | Run the application and Nginx services |
| `nginx.conf` | Serve a static site or reverse-proxy traffic to the app |
| `Jenkinsfile` | Jenkins pipeline with validation, build/deploy approvals and health verification |
| `.dockerignore` | Exclude secrets, caches and unnecessary build context files |
| `.env.example` | List detected runtime environment variables with safe placeholders |
| `.gitignore` | Keep real environment files, logs and local backups out of source control |
| `scripts/validate.sh` | Validate Docker and Compose configuration |
| `scripts/test.sh` | Run an optional operator-configured project test command |
| `scripts/build.sh` | Build the application image |
| `scripts/deploy.sh` | Start the generated stack using the selected image |
| `scripts/healthcheck.sh` | Verify the deployed HTTP endpoint |
| `scripts/rollback.sh` | Switch to a previously built local image selected by the operator |
| `Makefile` | Shortcuts for common deployment operations |
| `DEPLOYMENT-README.md` | Project-specific setup and deployment instructions |

The generator currently has templates for **Flask, FastAPI, Express, React/Vite and static websites**. Unsupported or ambiguous projects require manual review rather than receiving a guessed deployment template.

Generated configurations are written into a separate artifact bundle first. The dashboard can preview their contents and show unified diffs against existing files. Applying is a separate, explicit action: new files must be selected, conflicting files require a separate overwrite selection, and overwritten content is backed up before replacement. The generated source snapshot is not copied into the checkout; the applied Compose file is adjusted to build from the repository root.

## Deployment modes

### Docker Compose — current mode

The current application deployment workflow uses Docker images, a managed Docker engine and Nginx reverse proxying. It is intended for local development, demonstrations and single-host deployments.

### Kubernetes — planned mode

Kubernetes support is part of the product roadmap, not yet implemented. The planned mode will generate Kubernetes resources and Helm charts, connect to a selected cluster, and provide a separate deployment workflow. Docker Compose will remain available for simpler deployments.

## Technology stack

| Area | Technology |
|---|---|
| Dashboard and API | Python, Flask |
| Frontend | HTML, CSS, JavaScript |
| Repository and pipeline metadata | SQLite |
| Containerization | Docker, Docker Compose |
| Image build isolation | Docker-in-Docker builder |
| Reverse proxy | Nginx |
| CI/CD configuration generation | Jenkins Pipeline |
| Source control | Git, GitHub |
| Runtime monitoring | Docker API through a restricted monitoring gateway |

## Architecture overview

```text
                         Browser
                            |
                            v
                    DeployX Flask App
                       Port 5001
                            |
                 +----------+----------+
                 |                     |
                 v                     v
            SQLite Database       Worker API
                                      |
                           Repository + Generator
                                      |
                                      v
                              Artifact Storage
                                      |
                                      v
                             Docker-in-Docker
                                Builder
                                      |
                                      v
                         Managed App Containers
                                      |
                                      v
                             Nginx / App URL

        Docker monitoring uses a separate restricted gateway.
```

## Run DeployX locally

### Requirements

- Docker Desktop or Docker Engine
- Docker Compose plugin
- Git
- A modern web browser

### 1. Clone the development branch

```bash
git clone -b feature/docker-build-engine https://github.com/Aman-80/Deploy-X.git
cd Deploy-X
```

### 2. Validate the platform Compose file

```bash
docker compose config -q
```

### 3. Build and start DeployX

```bash
docker compose up -d --build
```

### 4. Check services

```bash
docker compose ps -a
```

### 5. Open the dashboard

```text
http://localhost:5001
```

## Useful commands

```bash
# Platform status
docker compose ps

# Dashboard logs
docker compose logs -f deployx-app

# Worker logs
docker compose logs -f deployx-worker-api

# Rebuild only the dashboard and worker after code changes
docker compose build deployx-app deployx-worker-api
docker compose up -d --no-deps deployx-app deployx-worker-api

# Stop platform containers without deleting persistent data
docker compose down
```

Avoid `docker compose down -v` unless you intentionally want to delete DeployX's persistent volumes and their contents.

## Unit tests

The repository includes standard-library unit tests for the generated DevOps bundle. They do not invoke Docker or execute application code.

```bash
python -m unittest discover -s tests
```

These checks are provided for the development workflow; run them when preparing or validating a local change.

## Repository structure

```text
DeployX/
├── app/
│   ├── app.py
│   └── templates/
│       └── index.html
├── pipeline/
│   ├── detect_project.py
│   ├── generate_configs.py
│   ├── generators/
│   │   ├── base.py
│   │   ├── config_bundle.py
│   │   └── devops_assets.py
│   ├── build_image.py
│   ├── worker_api.py
│   └── Dockerfile
├── monitoring/
│   └── nginx.conf
├── sample-app/
├── docs/
├── Dockerfile
└── docker-compose.yml
```

## Security and operational notes

- Configuration generation and preview read source files; they do not import or execute the application.
- Applying is limited to an allowlist of generated root configuration files and support scripts. The generated source snapshot is never applied.
- Existing files are not overwritten by default. Explicit overwrite approvals create backups under `.deployx-backup/<preview-id>/`; stale previews are rejected if target files change before apply.
- Real `.env` files, private keys and credential files are excluded from the generated source snapshot.
- The generated `.env.example` uses placeholders. Replace them with valid values and keep real secrets in a protected environment or CI/CD credential store.
- Docker builds and Jenkins stages can execute project-controlled build scripts and dependency installation. Review repository code and approve build/deployment actions deliberately.
- The generated deployment files are starting points. Confirm entry points, ports, environment variables, persistent storage, health endpoints and TLS settings for each application before production use.
- DeployX is a local development and portfolio project. Its privileged Docker-in-Docker builder is intended for an isolated development environment; production use requires additional hardening, access controls, authentication and operational review.

## Roadmap

- Restore applied configuration backups from the dashboard.
- Add repository-level policy profiles and customizable per-file apply rules.
- Improve framework detection, build/test selection and generated CI/CD stages.
- Stable Nginx routing for multiple applications and domains.
- Kubernetes manifests, Helm charts and cluster deployment.
- Security scanning, monitoring improvements and automated recovery workflows.
- End-to-end reliability testing and production hardening.

---

**DeployX — From GitHub repository to a deployable DevOps workflow.**
