#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
IMAGE_TAG="${1:-ptcg-arena-client:latest}"

echo "Building ${IMAGE_TAG} from ${REPO_ROOT}..."
docker build \
  -f "${SCRIPT_DIR}/docker/Dockerfile.arena-client" \
  -t "${IMAGE_TAG}" \
  "${REPO_ROOT}"
echo "Built ${IMAGE_TAG} successfully."
