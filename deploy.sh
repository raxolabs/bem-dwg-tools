#!/bin/bash
# Met à jour dwg-tools sur le VPS à partir de GitHub.
# Usage (sur le VPS) : /root/bem-dwg-tools/deploy.sh
# Récupère la dernière version, reconstruit l'image, relance le service.
# Si le nouveau service ne répond pas, l'ancienne version est remise automatiquement.
set -e
cd "$(dirname "$0")"

echo "1/3 Récupération de la dernière version..."
git pull --ff-only
VERSION=$(git rev-parse --short HEAD)
echo "    version $VERSION : $(git log -1 --format=%s)"

echo "2/3 Construction de l'image..."
docker build -t "dwg-tools:$VERSION" -t dwg-tools:latest . 2>&1 | tail -3

echo "3/3 Redémarrage du service..."
ANCIENNE=$(docker inspect -f '{{.Config.Image}}' dwg-tools 2>/dev/null || true)
lancer() {
  docker rm -f dwg-tools >/dev/null 2>&1 || true
  docker run -d --name dwg-tools --restart unless-stopped \
    --network n8n-3jn8_default --network-alias dwg-tools "$1" >/dev/null
}
lancer "dwg-tools:$VERSION"

for i in 1 2 3 4 5 6 7 8 9 10; do
  sleep 2
  if docker exec n8n-3jn8-n8n-1 wget -qO- http://dwg-tools:8080/health >/dev/null 2>&1; then
    echo ""
    echo "OK : dwg-tools version $VERSION en service, n8n le voit."
    exit 0
  fi
done

echo "ERREUR : la nouvelle version ne répond pas."
if [ -n "$ANCIENNE" ]; then
  echo "Remise de l'ancienne version ($ANCIENNE)..."
  lancer "$ANCIENNE"
  echo "Ancienne version remise. Rien n'a changé pour les utilisateurs."
fi
docker logs --tail 20 dwg-tools 2>&1 || true
exit 1
