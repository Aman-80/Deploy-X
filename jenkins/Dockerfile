# Extend the exact Jenkins image already running in the user's environment.
# Update this digest intentionally when upgrading Jenkins.
FROM jenkins/jenkins@sha256:8547df3b0db2803d158ecc9499207a056bb30c23fddc18bb5b4a4dc14e77dd09

USER root

# Install the Docker CLI and client-side plugins only. The Docker daemon remains
# the separate DeployX Docker-in-Docker builder, reached through DOCKER_HOST.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg \
        -o /etc/apt/keyrings/docker.asc \
    && chmod a+r /etc/apt/keyrings/docker.asc \
    && . /etc/os-release \
    && printf '%s\n' \
        'Types: deb' \
        'URIs: https://download.docker.com/linux/debian' \
        "Suites: ${VERSION_CODENAME}" \
        'Components: stable' \
        "Architectures: $(dpkg --print-architecture)" \
        'Signed-By: /etc/apt/keyrings/docker.asc' \
        > /etc/apt/sources.list.d/docker.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        docker-ce-cli \
        docker-compose-plugin \
        docker-buildx-plugin \
    && docker --version \
    && docker compose version \
    && docker buildx version \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Jenkins runs as its normal unprivileged user. Configure DOCKER_HOST at
# container runtime so this image can be reused with another trusted builder.
USER jenkins
