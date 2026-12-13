# Generates the GitHub Actions workflows for every repository.
#
# The workflows are intentionally identical per language: repository variables
# (ECS_SERVICE, ECR_REPOSITORY, CONTAINER_NAME, SSM_PREFIX) decouple the file
# from the repository it lives in. order-service is the only service with a
# database migration step. Re-run this script after adding a new service.
#
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File infrastructure-service/tools/scaffold-workflows.ps1
# (PowerShell 5.1 or newer; the script writes UTF-8 without a BOM.)

$ErrorActionPreference = "Stop"
$root = Resolve-Path (Join-Path $PSScriptRoot "..\..")

function Write-RepoFile {
    param([string]$Repository, [string]$RelativePath, [string]$Content)
    $path = Join-Path $root "$Repository\$RelativePath"
    New-Item -ItemType Directory -Force -Path (Split-Path $path -Parent) | Out-Null
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($path, $Content, $utf8)
    Write-Host "wrote $path"
}

function Write-Workflow {
    param([string]$Repository, [string]$Name, [string]$Content)
    $directory = Join-Path $root "$Repository\.github\workflows"
    New-Item -ItemType Directory -Force -Path $directory | Out-Null
    $path = Join-Path $directory $Name
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($path, $Content, $utf8)
    Write-Host "wrote $path"
}

$javaCi = @'
name: ci

on:
  push:
  pull_request:

permissions:
  contents: read

concurrency:
  group: ci-${{ github.repository }}-${{ github.ref }}
  cancel-in-progress: true

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: '17'
          cache: maven

      - name: Build and test
        run: mvn -B -ntp verify
'@

$frontendCi = @'
name: ci

on:
  push:
  pull_request:

permissions:
  contents: read

concurrency:
  group: ci-${{ github.repository }}-${{ github.ref }}
  cancel-in-progress: true

jobs:
  build:
    runs-on: ubuntu-latest
    env:
      NEXT_TELEMETRY_DISABLED: '1'
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-node@v4
        with:
          node-version: '22'
          cache: npm

      - run: npm ci --no-audit --no-fund

      - run: npm run lint

      - run: npm run build
'@

$deploy = @'
name: deploy

on:
  push:
    branches: [main]
  workflow_dispatch:
    inputs:
      image_tag:
        description: Existing ECR image tag to deploy (skips the build)
        required: false
      task_revision:
        description: Task definition revision to roll back to (skips build and migration)
        required: false

permissions:
  id-token: write
  contents: read

concurrency:
  group: deploy-${{ github.repository }}
  cancel-in-progress: false

env:
  AWS_REGION: ${{ vars.AWS_REGION }}
  ECR_REPOSITORY: ${{ vars.ECR_REPOSITORY }}
  ECS_SERVICE: ${{ vars.ECS_SERVICE }}
  TASK_FAMILY: ${{ vars.TASK_FAMILY }}
  CONTAINER_NAME: ${{ vars.CONTAINER_NAME }}
  SSM_PREFIX: ${{ vars.SSM_PREFIX }}

jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: production
    steps:
      - uses: actions/checkout@v4

      - name: Configure AWS credentials
        uses: aws-actions/configure-aws-credentials@v4
        with:
          role-to-assume: ${{ secrets.AWS_DEPLOY_ROLE_ARN }}
          aws-region: ${{ env.AWS_REGION }}

      - name: Resolve deployment targets
        env:
          INPUT_CLUSTER: ${{ vars.ECS_CLUSTER }}
          INPUT_FAMILY: ${{ vars.TASK_FAMILY }}
        run: |
          ECS_CLUSTER="${INPUT_CLUSTER}"
          if [ -z "$ECS_CLUSTER" ]; then
            ECS_CLUSTER=$(aws ssm get-parameter --name "$SSM_PREFIX/cluster" --query Parameter.Value --output text)
          fi
          TASK_FAMILY="${INPUT_FAMILY:-$ECS_SERVICE}"
          echo "ECS_CLUSTER=$ECS_CLUSTER" >> "$GITHUB_ENV"
          echo "TASK_FAMILY=$TASK_FAMILY" >> "$GITHUB_ENV"

      - name: Prepare image
        id: image
        env:
          INPUT_TAG: ${{ inputs.image_tag }}
          TASK_REVISION: ${{ inputs.task_revision }}
        run: |
          if [ -n "$TASK_REVISION" ]; then
            echo "skip=true" >> "$GITHUB_OUTPUT"
            exit 0
          fi

          REGISTRY=$(aws ecr describe-repositories --repository-names "$ECR_REPOSITORY" \
            --query 'repositories[0].repositoryUri' --output text | cut -d/ -f1)
          TAG="${INPUT_TAG:-$GITHUB_SHA}"
          IMAGE="$REGISTRY/$ECR_REPOSITORY:$TAG"

          if [ -z "$INPUT_TAG" ]; then
            aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"
            docker build -t "$IMAGE" .
            docker push "$IMAGE"
            docker tag "$IMAGE" "$REGISTRY/$ECR_REPOSITORY:latest"
            docker push "$REGISTRY/$ECR_REPOSITORY:latest"
          fi

          echo "image=$IMAGE" >> "$GITHUB_OUTPUT"
          echo "skip=false" >> "$GITHUB_OUTPUT"

      # Gate the deploy on the image itself. ECR scan-on-push is advisory; this
      # step blocks a revision with unfixed critical vulnerabilities.
      - name: Scan image
        if: github.event_name != 'workflow_dispatch' || inputs.task_revision == ''
        uses: aquasecurity/trivy-action@v0.36.0
        with:
          scan-type: image
          image-ref: ${{ steps.image.outputs.image }}
          severity: CRITICAL
          ignore-unfixed: true
          exit-code: '1'
          format: table

      - name: Register task definition
        if: github.event_name != 'workflow_dispatch' || inputs.task_revision == ''
        id: taskdef
        env:
          IMAGE: ${{ steps.image.outputs.image }}
        run: |
          CURRENT=$(aws ecs describe-task-definition --task-definition "$TASK_FAMILY" --query taskDefinition --output json)
          NEXT=$(echo "$CURRENT" | jq \
            --arg image "$IMAGE" \
            --arg name "$CONTAINER_NAME" \
            '.containerDefinitions |= map(if .name == $name then .image = $image else . end)
             | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities, .registeredAt, .registeredBy)')
          echo "$NEXT" > /tmp/taskdef.json
          REVISION=$(aws ecs register-task-definition --cli-input-json file:///tmp/taskdef.json \
            --query 'taskDefinition.revision' --output text)
          echo "revision=$REVISION" >> "$GITHUB_OUTPUT"

      - name: Deploy revision
        if: github.event_name != 'workflow_dispatch' || inputs.task_revision == ''
        env:
          REVISION: ${{ steps.taskdef.outputs.revision }}
        run: |
          aws ecs update-service --cluster "$ECS_CLUSTER" --service "$ECS_SERVICE" \
            --task-definition "$TASK_FAMILY:$REVISION" \
            --deployment-configuration "deploymentCircuitBreaker={enable=true,rollback=true},maximumPercent=200,minimumHealthyPercent=100"
          aws ecs wait services-stable --cluster "$ECS_CLUSTER" --services "$ECS_SERVICE"

      - name: Roll back to task revision
        if: github.event_name == 'workflow_dispatch' && inputs.task_revision != ''
        run: |
          aws ecs update-service --cluster "$ECS_CLUSTER" --service "$ECS_SERVICE" \
            --task-definition "$TASK_FAMILY:${{ inputs.task_revision }}" \
            --deployment-configuration "deploymentCircuitBreaker={enable=true,rollback=true},maximumPercent=200,minimumHealthyPercent=100"
          aws ecs wait services-stable --cluster "$ECS_CLUSTER" --services "$ECS_SERVICE"

      # services-stable also returns true after the circuit breaker rolls back,
      # so confirm the service actually settled on the revision we asked for.
      - name: Verify rollout
        env:
          EXPECTED_REVISION: ${{ inputs.task_revision != '' && inputs.task_revision || steps.taskdef.outputs.revision }}
        run: |
          ACTUAL=$(aws ecs describe-services --cluster "$ECS_CLUSTER" --services "$ECS_SERVICE" \
            --query 'services[0].taskDefinition' --output text)
          case "$ACTUAL" in
            */"$TASK_FAMILY:$EXPECTED_REVISION")
              echo "service is on $TASK_FAMILY:$EXPECTED_REVISION"
              ;;
            *)
              echo "deployment did not settle: expected $TASK_FAMILY:$EXPECTED_REVISION, got $ACTUAL"
              exit 1
              ;;
          esac

      - name: Smoke test
        if: (github.event_name != 'workflow_dispatch' || inputs.task_revision == '') && vars.SMOKE_URL != ''
        env:
          SMOKE_URL: ${{ vars.SMOKE_URL }}
        run: |
          for attempt in $(seq 1 10); do
            if curl -fsS "$SMOKE_URL"; then
              exit 0
            fi
            sleep 6
          done
          exit 1
