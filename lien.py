"""Téléchargement d'un DCE depuis un lien de partage (Dropbox, WeTransfer).

- Dropbox : lien de partage de fichier ou de dossier ; dl=1 force le téléchargement
  (un dossier arrive en .zip). Méthode officielle et stable.
- WeTransfer : pas d'API publique de téléchargement ; on utilise celle du site
  (non documentée, peut changer sans prévenir). En cas d'échec : message clair.
"""
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request

LIMITE = 2 * 1024 ** 3  # 2 Go
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"


def _requete(url, data=None, headers=None, methode=None):
    h = {"User-Agent": UA}
    h.update(headers or {})
    return urllib.request.Request(url, data=data, headers=h, method=methode)


def extraire_lien(texte):
    m = re.search(r"https?://[^\s<>\"']+", texte or "")
    return m.group(0).rstrip(".,;)") if m else None


def url_dropbox(url):
    p = urllib.parse.urlparse(url)
    q = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    q["dl"] = ["1"]
    return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q, doseq=True)))


def url_wetransfer(url):
    """Résout we.tl/… puis demande le lien direct au site WeTransfer."""
    with urllib.request.urlopen(_requete(url), timeout=30) as r:
        finale = r.geturl()
    parties = [x for x in urllib.parse.urlparse(finale).path.split("/") if x]
    # /downloads/<id>/<hash> ou /downloads/<id>/<destinataire>/<hash>
    if "downloads" not in parties:
        raise RuntimeError("Lien WeTransfer non reconnu (le transfert a peut-être expiré).")
    i = parties.index("downloads")
    reste = parties[i + 1:]
    if len(reste) < 2:
        raise RuntimeError("Lien WeTransfer incomplet.")
    tid, hsh = reste[0], reste[-1]
    corps = {"security_hash": hsh, "intent": "entire_transfer"}
    if len(reste) == 3:
        corps["recipient_id"] = reste[1]
    req = _requete(f"https://wetransfer.com/api/v4/transfers/{tid}/download",
                   data=json.dumps(corps).encode(), methode="POST",
                   headers={"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            direct = json.loads(r.read().decode()).get("direct_link")
    except Exception as e:
        raise RuntimeError(f"WeTransfer refuse le téléchargement automatique ({e}). "
                           "Télécharger le transfert et déposer les fichiers dans le formulaire.")
    if not direct:
        raise RuntimeError("WeTransfer n'a pas donné de lien de téléchargement (transfert expiré ?).")
    return direct


def telecharger(texte):
    """Retourne (chemin_fichier_temporaire, nom). L'appelant supprime le fichier."""
    lien = extraire_lien(texte)
    if not lien:
        raise RuntimeError("Aucun lien trouvé.")
    hote = urllib.parse.urlparse(lien).netloc.lower()
    if "dropbox" in hote:
        url = url_dropbox(lien)
    elif "we.tl" in hote or "wetransfer" in hote:
        url = url_wetransfer(lien)
    else:
        raise RuntimeError(f"Lien non pris en charge ({hote}) : seuls Dropbox et WeTransfer sont acceptés.")
    fd, chemin = tempfile.mkstemp(suffix=".dl")
    total = 0
    try:
        with urllib.request.urlopen(_requete(url), timeout=120) as r, os.fdopen(fd, "wb") as f:
            nom = os.path.basename(urllib.parse.urlparse(r.geturl()).path) or "dce"
            cd = r.headers.get("Content-Disposition", "")
            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd)
            if m:
                nom = urllib.parse.unquote(m.group(1))
            while True:
                bloc = r.read(1024 * 1024)
                if not bloc:
                    break
                total += len(bloc)
                if total > LIMITE:
                    raise RuntimeError("Fichier du lien trop volumineux (> 2 Go).")
                f.write(bloc)
    except Exception:
        os.remove(chemin)
        raise
    if total == 0:
        os.remove(chemin)
        raise RuntimeError("Le lien n'a renvoyé aucun fichier (lien privé ou expiré ?).")
    return chemin, nom
