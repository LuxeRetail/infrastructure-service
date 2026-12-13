#!/bin/bash
# First-boot provisioning for the single-host LuxeRetail deployment.
#
# Terraform substitutes @ORG@, @BRANCH@, @DOMAIN@ and @ACME_EMAIL@ before the
# script is handed to cloud-init. The script is idempotent enough to re-run:
# repositories are reset to the branch, .env and tokens are only written when
# absent. Re-run it over SSM after changing the branch or the Terraform inputs.
#
# Everything is logged to /var/log/luxeretail-bootstrap.log.
set -euxo pipefail
exec > >(tee -a /var/log/luxeretail-bootstrap.log) 2>&1

ORG="@ORG@"
BRANCH="@BRANCH@"
DOMAIN="@DOMAIN@"
ACME_EMAIL="@ACME_EMAIL@"
ROOT=/opt/luxeretail
PROJECT=luxeretail

echo "Bootstrapping LuxeRetail from ${ORG}/${BRANCH}"

###############################################################################
# Host packages and Docker
###############################################################################
dnf install -y docker git jq openssl
systemctl enable --now docker
usermod -aG docker ec2-user || true

# Cap container logs so a chatty service cannot fill the root volume.
if [ ! -f /etc/docker/daemon.json ]; then
  cat >/etc/docker/daemon.json <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "20m", "max-file": "3" }
}
EOF
  systemctl restart docker
fi

if ! docker compose version >/dev/null 2>&1; then
  mkdir -p /usr/local/lib/docker/cli-plugins
  curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-$(uname -m)" \
    -o /usr/local/lib/docker/cli-plugins/docker-compose
  chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
fi

# Compose v5 delegates `build` to buildx and needs >= 0.17; the AL2023 docker
# package still ships 0.12, which fails with "compose build requires buildx".
buildx_ok() {
  local v
  v=$(docker buildx version 2>/dev/null | awk '{print $2}' | sed 's/^v//')
  [ -n "$v" ] && [ "$(printf '%s\n%s\n' "0.17.0" "$v" | sort -V | head -1)" = "0.17.0" ]
}
if ! buildx_ok; then
  case "$(uname -m)" in
    aarch64|arm64) buildx_arch=arm64 ;;
    *)             buildx_arch=amd64 ;;
  esac
  mkdir -p /usr/local/lib/docker/cli-plugins
  buildx_url=$(curl -fsSL https://api.github.com/repos/docker/buildx/releases/latest \
    | jq -r --arg name "linux-${buildx_arch}" \
        '.assets[] | select(.name | endswith($name)) | .browser_download_url' | head -1)
  curl -fsSL "$buildx_url" -o /usr/local/lib/docker/cli-plugins/docker-buildx
  chmod +x /usr/local/lib/docker/cli-plugins/docker-buildx
  docker buildx version
fi

###############################################################################
# Source checkout
###############################################################################
mkdir -p "$ROOT"
for repo in api-gateway user-service product-service inventory-service order-service notification-service frontend infrastructure-service; do
  if [ -d "$ROOT/$repo/.git" ]; then
    git -C "$ROOT/$repo" fetch --depth 1 origin "$BRANCH"
    git -C "$ROOT/$repo" reset --hard "origin/$BRANCH"
  else
    git clone --depth 1 --branch "$BRANCH" "https://github.com/${ORG}/${repo}.git" "$ROOT/$repo"
  fi
done

###############################################################################
# Secrets and runtime configuration (generated once, kept across reruns)
###############################################################################
if [ ! -f "$ROOT/.env" ]; then
  cat >"$ROOT/.env" <<EOF
POSTGRES_USER=luxeretail
POSTGRES_PASSWORD=$(openssl rand -hex 16)
LOCAL_JWT_SECRET=$(openssl rand -hex 32)
LOCAL_JWT_TTL_SECONDS=31536000
AUTH_MODE=local
CATEGORY_TABLE_NAME=categories
INVENTORY_MODE=http
INVENTORY_BASE_URL=http://inventory-service:8083
INVENTORY_SIGNING_ENABLED=false
INVENTORY_DEFAULT_LOCATION=CMB-01
NOTIFICATION_CONSUMER_ENABLED=true
EOF
  chmod 600 "$ROOT/.env"
