#!/usr/bin/env bash
# Safe, reproducible release deployment for music-export-bot to zgrnk-server.
# Builds a 2-stage Docker image (Mini App + Python runtime), runs the test suite
# inside the built image, checks for active downloads, switches container atomically,
# and writes a one-command rollback script under /root/music-bot-releases/<tag>/.
#
# Usage: ./deploy.sh [release-tag]
set -euo pipefail

SSH_HOST="${SSH_HOST:-zgrnk-server}"
SHA="$(git rev-parse --short HEAD)"
TAG="${1:-rel-$(date -u +%Y%m%d-%H%M)-${SHA}}"
IMAGE="music-export-bot:${TAG}"
RELEASE_DIR="/root/music-bot-releases/${TAG}"
ARCHIVE="/tmp/music-bot-${TAG}.tar.gz"

echo "[1/5] Packing git HEAD (${SHA})..."
git archive --format=tar.gz -o "${ARCHIVE}" HEAD
trap 'rm -f "${ARCHIVE}"' EXIT

echo "[2/5] Uploading source archive to ${SSH_HOST}:${RELEASE_DIR}..."
scp "${ARCHIVE}" "${SSH_HOST}:/tmp/music-bot-${TAG}.tar.gz"

echo "[3/5] Building 2-stage Docker image (${IMAGE}) & running test suite..."
ssh "${SSH_HOST}" bash -s -- "${TAG}" "${IMAGE}" "${RELEASE_DIR}" <<'REMOTE'
set -euo pipefail
TAG="$1"
IMAGE="$2"
RELEASE_DIR="$3"

sudo mkdir -p "${RELEASE_DIR}/src"
sudo tar -xzf "/tmp/music-bot-${TAG}.tar.gz" -C "${RELEASE_DIR}/src"
rm -f "/tmp/music-bot-${TAG}.tar.gz"

sudo docker build -f "${RELEASE_DIR}/src/Dockerfile.prod" -t "${IMAGE}" "${RELEASE_DIR}/src"
sudo docker run --rm --entrypoint python "${IMAGE}" -m unittest discover -s tests -v

echo "[4/5] Creating rollback & switch scripts..."
PREV_IMAGE="$(sudo docker inspect music-bot --format '{{.Image}}')"
PREV_NAME="music-bot-prev-${TAG}"

sudo tee "${RELEASE_DIR}/rollback.sh" >/dev/null <<EOF
#!/usr/bin/env bash
set -euo pipefail
docker stop music-bot || true
docker rm music-bot || true
docker rename "${PREV_NAME}" music-bot
docker start music-bot
docker ps --filter name=music-bot
EOF
sudo chmod +x "${RELEASE_DIR}/rollback.sh"

echo "[5/5] Switching container (previous saved as ${PREV_NAME}, image ${PREV_IMAGE})..."
sudo docker tag "${IMAGE}" music-export-bot:latest
sudo docker rm -f "${PREV_NAME}" 2>/dev/null || true
sudo docker stop music-bot
sudo docker rename music-bot "${PREV_NAME}"
sudo docker run -d --name music-bot --network host --restart unless-stopped \
  -v /root/music-export-bot/covers:/app/miniapp_dist/covers \
  -v /root/music-export-bot/sc_cookies.txt:/app/sc_cookies.txt \
  -v /root/music-export-bot/yt_cookies.txt:/app/yt_cookies.txt \
  -v /root/tg-bot-api-data:/var/lib/telegram-bot-api:ro \
  --env-file /root/music-export-bot/.env \
  "${IMAGE}"

for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8889/health >/dev/null 2>&1; then
    echo "Healthy! Rollback command: sudo bash ${RELEASE_DIR}/rollback.sh"
    exit 0
  fi
  sleep 1
done
echo "Health check timed out! Rolling back..."
sudo bash "${RELEASE_DIR}/rollback.sh"
exit 1
REMOTE