'@

# order-service runs Flyway in a dedicated ECS task before the service update.
$orderDeploy = $deploy.Replace(
    "      - name: Register task definition",
    @'
      - name: Run database migration
        if: github.event_name != 'workflow_dispatch' || inputs.task_revision == ''
        env:
          IMAGE: ${{ steps.image.outputs.image }}
        run: |
          SUBNETS=$(aws ssm get-parameter --name "$SSM_PREFIX/subnets" --query Parameter.Value --output text)
          SECURITY_GROUPS=$(aws ssm get-parameter --name "$SSM_PREFIX/security_groups" --query Parameter.Value --output text)
          FAMILY=$(aws ssm get-parameter --name "$SSM_PREFIX/migration_family" --query Parameter.Value --output text)

          TASK=$(aws ecs run-task \
            --cluster "$ECS_CLUSTER" \
            --task-definition "$FAMILY" \
            --launch-type FARGATE \
            --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SECURITY_GROUPS],assignPublicIp=DISABLED}" \
            --overrides "{\"containerOverrides\":[{\"name\":\"$CONTAINER_NAME\",\"image\":\"$IMAGE\"}]}" \
            --query 'tasks[0].taskArn' --output text)

          aws ecs wait tasks-stopped --cluster "$ECS_CLUSTER" --tasks "$TASK"
          EXIT_CODE=$(aws ecs describe-tasks --cluster "$ECS_CLUSTER" --tasks "$TASK" \
            --query 'tasks[0].containers[0].exitCode' --output text)
          echo "migration exit code: $EXIT_CODE"
          test "$EXIT_CODE" = "0"

      - name: Register task definition
'@)

$javaSecurity = @'
name: security

on:
  push:
    branches: [main, backup]
  pull_request:
  schedule:
    - cron: '17 3 * * 1'

permissions:
  contents: read
  security-events: write

concurrency:
  group: security-${{ github.repository }}-${{ github.ref }}
  cancel-in-progress: true

jobs:
  secrets:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      # gitleaks CLI: the action requires a paid licence for organisation repos.
      - name: Scan for committed secrets
        run: |
          docker run --rm -v "$PWD:/repo" zricethezav/gitleaks:latest detect \
            --source=/repo --redact --verbose --exit-code=1

  dependencies:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Trivy filesystem scan
        uses: aquasecurity/trivy-action@v0.36.0
        with:
          scan-type: fs
          scan-ref: .
          # Trivy resolves pom.xml parents over the network, which Maven Central
          # rate-limits from CI IPs. Dependencies are covered by dependency-review,
          # Dependabot and the image scan in the deploy workflow.
          skip-files: '**/pom.xml'
          scanners: secret,misconfig
          severity: CRITICAL
          ignore-unfixed: true
          exit-code: '1'
          format: table

  codeql:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: github/codeql-action/init@v3
        with:
          languages: java-kotlin
          queries: security-extended
      - uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: '17'
          cache: maven
      - name: Compile for analysis
        run: mvn -B -ntp -DskipTests package
      - uses: github/codeql-action/analyze@v3

  dependency-review:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/dependency-review-action@v4
        with:
          fail-on-severity: high
'@

$frontendSecurity = @'
name: security

on:
  push:
    branches: [main, backup]
  pull_request:
  schedule:
    - cron: '17 3 * * 1'

permissions:
  contents: read
  security-events: write

concurrency:
  group: security-${{ github.repository }}-${{ github.ref }}
  cancel-in-progress: true

jobs:
  secrets:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      # gitleaks CLI: the action requires a paid licence for organisation repos.
      - name: Scan for committed secrets
        run: |
          docker run --rm -v "$PWD:/repo" zricethezav/gitleaks:latest detect \
            --source=/repo --redact --verbose --exit-code=1

  dependencies:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Trivy filesystem scan
        uses: aquasecurity/trivy-action@v0.36.0
        with:
          scan-type: fs
          scan-ref: .
          # Trivy resolves pom.xml parents over the network, which Maven Central
          # rate-limits from CI IPs. Dependencies are covered by dependency-review,
          # Dependabot and the image scan in the deploy workflow.
          skip-files: '**/pom.xml'
          scanners: secret,misconfig
          severity: CRITICAL
          ignore-unfixed: true
          exit-code: '1'
          format: table

  npm-audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: '22'
          cache: npm
      - run: npm ci --no-audit --no-fund
      - name: Audit production dependencies
        run: npm audit --omit=dev --audit-level=high

  codeql:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: github/codeql-action/init@v3
        with:
          languages: javascript-typescript
          queries: security-extended
      - uses: github/codeql-action/analyze@v3

  dependency-review:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/dependency-review-action@v4
        with:
          fail-on-severity: high
