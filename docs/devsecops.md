# DevSecOps pipeline

Every application repository runs three GitHub Actions workflows:

| Workflow | Trigger | Purpose |
|---|---|---|
| `ci.yml` | every push and pull request | build and test (`mvn verify`, `npm lint/build`) |
| `security.yml` | push to `main`/`backup`, every pull request, weekly | secrets, infrastructure/config scanning, CodeQL, dependency review |
| `deploy.yml` | push to `main`, manual dispatch | build, scan and deploy the image to ECS |

`infrastructure-service` additionally has `terraform.yml` (format, validate,
plan, gated apply).

## Security gates

| Job | Tool | Blocks on |
|---|---|---|
| `secrets` | gitleaks CLI (full history) | any detected credential |
| `dependencies` | Trivy `fs` (secret + misconfig) | CRITICAL secret or misconfiguration |
| `dependencies` | Trivy `config` on `terraform/` | CRITICAL misconfiguration |
| `codeql` | GitHub CodeQL, `security-extended` | results uploaded as code-scanning alerts |
| `dependency-review` | GitHub dependency review (pull requests) | HIGH or CRITICAL new dependency |
| `npm-audit` (frontend) | `npm audit --omit=dev` | HIGH or CRITICAL production dependency |
| `Scan image` (deploy) | Trivy image | CRITICAL unfixed vulnerability in the released image |

Notes:

- **Maven POMs are excluded from Trivy `fs`.** Trivy resolves parent POMs over
  the network and Maven Central rate-limits shared CI IPs (HTTP 429), which
  fails the job even when the tree is clean. Java dependency risk is covered by
  `dependency-review` on pull requests, Dependabot alerts, and the Trivy image
  scan before every deploy.
- **CodeQL needs a public repository or GitHub Advanced Security.** These
  repositories are public, so it runs without extra licensing.
- **gitleaks runs as the CLI container**, not `gitleaks-action`, because the
  action requires a paid licence for organisation-owned repositories.
- Only CRITICAL findings fail CI today. Lower the `severity` in
  `security.yml` once the backlog is clean; do not silence a scanner globally.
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

# Backend tests
mvn -B -ntp verify

# Frontend
npm ci --no-audit --no-fund
npm audit --omit=dev --audit-level=high
npm run lint
npm run build
```

## Repository settings the workflows expect

- Actions default token permissions: **read-only**. Each workflow requests what
  it needs (`security-events: write` for CodeQL, `id-token: write` for OIDC).
- `production` environment on every repository, with required reviewers, is
  used by `deploy.yml` and the Terraform apply job.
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
