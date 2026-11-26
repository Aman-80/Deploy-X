
pipeline {
    agent any

    options {
        skipDefaultCheckout(true)
        timestamps()
    }

    stages {

        stage('Checkout') {
            steps {
                echo 'Checking out DeployX source code for deploy-x'
                checkout scm
            }
        }

        stage('Project Validation') {
            steps {
                echo 'Validating DeployX project files...'

                sh '''
                    test -f Jenkinsfile
                    test -f Dockerfile
                    test -f docker-compose.yml

                    echo "Project files verified successfully!"
                '''
            }
        }

        stage('Build Preparation') {
            steps {
                echo 'DeployX is ready for the build stage.'
            }
        }

        stage('Pipeline Test') {
            steps {
                echo 'Jenkins is successfully connected to DeployX!'
            }
        }
    }

    post {
        success {
            echo 'SUCCESS: DeployX CI Pipeline completed!'
        }

        failure {
            echo 'FAILURE: Please check the Jenkins console output.'
        }

        always {
            echo 'Pipeline execution finished.'
        }
    }
}
