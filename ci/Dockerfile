FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /workspace

# The repository .dockerignore keeps local secrets, databases, caches,
# Git metadata and DeployX apply backups out of this build context.
COPY . /workspace

CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]