fi

# Caddy config: automatic HTTPS for a real hostname, plain HTTP on the EIP otherwise.
if [ -n "$DOMAIN" ]; then
  {
    if [ -n "$ACME_EMAIL" ]; then
      echo "{"
      echo "  email $ACME_EMAIL"
      echo "}"
    fi
    echo "$DOMAIN {"
    echo "  encode zstd gzip"
    echo "  reverse_proxy 127.0.0.1:3000"
    echo "}"
  } >"$ROOT/Caddyfile"
else
  cat >"$ROOT/Caddyfile" <<'EOF'
:80 {
  encode zstd gzip
  reverse_proxy 127.0.0.1:3000
}
EOF
fi

cd "$ROOT/infrastructure-service"

compose() {
  local args=(-f compose.yaml -f deploy/ec2/compose.prod.yaml --env-file "$ROOT/.env")
  if [ -f "$ROOT/tokens.env" ]; then
    args+=(--env-file "$ROOT/tokens.env")
  fi
  docker compose "${args[@]}" "$@"
}

###############################################################################
# Build images one service at a time. Parallel Maven builds can exhaust memory
# on an 8 GiB instance.
###############################################################################
export COMPOSE_BAKE=false
for svc in user-service product-service product-migrations inventory-service order-service notification-service api-gateway frontend; do
  compose build "$svc"
done

###############################################################################
# Phase 1: data stores and the identity service
###############################################################################
compose up -d --wait postgres user-db product-db inventory-db notification-db elasticmq
compose run --rm --no-deps product-migrations up
compose up -d --no-build --no-deps user-service

for i in $(seq 1 90); do
  if docker run --rm --network "${PROJECT}_default" curlimages/curl:latest \
      -fsS http://user-service:8081/actuator/health >/dev/null 2>&1; then
    echo "user-service is healthy"
    break
  fi
  if [ "$i" -eq 90 ]; then echo "user-service failed to become healthy"; exit 1; fi
  sleep 4
done

###############################################################################
# Phase 2: mint long-lived internal service identities and start the rest
###############################################################################
mint_token() {
  docker run --rm --network "${PROJECT}_default" curlimages/curl:latest -fsS \
    -H 'Content-Type: application/json' \
    -d "{\"subject\":\"$1\",\"roles\":[\"SERVICE\"]}" \
    http://user-service:8081/api/users/auth/dev-token | jq -r .accessToken
}

{
  echo "PRODUCT_USER_SERVICE_TOKEN=$(mint_token product-service)"
  echo "ORDER_USER_SERVICE_TOKEN=$(mint_token order-service)"
  echo "NOTIFICATION_USER_SERVICE_TOKEN=$(mint_token notification-service)"
} >"$ROOT/tokens.env"
chmod 600 "$ROOT/tokens.env"

compose up -d --no-build --no-deps \
  product-service inventory-service order-service notification-service api-gateway frontend

for path in /health/user-service /health/product-service /health/inventory-service /health/order-service /health/notification-service; do
  for i in $(seq 1 90); do
    body=$(curl -fsS "http://127.0.0.1:8080${path}" 2>/dev/null || true)
    if grep -q '"status":"UP"' <<<"$body"; then
      echo "UP ${path}"
      break
    fi
    if [ "$i" -eq 90 ]; then echo "timed out waiting for ${path}"; exit 1; fi
    sleep 4
  done
done

for i in $(seq 1 60); do
  body=$(curl -fsS http://127.0.0.1:3000/api/health 2>/dev/null || true)
  if grep -q '"status":"ok"' <<<"$body"; then
    echo "frontend is healthy"
    break
  fi
  if [ "$i" -eq 60 ]; then echo "frontend failed to become healthy"; exit 1; fi
  sleep 4
done

compose up -d --no-build caddy

if [ -n "$DOMAIN" ]; then
  echo "LuxeRetail is starting at https://${DOMAIN}"
else
  echo "LuxeRetail is starting on the Elastic IP (see terraform output url)"
fi
