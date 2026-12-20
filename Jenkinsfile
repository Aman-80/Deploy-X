pipeline {
    agent any

    options {
        timestamps()
        disableConcurrentBuilds()
        buildDiscarder(logRotator(numToKeepStr: '20', artifactNumToKeepStr: '10'))
        skipDefaultCheckout(true)
    }

    environment {
        // Jenkins reaches the isolated DeployX DinD builder over its private network.
        DOCKER_HOST = 'tcp://deployx-builder:2375'
        CI_TEST_IMAGE = "deployx/ci-tests:${BUILD_NUMBER}"
        PLATFORM_IMAGE = "deployx/platform-ci:${BUILD_NUMBER}"
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
                script {
                    env.DEPLOYX_COMMIT = sh(
                        script: 'git rev-parse --short HEAD',
                        returnStdout: true
                    ).trim()
                }
                echo "Checked out DeployX commit ${env.DEPLOYX_COMMIT}"
            }
        }

        stage('Preflight') {
            steps {
                sh '''
                    set -eu
                    test -f app/app.py
                    test -f pipeline/worker_api.py
                    test -d tests
                    test -f ci/Dockerfile
                    test -f Dockerfile

                    echo "Checking the Jenkins-to-Builder connection..."
                    docker version
                    docker buildx version
                    docker compose version
                '''
            }
        }

        stage('Approve CI build') {
            steps {
                timeout(time: 30, unit: 'MINUTES') {
                    input(
                        id: 'ApproveDeployXBuild',
                        message: 'Approve the isolated unit-test container build/run and the DeployX platform image build on the dedicated Docker Builder? No application deployment or Compose stack startup will occur.',
                        ok: 'Approve CI build'
                    )
                }
            }
        }

        stage('Unit Tests') {
            steps {
                sh '''
                    set -eu
                    echo "Building the isolated Python test runner..."
                    docker build -f ci/Dockerfile -t "$CI_TEST_IMAGE" .

                    echo "Running the repository unit tests..."
                    docker run --rm "$CI_TEST_IMAGE"
                '''
            }
        }

        stage('Build DeployX Image') {
            steps {
                sh '''
                    set -eu
                    echo "Building the DeployX platform image..."
                    docker build -t "$PLATFORM_IMAGE" .
                    docker image inspect "$PLATFORM_IMAGE" --format 'Built image ID: {{.Id}}'
                '''
            }
        }

        stage('Archive Build Metadata') {
            steps {
                script {
                    writeFile(
                        file: 'build-metadata.txt',
                        text: """Job: ${env.JOB_NAME}
Build: ${env.BUILD_NUMBER}
Commit: ${env.DEPLOYX_COMMIT}
Image: ${env.PLATFORM_IMAGE}
"""
                    )
                }
                archiveArtifacts artifacts: 'build-metadata.txt', fingerprint: true
            }
        }
    }

    post {
        always {
            // Keep the platform image for the next controlled deployment step.
            // Remove only this build's temporary test-runner image.
            sh 'docker image rm -f "$CI_TEST_IMAGE" >/dev/null 2>&1 || true'
            echo 'DeployX CI pipeline finished. No application deployment was performed.'
        }
        success {
            echo "DeployX CI passed. Platform image: ${env.PLATFORM_IMAGE}"
        }
        failure {
            echo 'DeployX CI failed. Review the stage log before retrying.'
        }
    }
}
