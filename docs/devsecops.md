# DevSecOps pipeline

Every application repository runs three GitHub Actions workflows:

| Workflow | Trigger | Purpose |
|---|---|---|
| `ci.yml` | every push and pull request | build, test, coverage and SonarCloud analysis (`mvn verify`, `npm lint/build`) |
| `security.yml` | push to `main`/`backup`, every pull request, weekly | secrets, infrastructure/config scanning, CodeQL, dependency review |
| `deploy.yml` | push to `main`, manual dispatch | build, scan and deploy the image to ECS |

`infrastructure-service` additionally has `terraform.yml` (format, validate,
plan, gated apply).

## Code quality: SonarCloud

`ci.yml` runs SonarCloud on every push and pull request. Two repository
settings activate it; two more are optional:

| Setting | Type | Value |
|---|---|---|
| `SONAR_TOKEN` | secret | user token from sonarcloud.io (My Account → Security) |
| `SONAR_ORGANIZATION` | variable | SonarCloud organization key (e.g. `luxeretail`) |
| `SONAR_PROJECT_KEY` | optional variable | overrides the derived key `owner_repository` |
| `SONAR_QUALITY_GATE_WAIT` | optional variable | `true` to fail CI when the quality gate fails (default `false`) |

The step is skipped when the token or the organization is missing, so a fork or
a fresh clone still builds before SonarCloud is wired up.

How each language is scanned:

- **Java services**: `jacoco-maven-plugin` writes
  `target/site/jacoco/jacoco.xml` during `mvn verify`, and `sonar-maven-plugin`
  is pinned in every `pom.xml` so CI and local runs use the same scanner
  version. The Maven scanner imports that report from its default path; the
  `sonar-project.properties` file documents the layout for the CLI scanner and
  keeps automatic analysis from being enabled when a project is imported.
- **Frontend**: the build runs first (so `.next` and lint output exist), then
  `SonarSource/sonarqube-scan-action` analyses `app` and `lib`. Frontend
  coverage is not collected yet; the properties file excludes `public/` assets.
- **infrastructure-service** has no `ci.yml`; Terraform quality is covered by
  `terraform fmt`/`validate` and Trivy config scans.

The quality gate is advisory by default because coverage on new code is low in
a teaching project. Flip `SONAR_QUALITY_GATE_WAIT` to `true` once the gate is
green, then add `SonarCloud` as a required status check on `main`.

## Security gates

| Job | Tool | Blocks on |
|---|---|---|
| `secrets` | gitleaks CLI (full history) | any detected credential |
| `dependencies` | Trivy `fs` (secret + misconfig) | CRITICAL secret or misconfiguration |
| `dependencies` | Trivy `config` on `terraform/` | CRITICAL misconfiguration |
| `dependencies` | Trivy `config` on `terraform-ec2/` | CRITICAL misconfiguration |
| `codeql` | GitHub CodeQL, `security-extended` | results uploaded as code-scanning alerts |
| `dependency-review` | GitHub dependency review (pull requests) | HIGH or CRITICAL new dependency |
| `npm-audit` (frontend) | `npm audit --omit=dev` | HIGH or CRITICAL production dependency |
| `Scan image (deploy gate)` | Trivy image | CRITICAL unfixed vulnerability in the released image |

Every Trivy job also writes a SARIF report and uploads it to code scanning, so
HIGH findings appear in **Security → Code scanning** without failing the build.
Code scanning rejects several SARIF runs that share one category, so each
report has its own: the deploy workflow publishes the image report as
`trivy-image`, and `security.yml` publishes filesystem, Terraform and
Terraform-EC2 results as `trivy-fs`, `trivy-terraform` and
`trivy-terraform-ec2`.

> SonarCloud's Free plan keeps analyses for the main branch and pull requests
> only. The `ci` job still scans the branch it runs on (the log proves the
> scanner and coverage upload work), but a free organization cannot read
> non-main branch data. Run the analysis on `main` when the coverage dashboard
> is part of the demo.

Notes:

- **Maven POMs are excluded from Trivy `fs`.** Trivy resolves parent POMs over
  the network and Maven Central rate-limits shared CI IPs (HTTP 429), which
  fails the job even when the tree is clean. Java dependency risk is covered by
  `dependency-review` on pull requests, Dependabot alerts, and the Trivy image
  scan before every deploy.
- **CodeQL needs a public repository or GitHub Advanced Security.** These
  repositories are public, so it runs without extra licensing. SARIF upload
  from Trivy uses the same permission (`security-events: write`).
- **gitleaks runs as the CLI container**, not `gitleaks-action`, because the
  action requires a paid licence for organisation-owned repositories.
- Only CRITICAL findings fail CI today. Lower the `severity` in
  `security.yml` once the backlog is clean; do not silence a scanner globally.
  HIGH findings are still visible through the SARIF uploads.
- ECR scan-on-push is enabled as advisory. The deploy workflow re-scans the
  exact image tag and blocks the revision, because ECR's finding status is not
  a deploy gate by itself.

## Run the same checks locally

```powershell
# Secrets (current tree)
docker run --rm -v "${PWD}:/repo" zricethezav/gitleaks:latest detect `
  --source=/repo --redact --verbose

# Secrets + misconfigurations
docker run --rm -v "${PWD}:/repo" -v trivy-cache:/root/.cache/trivy `
  aquasec/trivy:latest fs --scanners secret,misconfig --skip-files '**/pom.xml' `
  --severity CRITICAL --no-progress .

# Backend tests + coverage (target/site/jacoco/index.html)
mvn -B -ntp verify

# Coverage + SonarCloud (needs SONAR_TOKEN and SONAR_ORGANIZATION)
mvn -B -ntp verify sonar:sonar `
  "-Dsonar.organization=$env:SONAR_ORGANIZATION" `
  "-Dsonar.projectKey=luxeretail_order-service"

# Frontend
npm ci --no-audit --no-fund
npm audit --omit=dev --audit-level=high
npm run lint
npm run build
```

## Repository settings the workflows expect

- Actions default token permissions: **read-only**. Each workflow requests what
  it needs (`security-events: write` for CodeQL/SARIF, `id-token: write` for
  OIDC).
- `production` environment on every repository, with required reviewers, is
  used by `deploy.yml` and the Terraform apply job.
- SonarCloud: `SONAR_TOKEN` secret and `SONAR_ORGANIZATION` variable per
  repository (see the table above). The workflow derives
  `owner_repository` as the project key when `SONAR_PROJECT_KEY` is unset.
- Deploy configuration (secrets and variables) is listed in
  `docs/production-readiness.md` and `terraform/README.md`.
- No personal access tokens are stored. Deployments use GitHub OIDC.

## Branch model

- `main` is the protected, deployable branch.
- `backup` is a snapshot branch used to publish work without touching `main`.
  Pushes to `backup` run `ci.yml` and `security.yml`, never `deploy.yml`.
- Protect `main` with: required pull request, required status checks (`ci` and
  `security`), no force pushes, and linear history.
- Dependabot configuration is only read from the default branch. It starts
  working after `backup` is merged (or cherry-picked) into `main`.

## When a scanner fails

1. Confirm the finding is real and reachable; scanners report transitive and
   test-only issues too.
2. Prefer the upstream fix (dependency bump, configuration change).
3. If it is a false positive, add the narrowest ignore to the scanner config
   (`.gitleaks.toml`, Trivy `--ignorefile`) with a comment and an expiry date.
4. Never add `continue-on-error` to a security job to make a release pass.
