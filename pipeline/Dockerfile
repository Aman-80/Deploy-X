FROM python:3.12-slim

# The worker talks to the separate Docker-in-Docker builder, so it needs
# the Docker client only (not a second daemon inside this container).
# Debian splits the client into docker-cli; docker.io is the daemon package.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates docker-cli \
    && docker --version \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace

COPY checkout.py /pipeline/checkout.py
COPY detect_project.py /pipeline/detect_project.py
COPY worker_api.py /pipeline/worker_api.py
COPY test_project.py /pipeline/test_project.py
COPY build_project.py /pipeline/build_project.py
COPY build_image.py /pipeline/build_image.py
COPY generate_configs.py /pipeline/generate_configs.py
COPY generators/ /pipeline/generators/

CMD ["python", "/pipeline/checkout.py"]
