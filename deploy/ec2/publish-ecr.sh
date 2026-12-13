#!/usr/bin/env bash
# Publish the images built on the single EC2 host to Amazon ECR.
#
# The Compose deployment runs images from the host's local Docker daemon, so
# they are invisible in the AWS console. This script creates one ECR repository
# per deployable service and pushes the local images twice:
#
#   :latest          - what the host is running right now
#   :git-<sha>       - the exact commit checked out in /opt/luxeretail/<service>
#
# Run it on the instance (SSM Session Manager) as root:
#
#   sudo /opt/luxeretail/infrastructure-service/deploy/ec2/publish-ecr.sh
#
# Requires the instance role to allow ECR push (see terraform-ec2/iam_ecr.tf).
set -euo pipefail

REGION="${AWS_REGION:-ap-southeast-2}"
export AWS_DEFAULT_REGION="$REGION"
ROOT="${ROOT:-/opt/luxeretail}"
SERVICES=(api-gateway user-service product-service inventory-service order-service notification-service frontend)

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
REGISTRY="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com"

echo "Registry : $REGISTRY"
echo "Root     : $ROOT"

aws ecr get-login-password --region "$REGION" \
  | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
echo "docker login OK"

for svc in "${SERVICES[@]}"; do
  repo="luxeretail-${svc}"
  if ! aws ecr describe-repositories --repository-names "$repo" >/dev/null 2>&1; then
    aws ecr create-repository --repository-name "$repo" \
      --image-scanning-configuration scanOnPush=true \
      --image-tag-mutability MUTABLE >/dev/null
    echo "created repository $repo"
  fi

  sha="$(git -C "$ROOT/$svc" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  src="luxeretail-${svc}:latest"
  docker tag "$src" "$REGISTRY/$repo:latest"
  docker tag "$src" "$REGISTRY/$repo:git-${sha}"

  echo "pushing $repo:latest + git-${sha} ..."
  docker push --quiet "$REGISTRY/$repo:latest"
  docker push --quiet "$REGISTRY/$repo:git-${sha}"
  echo "OK $REGISTRY/$repo:latest $REGISTRY/$repo:git-${sha}"
done

echo "--- ECR-tagged local images ---"
docker images --format '{{.Repository}}:{{.Tag}}' | grep "^${REGISTRY}/" | sort
