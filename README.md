# dwg-tools — B.E.M.

Petit serveur Python (Docker) appelé par le workflow n8n **« B.E.M. - Comptage menuiseries »**.
n8n ne sait pas lire les DWG : il envoie le DCE à ce service, qui renvoie le comptage.

## Ce que fait le service

| Endpoint | Rôle |
|---|---|
| `POST /dce` | Reçoit le DCE (zip, ou texte contenant un lien Dropbox / WeTransfer). Trie les pièces, compte les menuiseries des plans, extrait le texte du CCTP / DPGF / carnet et des études thermique / acoustique. |
| `POST /count` | Compte un seul plan (DWG ou DXF). `?format=xlsx` pour un tableur. |
| `POST /xlsx` | Tableur à partir d'un résultat JSON. |
| `POST /pdf?nom=` | Transforme le rapport HTML en PDF. |
| `GET /health` | Répond `ok` si le service tourne. |

## Fichiers

| Fichier | Contenu |
|---|---|
| `compter_menuiseries.py` | Lecture DXF (ezdxf) et comptage : par blocs, ou par étiquettes « PF 1 (100x210) ». Acoustique : lit les traits de couleur du dessinateur (légende « DnT,A,tr ≥ XX dB » lue sur le plan) et donne à chaque menuiserie la valeur du trait de sa façade ; jonction de deux traits = valeur la plus haute, signalée. |
| `dce.py` | Tri des pièces du DCE (plans par niveau, CCTP, DPGF, carnet, études). |
| `lien.py` | Téléchargement depuis un lien Dropbox ou WeTransfer. |
| `app.py` | Serveur HTTP et endpoints. |
| `Dockerfile` | Image : LibreDWG (conversion DWG → DXF, commit figé) + Python. |
| `deploy.sh` | Mise à jour sur le VPS. |

## Où ça tourne

- VPS Hostinger, conteneur `dwg-tools`, réseau Docker `n8n-3jn8_default`, alias `dwg-tools`, port 8080 (non exposé sur Internet).
- n8n l'appelle à l'adresse `http://dwg-tools:8080`.
- Copie du dépôt sur le VPS : `/root/bem-dwg-tools`.

## Mettre à jour

1. Les modifications sont poussées sur la branche `main` de ce dépôt.
2. Sur le VPS : `/root/bem-dwg-tools/deploy.sh`

Le script reconstruit l'image, relance le service et vérifie que n8n le voit.
Si la nouvelle version ne répond pas, il remet l'ancienne tout seul.

## Revenir à une version précédente

```bash
docker images dwg-tools          # liste des versions (étiquette = commit)
docker rm -f dwg-tools
docker run -d --name dwg-tools --restart unless-stopped \
  --network n8n-3jn8_default --network-alias dwg-tools dwg-tools:<version>
```

## Accès du VPS au dépôt

Le VPS lit le dépôt avec une **clé de déploiement en lecture seule** (`/root/.ssh/bem_dwg_tools`),
déclarée dans GitHub > Settings > Deploy keys. Elle ne permet pas d'écrire dans le dépôt.

## Transfert à un autre prestataire

Donner l'accès à ce dépôt et au dépôt de sauvegarde des workflows n8n.
Tout le code du service est ici ; aucun secret n'y est stocké (les identifiants restent dans n8n).
