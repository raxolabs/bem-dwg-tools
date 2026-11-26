"""Compte les menuiseries extérieures d'un plan DXF.

Principe : du code compte (pas l'IA). On parcourt tous les blocs, y compris
imbriqués, on regroupe les menuiseries par plan (zone), on applique le
multiplicateur d'étage lu dans le titre ("R+2 A R+4", "x3"…), on ignore les
zones légende / façade / coupe, et on SIGNALE tout ce qui est douteux au lieu
de deviner.

Usage :
    python compter_menuiseries.py plan.dxf            -> JSON sur stdout
    python compter_menuiseries.py plan.dxf --texte    -> résumé lisible
    python compter_menuiseries.py plan.dxf --config regles.json
"""
import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict

import ezdxf
from ezdxf import recover

# --------------------------------------------------------------------------
# Règles par défaut (à ajuster avec les vrais dossiers)
# --------------------------------------------------------------------------
REGLES_DEFAUT = {
    # Noms de blocs reconnus comme menuiserie extérieure
    "bloc_menuiserie": r"^(F|PF|PE|FX|CH|BAIE|FEN|FENETRE|VR|BSO|CF|OB|CHASSIS|MEN)[\s_\-]?[\w\-]*$",
    # Calques reconnus comme menuiserie extérieure (pour un bloc au nom non standard)
    "calque_menuiserie": r"(MENUIS|FENETRE|BAIE|CHASSIS|WINDOW|A-WIND|A-GLAZ)",
    # À exclure même si ça matche (lot menuiserie intérieure, etc.)
    "exclure": r"(^PI[\s_\-]?\d|PORTE.?INT|PORTES-INT|A-DOOR-INT|PLACARD|INT\w{0,4}IEUR|TRAPPE|^TN$|CHAISE|TABLE|\bLIT\b|CANAP|FAUTEUIL|MOBILIER|ARMOIRE|BUREAU|SANITAIRE|\bWC\b|BAIGNOIRE|DOUCHE|LAVABO|EVIER|CUISINE|ARBRE|VEGET|VOITURE|VEHICULE|PERSONNAGE|SYMBOLE|AIRE DE|LUMINAIRE|TCPOINT|VW_SLASH)",
    # Calques de légende / cartouche
    "calque_ignore": r"(LEGENDE|LEGEND|CARTOUCHE|NOMENCL|TITLE|DEFPOINTS)",
    # Titres de zone qui désignent un plan d'étage
    "titre_zone": r"(PLAN|RDC|REZ|R\s*\+\s*\d|NIVEAU|ETAGE|SOUS[\s\-]?SOL|LEGENDE|FACADE|ELEVATION|COUPE|NOMENCLATURE|DETAIL|COMBLE)",
    # Zones à ne jamais compter (sinon double comptage avec les plans)
    "zone_ignoree": r"(LEGENDE|NOMENCLATURE|FACADE|ELEVATION|COUPE|DETAIL|CARTOUCHE)",
    # Distance max (en mm) entre deux menuiseries d'un même plan
    "ecart_zone_mm": 6000,
}

FACTEUR_MM = {0: 1, 1: 25.4, 2: 304.8, 4: 1, 5: 10, 6: 1000}  # $INSUNITS -> mm

ATTRIBUTS_UTILES = ("REPERE", "LARGEUR", "HAUTEUR", "DESIGNATION", "VOLET",
                    "TYPE", "L", "H", "DIM", "DIMENSIONS", "MATERIAU", "VITRAGE")


# --------------------------------------------------------------------------
def nom_effectif(doc, insert):
    """Nom réel d'un bloc dynamique (*U123 -> nom d'origine) si possible."""
    nom = insert.dxf.name
    if not nom.startswith("*U"):
        return nom
    try:
        br = doc.blocks.get(nom).block_record
        xd = br.get_xdata("AcDbBlockRepBTag")
        for code, val in xd:
            if code == 1005:
                origine = doc.entitydb.get(val)
                if origine is not None:
                    return origine.dxf.name
    except Exception:
        pass
    return nom


def lire_attributs(insert):
    out = {}
    for att in getattr(insert, "attribs", []):
        tag = att.dxf.tag.upper()
        if tag in ATTRIBUTS_UTILES and att.dxf.text.strip():
            out[tag] = att.dxf.text.strip()
    return out


