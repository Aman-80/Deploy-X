# DeployX Pipeline Job

This job validates the DeployX repository and builds a versioned platform image.
It is intentionally separate from existing Jenkins jobs.

## Create the job

1. In Jenkins, select **New Item**.
2. Name it **DeployX-Pipeline** and choose **Pipeline**.
3. Under **Pipeline**, select **Pipeline script from SCM**.
4. Select **Git** and use:
   - Repository URL: `https://github.com/Aman-80/Deploy-X.git`
   - Branch specifier: `*/feature/docker-build-engine`
   - Script path: `Jenkinsfile`
5. Save the job. Leave polling and webhook triggers disabled initially; run it manually.

The repository is checked out from the development branch. The root `Jenkinsfile`
sets `DOCKER_HOST=tcp://deployx-builder:2375` for its pipeline steps.

## What a run does

1. Checks out the selected branch.
2. Confirms required repository files and Docker client/Builder connectivity.
3. Pauses at an explicit Jenkins approval gate.
4. Builds and runs the isolated Python test-runner image from `ci/Dockerfile`.
5. Builds the DeployX platform image from the root `Dockerfile`.
6. Archives build metadata in Jenkins.

The resulting platform image is tagged:

`deployx/platform-ci:<Jenkins build number>`

The temporary test-runner image is removed after the run. The platform image is retained.

## What this job deliberately does not do

- It does not run `docker compose up`.
- It does not start, stop, replace or delete DeployX services.
- It does not deploy an application.
- It does not change existing Jenkins jobs.
- It does not run automatically on every push.

A Docker build executes Dockerfile instructions and dependency installation. Review
branch changes and approve the Jenkins input gate only for trusted source code.

## Builder access

The Jenkins controller must be connected to the `deployx-jenkins-builder`
internal network, where `deployx-builder` is reachable by that DNS name.

The Builder API on port 2375 is unauthenticated and non-TLS in this development
setup. Anyone able to execute trusted Jenkins pipeline code with this connection
can control the isolated Builder daemon. Keep Jenkins access restricted and do
not enable untrusted pull-request builds.
