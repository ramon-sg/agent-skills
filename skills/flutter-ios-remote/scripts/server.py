"""Servidor local de flutter-ios-remote. Uso: server.py CARPETA

Entrega el catálogo de apps y recibe logs. Escucha solo en 127.0.0.1: lo expone
`tailscale serve`, que agrega quién se conecta y borra ese encabezado si viene de afuera.
Compatible con el Python 3.9 que trae Xcode.
"""
import hashlib
import html
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MOUNT = "/ios"  # Ruta pública. `tailscale serve` la quita antes de llamar aquí.
MAX_BATCH = 2_000_000  # La plantilla manda hasta 200 eventos de unos 3 KB; esto deja holgura.
MAX_DAY = 50_000_000  # Tope diario por app: un error en bucle no debe llenar el disco.
KEEP_DAYS = 14  # Alcanza para investigar una falla reciente sin acumular datos.
VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
TYPES = {".ipa": "application/octet-stream", ".plist": "text/xml"}
SLUG = r"[a-z0-9][a-z0-9-]{0,62}"
lock = threading.Lock()

PAGE = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Mis apps</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font: 17px/1.5 -apple-system, sans-serif; max-width: 26rem; margin: 3rem auto; padding: 0 1.5rem; }}
  section {{ margin: 2rem 0; }} h2 {{ margin: 0; }}
  a {{ display: block; margin: .8rem 0; padding: .9rem; border-radius: .8rem; background: #0a66d8;
      color: #fff; text-align: center; text-decoration: none; font-weight: 600; }}
</style></head><body><h1>Mis apps</h1>
{apps}
<p>Ábrela en Safari: dentro de otras apps el botón puede no funcionar. Después de tocar Instalar,
vuelve a la pantalla de inicio para ver el avance.</p>
</body></html>"""


def load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def purge(root):
    for old in root.glob("logs/*/*.jsonl"):
        if time.time() - old.stat().st_mtime > KEEP_DAYS * 86400:
            old.unlink()


def catalog(root):
    apps = [a for a in (load(p) for p in root.glob("apps/*/app.json")) if a]
    out = []
    for app in sorted(apps, key=lambda a: a["published"], reverse=True):
        when = time.strftime("%d-%m-%Y %H:%M", time.localtime(app["published"]))
        link = "itms-services://?action=download-manifest&url=" + urllib.parse.quote(app["manifest_url"], safe="")
        out.append(
            f'<section id="{html.escape(app["slug"])}"><h2>{html.escape(app["name"])}</h2>'
            f'<div>Versión {html.escape(app["version"])} ({html.escape(app["build"])})<br>Publicada el {when}</div>'
            f'<a href="{html.escape(link)}">Instalar</a></section>'
        )
    return PAGE.format(apps="\n".join(out) or "<p>No hay apps publicadas.</p>")


class Handler(BaseHTTPRequestHandler):
    root = Path()

    def reply(self, status, body=b"", kind="text/plain; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def is_owner(self):
        config = load(self.root / "config.json")
        owner, host = config.get("owner"), config.get("host")
        # Sin revisar Host, una página web abierta en este Mac podría apuntar su dominio a 127.0.0.1
        # (DNS rebinding) y mandar ella misma el encabezado de identidad.
        if owner and host and self.headers.get("Host") == host and self.headers.get("Tailscale-User-Login") == owner:
            return True
        self.reply(403, "Solo para la cuenta de Tailscale dueña de este Mac.".encode())
        return False

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self.reply(200, json.dumps({"app": "flutter-ios-remote", "version": VERSION}).encode())
        if not self.is_owner():
            return None
        if path in ("", "/"):
            return self.reply(200, catalog(self.root).encode(), "text/html; charset=utf-8")
        match = re.fullmatch(rf"/files/({SLUG})/([0-9a-f]{{32}})(\.ipa|\.plist)", path)
        file = match and self.root / "apps" / match[1] / (match[2] + match[3])
        if not file or not file.is_file():
            return self.reply(404)
        with file.open("rb") as source:
            self.send_response(200)
            self.send_header("Content-Type", TYPES[match[3]])
            self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                while chunk := source.read(1 << 20):
                    self.wfile.write(chunk)

    do_HEAD = do_GET

    def do_POST(self):
        self.close_connection = True  # Si se rechaza sin leer el cuerpo, la conexión no sirve para otra petición.
        match = re.fullmatch(rf"/logs/({SLUG})", self.path)
        # El encabezado propio impide que una página web cualquiera escriba aquí desde el navegador.
        if not match or self.headers.get("X-Remote-Log") != "1":
            return self.reply(404)
        if not self.is_owner():
            return None
        if not load(self.root / "apps" / match[1] / "app.json").get("logs"):
            return self.reply(404)
        length = self.headers.get("Content-Length") or ""
        size = int(length) if length.isdigit() else 0
        if not 0 < size <= MAX_BATCH:
            return self.reply(413)
        try:
            events = [json.loads(line) for line in self.rfile.read(size).splitlines() if line.strip()]
        except (ValueError, RecursionError):
            return self.reply(400)
        if not all(isinstance(event, dict) for event in events):
            return self.reply(400)
        self.save(match[1], events)
        return self.reply(204)

    def save(self, slug, events):
        folder = self.root / "logs" / slug
        with lock:
            folder.mkdir(parents=True, exist_ok=True)
            purge(self.root)
            today = folder / time.strftime("%Y-%m-%d.jsonl")
            if today.exists() and today.stat().st_size > MAX_DAY:
                return
            # Reescribir el JSON deja un evento por línea, sin caracteres de control sueltos.
            with today.open("a", encoding="utf-8") as out:
                out.writelines(json.dumps(event) + "\n" for event in events)


if __name__ == "__main__":
    os.umask(0o077)
    Handler.root = Path(sys.argv[1])
    purge(Handler.root)
    ThreadingHTTPServer(("127.0.0.1", load(Handler.root / "config.json")["port"]), Handler).serve_forever()
