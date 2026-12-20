# DeployX Jenkins Docker tools image

This folder builds a custom Jenkins controller image based on the exact
`jenkins/jenkins` image digest currently running in the developer environment.

## Included

- Docker CLI (`docker-ce-cli`)
- Docker Compose v2 plugin (`docker-compose-plugin`)
- Docker Buildx plugin (`docker-buildx-plugin`)

It intentionally does **not** install or start a Docker daemon inside Jenkins.
The intended daemon is the separate DeployX Docker-in-Docker builder.

## Build

From the Deploy-X repository root:

```powershell
docker build -t deployx-jenkins:docker-tools ./jenkins
```

The Dockerfile pins the existing Jenkins image digest so this tooling change
does not also upgrade Jenkins. To upgrade Jenkins, change the pinned base
digest deliberately and test that upgrade separately.

## Smoke-test the image before replacing the current Jenkins container

This starts a disposable container, does not mount `jenkins_home`, and does
not publish ports:

```powershell
docker run --rm \
  --network deployx--_build-engine \
  --env DOCKER_HOST=tcp://deployx-builder:2375 \
  --entrypoint bash \
  deployx-jenkins:docker-tools \
  -lc 'docker --version && docker compose version && docker buildx version && docker version && docker info'
```

The smoke test should show both the client and server versions. The server
should be the existing DeployX Builder (currently Docker Engine 27.5.1).

## Runtime connection and security

When the custom image is used for the Jenkins controller, set:

```text
DOCKER_HOST=tcp://deployx-builder:2375
```

Attach the Jenkins container to both its existing `jenkins` network and
`deployx--_build-engine`. The latter is the existing Compose network shared
with `deployx-builder`; the Jenkins container was manually attached to it for
the current connectivity test.

**Security:** Docker API port 2375 is an unauthenticated, non-TLS control
interface in the current DeployX builder setup. Do not publish it on the host
or expose the builder network to untrusted containers. Jenkins administrators
and anyone able to run jobs on this controller can effectively control the
builder daemon and the containers/images it manages. Keep Jenkins access
restricted to trusted users and restrict host access to the Jenkins UI.

## Existing Jenkins data

The current controller uses the named Docker volume `jenkins_home` mounted at
`/var/jenkins_home`, with restart policy `on-failure`. Preserve that exact
volume when recreating the controller. Jobs, plugin data, users, and build
history live there.

Do not remove the old Jenkins container or volume as part of the image build or
smoke test. Only plan a controller replacement after the disposable image test
passes and the current container settings have been rechecked. Keep a rollback
path to the original `jenkins/jenkins:lts` image and the same `jenkins_home`
volume.