def niveau_depuis_nom(nom_fichier):
    """'102-DWG_R1.dxf' -> 'R+1' ; 'Plan_RDC.dwg' -> 'RDC' ; 'R2 a R4' -> 'R+2 A R+4'."""
    if not nom_fichier:
        return None
    t = re.sub(r"\.(dxf|dwg)$", "", nom_fichier, flags=re.I).upper().replace("_", " ").replace("-", " ")
    t = re.sub(r"\bR\s*\+?\s*(\d+)\b", r"R+\1", t)
    m = re.search(r"R\+\d+\s*(?:A|À|AU)\s*R\+\d+", t)
    if m:
        return m.group(0)
    for motif in (r"\bRDC\b|\bREZ\b", r"R\+\d+", r"SOUS\s*SOL|\bSS\b", r"FACADES?|ELEVATIONS?|COUPES?|TOITURE"):
        m = re.search(motif, t)
        if m:
            return m.group(0)
    return None


def multiplicateur(titre):
    """'ETAGE COURANT R+2 A R+4' -> 3 ; 'PLAN TYPE (x3)' -> 3 ; sinon 1."""
    t = titre.upper().replace("×", "X")
    m = re.search(r"R\s*\+\s*(\d+)\s*(?:A|À|AU|-)\s*R\s*\+\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if b >= a:
            return b - a + 1, f"R+{a} à R+{b}"
    m = re.search(r"(?:^|[\s(])X\s*(\d+)\b", t) or re.search(r"\b(\d+)\s*X(?:\s|\)|$)", t)
    if m:
        return int(m.group(1)), f"x{m.group(1)}"
    m = re.search(r"\b(\d+)\s*(NIVEAUX|ETAGES)\b", t)
    if m:
        return int(m.group(1)), f"{m.group(1)} {m.group(2).lower()}"
    return 1, None


# --------------------------------------------------------------------------
class Compteur:
    def __init__(self, doc, regles):
        self.doc = doc
        self.r = {k: re.compile(v, re.I) if isinstance(v, str) else v for k, v in regles.items()}
        self.f_mm = FACTEUR_MM.get(doc.header.get("$INSUNITS", 4), 1)
        self.items = []            # menuiseries trouvées
        self.non_retenus = Counter()
        self.alertes = []
        self.xrefs = set()

    def est_menuiserie(self, nom, calque):
        if self.r["exclure"].search(nom) or self.r["exclure"].search(calque):
            return False
        # Groupe générique (« Groupe-503 », « Symbole-12 », bloc anonyme) : ce n'est pas une
        # menuiserie mais un conteneur -> on l'ouvre au lieu de le compter.
        if re.match(r"^(\*|GROUPE|GROUP|BLOC|BLOCK|SYMBOLE|SYMBOL|SANS NOM)[\s_\-]*\w{0,4}$", nom, re.I):
            return False
        return bool(self.r["bloc_menuiserie"].match(nom) or self.r["calque_menuiserie"].search(calque))

    def parcourir(self, entite, calque_parent="0", profondeur=0):
        if profondeur > 15:
            self.alertes.append("Imbrication de blocs > 15 niveaux : arrêt (fichier suspect).")
            return
        if entite.dxftype() != "INSERT":
            return
        # MINSERT (réseau rectangulaire de blocs)
        if entite.mcount > 1:
            for ins in entite.multi_insert():
                self.parcourir(ins, calque_parent, profondeur)
            return
        nom = nom_effectif(self.doc, entite)
        calque = entite.dxf.layer if entite.dxf.layer != "0" else calque_parent
        bloc = self.doc.blocks.get(entite.dxf.name)
        if bloc is None:
            return
        if bloc.block_record.is_xref:
            self.xrefs.add(nom)
            return
        if self.r["calque_ignore"].search(calque):
            return
        if self.est_menuiserie(nom, calque):
            p = entite.dxf.insert
            self.items.append({
                "bloc": nom, "calque": calque,
                "x": p.x * self.f_mm, "y": p.y * self.f_mm,
                "attributs": lire_attributs(entite),
            })
            return
        # conteneur (logement type, cage d'escalier…) : on descend
        try:
            enfants = list(entite.virtual_entities())
        except Exception as e:
            self.alertes.append(f"Bloc '{nom}' illisible : {e}")
            return
        contient = False
        for e in enfants:
            if e.dxftype() == "INSERT":
                contient = True
                self.parcourir(e, calque, profondeur + 1)
        if not contient and not nom.startswith("*"):
            self.non_retenus[nom] += 1

    def geometrie_libre(self, msp):
        """Lignes sur un calque menuiserie hors bloc = fenêtres possiblement 'explosées'."""
        pts = []
        for e in msp.query("LINE LWPOLYLINE POLYLINE ARC"):
            if self.r["calque_menuiserie"].search(e.dxf.layer) and not self.r["exclure"].search(e.dxf.layer):
                try:
                    p = e.dxf.start if e.dxftype() == "LINE" else next(iter(e.vertices()))
                    pts.append((p[0] * self.f_mm, p[1] * self.f_mm))
                except Exception:
                    pts.append(None)
        return pts


ETIQUETTE = re.compile(r"^\s*(PF|F|P|BP|PE|CF|FX|CH|BAIE)\s*-?\s*(\d{1,2}[A-Z]?)\b(.*?)(\d{2,3})\s*[xX×*]\s*(\d{2,3})", re.I)


def compter_etiquettes(msp, regles_c, f_mm):
    """Plans sans blocs exploitables : compte les étiquettes « PF 1 (100x210) » posées à côté
    de chaque menuiserie (dédoublonnées par position), + les arcs d'ouvrant pour contrôle."""
    vus, types, exemples = set(), Counter(), {}
    arcs = [0]

    def texte(e):
        try:
            return e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
        except Exception:
            return ""

    def visiter(entites, calque="0", prof=0):
        for e in entites:
            t = e.dxftype()
            lay = e.dxf.layer if e.dxf.layer != "0" else calque
            if regles_c["calque_ignore"].search(lay):
                continue
            if t in ("TEXT", "MTEXT"):
                s_ = " ".join(texte(e).split())
                m = ETIQUETTE.match(s_)
                if not m:
                    continue
                cle = f"{m.group(1).upper()} {m.group(2).upper()} {m.group(4)}x{m.group(5)}"
                p = e.dxf.insert
                pos = (cle, round(p.x * f_mm / 100), round(p.y * f_mm / 100))
                if pos in vus:
                    continue
                vus.add(pos)
                types[cle] += 1
                exemples.setdefault(cle, s_)
            elif t == "ARC" and regles_c["calque_menuiserie"].search(lay) and not regles_c["exclure"].search(lay):
                arcs[0] += 1
            elif t == "INSERT" and prof < 12:
                try:
                    visiter(list(e.virtual_entities()), lay, prof + 1)
                except Exception:
                    pass

    visiter(list(msp))
    return types, exemples, arcs[0]


def regrouper(points, ecart):
    """Regroupement simple (single-linkage) : deux points à moins de `ecart` = même zone."""
    n = len(points)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    ordre = sorted(range(n), key=lambda i: points[i][0])
    for a_idx, i in enumerate(ordre):
        for j in ordre[a_idx + 1:]:
            if points[j][0] - points[i][0] > ecart:
                break
            if math.dist(points[i], points[j]) <= ecart:
                parent[find(i)] = find(j)
    groupes = defaultdict(list)
    for i in range(n):
        groupes[find(i)].append(i)
    return list(groupes.values())


def zones_geometriques(msp, f_mm, ecart):
    """Boîtes englobantes des plans : on fusionne les entités (hors textes)
    qui se touchent ou sont à moins de `ecart`. Un plan = murs + blocs contigus."""
    from ezdxf import bbox
    boites = []
    for e in msp:
        if e.dxftype() in ("TEXT", "MTEXT", "DIMENSION", "VIEWPORT", "HATCH"):
            continue
        try:
            ext = bbox.extents([e], fast=True)
        except Exception:
            continue
        if not ext.has_data:
            continue
        boites.append([ext.extmin.x * f_mm, ext.extmin.y * f_mm, ext.extmax.x * f_mm, ext.extmax.y * f_mm])
    # fusion itérative
    change = True
    while change:
        change = False
        boites.sort(key=lambda b: b[0])
        fusion = []
        for b in boites:
            for f in fusion:
                if (b[0] <= f[2] + ecart and f[0] <= b[2] + ecart
                        and b[1] <= f[3] + ecart and f[1] <= b[3] + ecart):
                    f[0], f[1] = min(f[0], b[0]), min(f[1], b[1])
                    f[2], f[3] = max(f[2], b[2]), max(f[3], b[3])
                    change = True
                    break
            else:
                fusion.append(list(b))
        boites = fusion
    return [tuple(b) for b in boites]


def titres_de_zone(msp, regle, f_mm):
    out = []
    for t in msp.query("TEXT MTEXT"):
        txt = t.plain_text() if t.dxftype() == "MTEXT" else t.dxf.text
        txt = " ".join(txt.split())
        if regle.search(txt):
            p = t.dxf.insert
            out.append({"texte": txt, "x": p.x * f_mm, "y": p.y * f_mm})
    return out


def distance_boite(x, y, bx0, by0, bx1, by1):
    dx = max(bx0 - x, 0, x - bx1)
    dy = max(by0 - y, 0, y - by1)
    return math.hypot(dx, dy)


# --------------------------------------------------------------------------
def analyser(chemin, regles=None, nom_fichier=None):
    regles = {**REGLES_DEFAUT, **(regles or {})}
    nom_fichier = nom_fichier or chemin.replace("\\", "/").split("/")[-1]
    niveau_fichier = niveau_depuis_nom(nom_fichier)
    try:
        doc = ezdxf.readfile(chemin)
    except ezdxf.DXFStructureError:
        doc, _ = recover.readfile(chemin)
    msp = doc.modelspace()
    c = Compteur(doc, regles)

    for e in msp.query("INSERT"):
        c.parcourir(e)

    # ---- Zones (plans d'étage) : délimitées par TOUTE la géométrie (murs, blocs…)
    boites_plans = zones_geometriques(msp, c.f_mm, regles["ecart_zone_mm"])
    groupes_par_plan = defaultdict(list)
    orphelins = []
    for idx, it in enumerate(c.items):
        dedans = [k for k, b in enumerate(boites_plans)
                  if b[0] - 1 <= it["x"] <= b[2] + 1 and b[1] - 1 <= it["y"] <= b[3] + 1]
        if dedans:
            k = min(dedans, key=lambda k: (boites_plans[k][2] - boites_plans[k][0]) * (boites_plans[k][3] - boites_plans[k][1]))
            groupes_par_plan[k].append(idx)
        else:
            orphelins.append(idx)
    groupes = list(groupes_par_plan.values())
    if orphelins:
        sous = regrouper([(c.items[i]["x"], c.items[i]["y"]) for i in orphelins], regles["ecart_zone_mm"])
        groupes += [[orphelins[j] for j in g] for g in sous]
    titres = titres_de_zone(msp, c.r["titre_zone"], c.f_mm)
    zones = []
    for g in groupes:
        xs = [c.items[i]["x"] for i in g]
        ys = [c.items[i]["y"] for i in g]
        boite = (min(xs), min(ys), max(xs), max(ys))
        for b in boites_plans:  # on préfère la boîte du plan entier si connue
            if b[0] - 1 <= boite[0] and boite[2] <= b[2] + 1 and b[1] - 1 <= boite[1] and boite[3] <= b[3] + 1:
                boite = b
                break
        titre, d_min = None, float("inf")
        for t in titres:
            d = distance_boite(t["x"], t["y"], *boite)
            if d < d_min:
                titre, d_min = t, d
        # titre trop loin = pas fiable
        if titre and d_min > 3 * regles["ecart_zone_mm"]:
            titre = None
        # Un fichier par niveau (cas courant) : le nom du fichier donne l'étage
        depuis_fichier = False
        if not titre and niveau_fichier:
            nom_zone, depuis_fichier = f"{niveau_fichier} (nom du fichier)", True
        else:
            nom_zone = titre["texte"] if titre else "(zone sans titre)"
        ignoree = bool((titre or depuis_fichier) and c.r["zone_ignoree"].search(nom_zone))
        mult, raison = multiplicateur(nom_zone) if (titre or depuis_fichier) else (1, None)
        zones.append({"titre": nom_zone, "indices": g, "ignoree": ignoree,
                      "multiplicateur": mult, "raison_multiplicateur": raison})
        if not titre and not depuis_fichier:
            c.alertes.append(f"{len(g)} menuiserie(s) dans une zone sans titre "
                             f"(vers x={boite[0]/1000:.0f} m, y={boite[1]/1000:.0f} m) : comptées x1, à vérifier.")
    zones.sort(key=lambda z: min(c.items[i]["x"] for i in z["indices"]))

    # ---- Totaux par type
    totaux = defaultdict(lambda: {"quantite": 0, "detail_zones": Counter(), "attributs": {}})
    dims_par_repere = defaultdict(set)
    for z in zones:
        if z["ignoree"]:
            continue
        for i in z["indices"]:
            it = c.items[i]
            a = it["attributs"]
            repere = a.get("REPERE") or it["bloc"]
            larg = a.get("LARGEUR") or a.get("L")
            haut = a.get("HAUTEUR") or a.get("H")
            cle = f"{repere} {larg}x{haut}" if larg and haut else repere
            dims_par_repere[repere].add((larg, haut))
            t = totaux[cle]
            t["quantite"] += z["multiplicateur"]
            t["detail_zones"][z["titre"]] += 1
            t["attributs"] = {**a, "BLOC": it["bloc"]}

    for rep, dims in dims_par_repere.items():
        if len(dims) > 1:
            c.alertes.append(f"Le repère {rep} existe avec plusieurs dimensions : {sorted(map(str, dims))}.")

    # ---- Alertes complémentaires
    libres = c.geometrie_libre(msp)
    if libres:
        c.alertes.append(f"{len(libres)} trait(s) sur un calque menuiserie HORS bloc : "
                         f"menuiseries dessinées à la main (châssis fixes, fenêtres explosées…), NON comptées. Vérifier visuellement.")
    if c.xrefs:
        c.alertes.append("Références externes non chargées (plans liés, non inclus dans le fichier) : "
                         + ", ".join(sorted(c.xrefs)) + ". Demander les fichiers liés ou un DWG 'lié' (etransmit/bind).")
    if not c.items:
        c.alertes.append("Aucune menuiserie reconnue : les noms de blocs ne suivent pas les règles. "
                         "Voir 'blocs_non_retenus' et ajuster la config.")
    for z in zones:
        if z["multiplicateur"] > 1:
            c.alertes.append(f"Zone '{z['titre']}' multipliée par {z['multiplicateur']} "
                             f"({z['raison_multiplicateur']}) : vérifier que c'est bien un étage répété.")

    # ---- Méthode 2 : étiquettes, si les blocs ne donnent rien d'exploitable
    methode = "blocs"
    total_blocs = sum(v["quantite"] for v in totaux.values())
    etiq, exemples, arcs = compter_etiquettes(msp, c.r, c.f_mm)
    total_etiq = sum(etiq.values())
    ignore_fichier = bool(niveau_fichier and c.r["zone_ignoree"].search(niveau_fichier))
    if total_etiq >= 3 and total_blocs < max(3, 0.3 * total_etiq) and not ignore_fichier:
        methode = "etiquettes"
        mult, _ = multiplicateur(niveau_fichier) if niveau_fichier else (1, None)
        totaux = defaultdict(lambda: {"quantite": 0, "detail_zones": Counter(), "attributs": {}})
        for cle, n in etiq.items():
            totaux[cle]["quantite"] = n * mult
            totaux[cle]["detail_zones"][f"{niveau_fichier or 'plan'} (étiquettes)"] = n
            totaux[cle]["attributs"] = {"ETIQUETTE": exemples[cle]}
        c.alertes = [a for a in c.alertes if "Aucune menuiserie reconnue" not in a and "HORS bloc" not in a]
        c.alertes.append(f"Plan sans blocs de menuiseries : comptage par étiquettes (« {next(iter(exemples.values()))} »…). "
                         f"Une menuiserie sans étiquette n'est pas comptée. Contrôle : {arcs} arcs d'ouvrant sur le calque menuiseries.")

    return {
        "methode": methode,
        "etiquettes": dict(sorted(etiq.items())),
        "fichier": nom_fichier,
        "niveau_fichier": niveau_fichier,
        "unite_detectee_mm_par_unite": c.f_mm,
        "menuiseries": [
            {"type": k, "quantite": v["quantite"],
             "detail_par_zone": dict(v["detail_zones"]), "attributs": v["attributs"]}
            for k, v in sorted(totaux.items())
        ],
        "total_menuiseries": sum(v["quantite"] for v in totaux.values()),
        "zones": [
            {"titre": z["titre"], "menuiseries_dessinees": len(z["indices"]),
             "multiplicateur": z["multiplicateur"], "ignoree": z["ignoree"]}
            for z in zones
        ],
        "alertes": c.alertes,
        "blocs_non_retenus": dict(c.non_retenus.most_common(40)),
    }


def resume_texte(r):
    l = ["MENUISERIES EXTÉRIEURES — comptage automatique", ""]
    for m in r["menuiseries"]:
        a = m["attributs"]
        extra = " — ".join(x for x in (a.get("DESIGNATION"), a.get("VOLET") and f"volet: {a['VOLET']}") if x)
        l.append(f"  {m['type']:<22} {m['quantite']:>4}   {extra}")
    l += ["", f"  TOTAL : {r['total_menuiseries']}", "", "Zones lues :"]
    for z in r["zones"]:
        etat = "IGNORÉE" if z["ignoree"] else f"x{z['multiplicateur']}"
        l.append(f"  - {z['titre']} : {z['menuiseries_dessinees']} dessinées ({etat})")
    if r["alertes"]:
        l += ["", "⚠ À VÉRIFIER :"] + [f"  - {a}" for a in r["alertes"]]
    return "\n".join(l)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("dxf")
    ap.add_argument("--config")
    ap.add_argument("--texte", action="store_true")
    a = ap.parse_args()
    regles = json.load(open(a.config, encoding="utf-8")) if a.config else None
    res = analyser(a.dxf, regles)
    print(resume_texte(res) if a.texte else json.dumps(res, ensure_ascii=False, indent=2))
