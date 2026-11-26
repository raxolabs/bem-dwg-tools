"""Traitement d'un DCE complet déposé en zip.

1. Dézippe (y compris les zips imbriqués).
2. Trie par règles sur les chemins et noms de fichiers (pas d'IA, pas de token) :
   - plans d'étage de l'architecte (DWG/DXF)  -> comptage
   - documents du lot menuiseries extérieures (CCTP, DPGF, carnet) -> texte entier
   - études thermique / acoustique -> uniquement les pages avec des valeurs utiles
   - tout le reste -> ignoré (et listé, pour contrôle humain)
3. Compte les plans, extrait le texte des documents.
"""
import io
import os
import re
import tempfile
import unicodedata
import zipfile

LIMITE_DECOMPRESSE = 2 * 1024 ** 3  # 2 Go : garde-fou contre les zips piégés
PAGE_UTILE = re.compile(r"\b(Uw|Sw|Uj/?n|TLw|Rw\s*\+\s*Ctr|DnT)\b")


def normaliser(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[_\-\.\s]+", " ", s)


# ---------------------------------------------------------------- règles de tri
BET = re.compile(r"\b(bet|structure|beton arme|electric\w*|plomberie|cvc|fluides?|vrd|geotech\w*|geometre|"
                 r"courants? faibles|ascenseur|espaces verts|fournisseurs?|charpente|coffrage|ferraillage|armatures?|topo\w*|bornage|reseaux?)\b")
PLAN_HORS_ETAGE = re.compile(r"\b(coupes?|toitures?|terrasses? technique|exterieur\w*|masse|situation|"
                             r"implantation|details?|vs|vue|perspective|3d|facades?|elevations?|"
                             r"carnet|nomenclature|cadastre)\b")
NIVEAU = re.compile(r"\b(rdc|rez|r ?\+? ?\d{1,2}|niveau ?\d|etage ?\d|sous sol|ss ?\d|n ?[+-]? ?\d|comble)\b")
MEN_EXT = re.compile(r"\bmen\w*\b.*\bext\w*|\bext\w*\b.*\bmen\w*|menuiseries? exterieures?|\bmext\b")
MEN_INT = re.compile(r"\bmen\w*\b.*\bint\w*|menuiseries? interieures?")
CARNET = re.compile(r"\b(carnet|nomenclature|tableau) (des |de )?menuiseries?")
THERMIQUE = re.compile(r"\b(thermique\w*|rt ?2012|re ?2020|bbio|notice thermique)\b")
ACOUSTIQUE = re.compile(r"\bacousti\w*")
CCTP = re.compile(r"\b(cctp|cdpgf|cctc)\b")
DPGF = re.compile(r"\b(dpgf|cdpgf|dqe|bpu|decomposition du prix)\b")
COMMUN = re.compile(r"\b(cptc|cctp ?0+\b|generalites|prescriptions communes|tous corps)")


def numero_lot(chemins):
    """Numéro du lot menuiseries extérieures, lu dans le nom du CCTP/DPGF (ex. 'CCTP-03-MEN_EXT' -> '03')."""
    for c in chemins:
        n = normaliser(os.path.basename(c))
        if MEN_EXT.search(n):
            m = re.search(r"\b(?:lot|cctp|dpgf|cdpgf)\s*n?o?\s*(\d{1,2})[a-z]?\b", n) or re.search(r"\b(\d{2})\s+men", n)
            if m:
                return m.group(1).zfill(2)
    return None


def classer(chemins):
    """Retourne {chemin: (categorie, raison)} ; categories : plan, principal, annexe, ignore."""
    lot = numero_lot(chemins)
    out = {}
    for c in chemins:
        ext = os.path.splitext(c)[1].lower()
        chemin_n = normaliser(c)
        nom_n = normaliser(os.path.basename(c))
        if ext in (".dwg", ".dxf"):
            if BET.search(chemin_n):
                out[c] = ("ignore", "plan d'un BET / fournisseur")
            elif PLAN_HORS_ETAGE.search(nom_n):
                out[c] = ("ignore", "coupe / façade / toiture / extérieur / détail")
            elif NIVEAU.search(nom_n):
                out[c] = ("plan", "plan d'étage")
            else:
                out[c] = ("ignore", "plan sans niveau identifiable dans le nom")
        elif ext in (".pdf", ".xlsx"):
            lot_ok = bool(lot and re.search(rf"\b(?:lot|cctp|dpgf|cdpgf)\s*n?o?\s*0?{int(lot)}\b", nom_n))
            if MEN_INT.search(nom_n) and not MEN_EXT.search(nom_n):
                out[c] = ("ignore", "menuiseries intérieures")
            elif CARNET.search(nom_n):
                out[c] = ("principal", "carnet de menuiseries")
            elif COMMUN.search(nom_n):
                out[c] = ("ignore", "prescriptions communes tous lots")
            elif CCTP.search(nom_n) and (MEN_EXT.search(nom_n) or lot_ok):
                out[c] = ("principal", "CCTP du lot")
            elif DPGF.search(nom_n) and (MEN_EXT.search(nom_n) or lot_ok):
                out[c] = ("principal", "DPGF du lot")
            elif MEN_EXT.search(nom_n) and ext == ".xlsx":
                out[c] = ("principal", "bordereau / DPGF du lot (nom sans « DPGF »)")
            elif MEN_EXT.search(nom_n) and re.search(r"\blot\b|\bcctp\b|descriptif", chemin_n):
                out[c] = ("principal", "CCTP du lot (nom sans « CCTP »)")
            elif THERMIQUE.search(chemin_n):
                out[c] = ("annexe", "étude thermique (pages utiles seulement)")
            elif ACOUSTIQUE.search(chemin_n):
                out[c] = ("annexe", "étude acoustique (pages utiles seulement)")
            else:
                out[c] = ("ignore", "hors lot / administratif / autre")
        else:
            out[c] = ("ignore", f"format {ext or 'inconnu'}")
    return out, lot


# ---------------------------------------------------------------- extraction
def extraire_zip(data, dossier, prefixe="", profondeur=0, total=None):
    total = total if total is not None else [0]
    fichiers = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            nom = info.filename
            if info.flag_bits & 0x800 == 0:  # noms non UTF-8 (zip Windows) -> cp437 -> cp850
                try:
                    nom = nom.encode("cp437").decode("cp850")
                except Exception:
                    pass
            if "__MACOSX" in nom or os.path.basename(nom).startswith("."):
                continue
            total[0] += info.file_size
            if total[0] > LIMITE_DECOMPRESSE:
                raise RuntimeError("Archive trop volumineuse une fois décompressée (> 2 Go).")
            contenu = z.read(info)
            chemin_logique = prefixe + nom
            if nom.lower().endswith(".zip") and profondeur < 3:
                fichiers += extraire_zip(contenu, dossier, chemin_logique + "/", profondeur + 1, total)
                continue
            dest = os.path.join(dossier, f"{len(os.listdir(dossier)):05d}{os.path.splitext(nom)[1].lower()}")
            with open(dest, "wb") as f:
                f.write(contenu)
            fichiers.append((chemin_logique, dest, info.date_time, info.file_size))
    return fichiers


def texte_pdf(chemin, annexe):
    import pymupdf
    doc = pymupdf.open(chemin)
    pages = []
    for i, p in enumerate(doc):
        t = p.get_text()
        if annexe and not PAGE_UTILE.search(t):
            continue
        pages.append({"page": i + 1, "text": t})
    return pages, doc.page_count


def texte_xlsx(chemin, annexe=False):
    import openpyxl
    wb = openpyxl.load_workbook(chemin, data_only=True, read_only=True)
    pages = []
    for ws in wb.worksheets:
        lignes = [" | ".join(str(v).strip() for v in row if v not in (None, ""))
                  for row in ws.iter_rows(values_only=True)]
        texte = "\n".join(l for l in lignes if l)
        if annexe:  # tableur d'étude : seulement les lignes avec des valeurs de menuiserie
            texte = "\n".join(l for l in texte.split("\n") if PAGE_UTILE.search(l))[:20000]
            if not texte:
                continue
        pages.append({"page": ws.title, "text": texte})
    return pages, len(wb.worksheets)


def traiter_dce(data, compter):
    """`compter(chemin_fichier, nom_logique)` -> résultat du comptage (dict)."""
    with tempfile.TemporaryDirectory() as d:
        fichiers = extraire_zip(data, d)
        classes, lot = classer([f[0] for f in fichiers])
        res = {"lot_detecte": lot, "comptages": [], "documents": [], "fichiers": [], "alertes": []}
        # Plans en double (même nom de fichier, ex. deux versions du même niveau) :
        # on garde le plus récent (date dans le zip), à égalité le plus gros.
        retenu = {}
        for logique, physique, date, taille in fichiers:
            if classes[logique][0] == "plan":
                cle = os.path.basename(logique).lower()
                if cle not in retenu or (date, taille) > retenu[cle][1:]:
                    retenu[cle] = (logique, date, taille)
        doublons = {}
        for logique, physique, date, taille in fichiers:
            cle = os.path.basename(logique).lower()
            if classes[logique][0] == "plan" and retenu[cle][0] != logique:
                doublons.setdefault(cle, []).append(logique)
        for cle, autres in doublons.items():
            d = retenu[cle][1]
            res["alertes"].append(f"Plan en plusieurs versions : « {retenu[cle][0]} » ({d[2]:02d}/{d[1]:02d}/{d[0]}) compté, "
                                  f"version plus ancienne ignorée : {', '.join(autres)}.")
        for logique, physique, date, taille in sorted(fichiers):
            cat, raison = classes[logique]
            nom = os.path.basename(logique)
            if cat == "plan" and retenu[nom.lower()][0] != logique:
                cat, raison = "ignore", "ancienne version d'un plan (une version plus récente est comptée)"
            entree = {"chemin": logique, "categorie": cat, "raison": raison}
            try:
                if cat == "plan":
                    r = compter(physique, nom)
                    r["chemin"] = logique
                    res["comptages"].append(r)
                elif cat in ("principal", "annexe"):
                    if physique.endswith(".xlsx"):
                        pages, n = texte_xlsx(physique, cat == "annexe")
                    else:
                        pages, n = texte_pdf(physique, cat == "annexe")
                    res["documents"].append({"nom": nom, "chemin": logique, "principal": cat == "principal",
                                             "pages": pages, "pages_total": n})
                    entree["pages_gardees"] = f"{len(pages)}/{n}"
            except Exception as e:
                entree["erreur"] = str(e)[:300]
                res["alertes"].append(f"{nom} : illisible ({str(e)[:150]})")
            res["fichiers"].append(entree)
        if not res["comptages"]:
            res["alertes"].append("Aucun plan d'étage trouvé dans le zip (DWG/DXF avec RDC, R+1… dans le nom).")
        if not any(f["categorie"] == "principal" and "CCTP" in f["raison"] for f in res["fichiers"]):
            res["alertes"].append("CCTP du lot menuiseries extérieures non trouvé dans le zip.")
        return res