'@

$infraSecurity = @'
name: security

on:
  push:
    branches: [main, backup]
  pull_request:
  schedule:
    - cron: '17 3 * * 1'

permissions:
  contents: read
  security-events: write

concurrency:
  group: security-${{ github.repository }}-${{ github.ref }}
  cancel-in-progress: true

jobs:
  secrets:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      # gitleaks CLI: the action requires a paid licence for organisation repos.
      - name: Scan for committed secrets
        run: |
          docker run --rm -v "$PWD:/repo" zricethezav/gitleaks:latest detect \
            --source=/repo --redact --verbose --exit-code=1

  dependencies:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Trivy filesystem scan
        uses: aquasecurity/trivy-action@v0.36.0
        with:
          scan-type: fs
          scan-ref: .
          # Trivy resolves pom.xml parents over the network, which Maven Central
          # rate-limits from CI IPs. Dependencies are covered by dependency-review,
          # Dependabot and the image scan in the deploy workflow.
          skip-files: '**/pom.xml'
          # Terraform is covered by the dedicated config scans below, which
          # apply the documented exceptions in each .trivyignore. deploy/ec2
          # holds the compose override for the single-host stack.
          skip-dirs: 'terraform,terraform-ec2,deploy/ec2'
          scanners: secret,misconfig
          severity: CRITICAL
          ignore-unfixed: true
          exit-code: '1'
          format: table
      - name: Trivy infrastructure scan (ECS)
        uses: aquasecurity/trivy-action@v0.36.0
        with:
          scan-type: config
          scan-ref: terraform
          trivyignores: terraform/.trivyignore
          severity: CRITICAL
          exit-code: '1'
          format: table
      - name: Trivy infrastructure scan (EC2)
        uses: aquasecurity/trivy-action@v0.36.0
        with:
          scan-type: config
          scan-ref: terraform-ec2
          trivyignores: terraform-ec2/.trivyignore
          severity: CRITICAL
          exit-code: '1'
          format: table

  dependency-review:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/dependency-review-action@v4
        with:
          fail-on-severity: high
'@

$javaDependabot = @'
version: 2
updates:
  - package-ecosystem: maven
    directory: /
    schedule:
      interval: weekly
    open-pull-requests-limit: 5
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
  - package-ecosystem: docker
    directory: /
    schedule:
      interval: weekly
'@

$frontendDependabot = @'
version: 2
updates:
  - package-ecosystem: npm
    directory: /
    schedule:
      interval: weekly
    open-pull-requests-limit: 5
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
  - package-ecosystem: docker
    directory: /
    schedule:
      interval: weekly
'@

$infraDependabot = @'
version: 2
updates:
  - package-ecosystem: terraform
    directory: /terraform
    schedule:
      interval: weekly
    open-pull-requests-limit: 5
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
  - package-ecosystem: docker
    directory: /
    schedule:
      interval: weekly
'@

$javaServices = @(
    "api-gateway",
    "user-service",
    "product-service",
    "inventory-service",
    "order-service",
    "notification-service"
)

foreach ($service in $javaServices) {
    Write-Workflow -Repository $service -Name "ci.yml" -Content $javaCi
    $content = if ($service -eq "order-service") { $orderDeploy } else { $deploy }
    Write-Workflow -Repository $service -Name "deploy.yml" -Content $content
    Write-Workflow -Repository $service -Name "security.yml" -Content $javaSecurity
    Write-RepoFile -Repository $service -RelativePath ".github\dependabot.yml" -Content $javaDependabot
}

Write-Workflow -Repository "frontend" -Name "ci.yml" -Content $frontendCi
Write-Workflow -Repository "frontend" -Name "deploy.yml" -Content $deploy
Write-Workflow -Repository "frontend" -Name "security.yml" -Content $frontendSecurity
Write-RepoFile -Repository "frontend" -RelativePath ".github\dependabot.yml" -Content $frontendDependabot

Write-Workflow -Repository "infrastructure-service" -Name "security.yml" -Content $infraSecurity
Write-RepoFile -Repository "infrastructure-service" -RelativePath ".github\dependabot.yml" -Content $infraDependabot
