"""dwg-tools — service HTTP interne (même principe que pdf-tools).

  POST /dce                   (corps = zip du DCE, ou texte avec un lien Dropbox/WeTransfer)
                                                    -> tri + comptages + textes (tout en un)
  POST /count?format=dxf|dwg  (corps = un plan)     -> JSON du comptage + champ "texte"
  POST /xlsx                  (corps = Excel)       -> texte par onglet
  POST /pdf?nom=...           (corps = HTML)        -> PDF (rapport détaillé)
  GET  /health                                      -> ok
"""
import json
import os
import shutil
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from compter_menuiseries import analyser, resume_texte
from dce import traiter_dce

MAX_OCTETS = 150 * 1024 * 1024  # 150 Mo (un plan)
MAX_ZIP = 800 * 1024 * 1024    # 800 Mo (DCE complet)


def compter_fichier(chemin, nom):
    """Comptage d'un plan DWG ou DXF déjà sur disque."""
    if chemin.lower().endswith(".dwg"):
        chemin = dwg_vers_dxf(chemin, os.path.dirname(chemin))
    res = analyser(chemin, nom_fichier=nom)
    res["texte"] = resume_texte(res)
    return res


def dwg_vers_dxf(chemin_dwg, dossier):
    if not shutil.which("dwg2dxf"):
        raise RuntimeError("Conversion DWG indisponible (dwg2dxf absent) : envoyer un DXF.")
    sortie = os.path.join(dossier, os.path.basename(chemin_dwg) + ".dxf")
    p = subprocess.run(["dwg2dxf", "-y", "-o", sortie, chemin_dwg],
                       capture_output=True, text=True, timeout=300)
    if not os.path.exists(sortie):
        raise RuntimeError("Échec conversion DWG : " + (p.stderr or p.stdout)[-500:])
    return sortie


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/xlsx":
            return self.xlsx()
        if u.path == "/dce":
            return self.dce()
        if u.path == "/pdf":
            return self.pdf(parse_qs(u.query).get("nom", ["rapport"])[0])
        if u.path != "/count":
            return self._send(404, {"error": "not found"})
        q = parse_qs(u.query)
        fmt = q.get("format", ["dxf"])[0].lower()
        nom = q.get("nom", [""])[0]
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_OCTETS:
            return self._send(400, {"error": f"taille invalide ({n} octets)"})
        try:
            with tempfile.TemporaryDirectory() as d:
                chemin = os.path.join(d, "plan." + ("dwg" if fmt == "dwg" else "dxf"))
                with open(chemin, "wb") as f:
                    f.write(self.rfile.read(n))
                if fmt == "dwg":
                    chemin = dwg_vers_dxf(chemin, d)
                res = analyser(chemin, nom_fichier=nom or ("plan." + fmt))
                res["texte"] = resume_texte(res)
                self._send(200, res)
        except Exception as e:
            self._send(400, {"error": str(e)})

    def dce(self):
        """Corps = un zip (fichiers déposés) OU un petit texte contenant un lien Dropbox / WeTransfer."""
        import io
        import zipfile
        from lien import telecharger
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_ZIP:
            return self._send(400, {"error": f"envoi de taille invalide ({n // 1024 // 1024} Mo, max 800)"})
        corps = self.rfile.read(n)
        source = "fichiers"
        try:
            if not corps.startswith(b"PK") and n < 8192:
                source = "lien"
                chemin, nom = telecharger(corps.decode("utf-8", "ignore"))
                try:
                    with open(chemin, "rb") as f:
                        corps = f.read()
                finally:
                    os.remove(chemin)
                if not corps.startswith(b"PK"):  # un seul fichier (PDF, DWG…) : on l'emballe
                    buf = io.BytesIO()
                    with zipfile.ZipFile(buf, "w") as z:
                        z.writestr(nom, corps)
                    corps = buf.getvalue()
            res = traiter_dce(corps, compter_fichier)
            res["source"] = source
            self._send(200, res)
        except Exception as e:
            prefixe = "Lien" if source == "lien" else "Zip"
            self._send(400, {"error": f"{prefixe} illisible : {e}"})

    def pdf(self, nom):
        import io
        import re
        import pymupdf
        n = int(self.headers.get("Content-Length") or 0)
        try:
            html = self.rfile.read(n).decode("utf-8")
            css = ("body{font-family:sans-serif;font-size:9pt;color:#111} h1{font-size:15pt} h2{font-size:12pt;margin-top:14px}"
                   " h3{font-size:10pt} table{border-collapse:collapse;width:100%} th,td{border:1px solid #bbb;padding:3px;"
                   "vertical-align:top} th{background-color:#eee} .petit{font-size:7.5pt;color:#555} .alerte{color:#b45309}")
            buf = io.BytesIO()
            story = pymupdf.Story(html=html, user_css=css)
            w = pymupdf.DocumentWriter(buf)
            page = pymupdf.paper_rect("a4")
            zone = page + (36, 36, -36, -36)
            suite = 1
            while suite:
                dev = w.begin_page(page)
                suite, _ = story.place(zone)
                story.draw(dev)
                w.end_page()
            w.close()
            data = buf.getvalue()
            import unicodedata
            ascii_nom = unicodedata.normalize("NFKD", nom).encode("ascii", "ignore").decode()
            fichier = re.sub(r"[^A-Za-z0-9\-]+", "_", ascii_nom).strip("_")[:80] or "rapport"
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", f'attachment; filename="{fichier}.pdf"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self._send(400, {"error": f"PDF impossible : {e}"})

    def xlsx(self):
        """Excel (DPGF…) -> même format que pdf-tools /text : une 'page' par onglet."""
        import io
        import openpyxl
        n = int(self.headers.get("Content-Length") or 0)
        try:
            wb = openpyxl.load_workbook(io.BytesIO(self.rfile.read(n)), data_only=True, read_only=True)
            pages = []
            for ws in wb.worksheets:
                lignes = []
                for row in ws.iter_rows(values_only=True):
                    vals = [str(v).strip() for v in row if v not in (None, "")]
                    if vals:
                        lignes.append(" | ".join(vals))
                pages.append({"page": ws.title, "text": "\n".join(lignes)})
            self._send(200, {"page_count": len(pages), "pages": pages})
        except Exception as e:
            self._send(400, {"error": f"Excel illisible : {e}"})

    def log_message(self, *a):
        pass


ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
