#!/usr/bin/env python3
"""Publica apps Flutter en una página privada de Tailscale para instalarlas en el iPhone.

  doctor                 revisa el Mac y Tailscale sin cambiar nada
  publish [--logs]       compila, revisa la firma y publica; lo que va tras -- se pasa a Flutter
  publish --ipa ARCHIVO  publica un .ipa ya compilado
  status                 apps publicadas y estado del servidor
  logs [APP] [-n N]      últimos eventos recibidos
  unpublish APP          retira una app (conserva sus logs)
  start | stop           enciende o apaga el servidor y su ruta en Tailscale
  service install|uninstall   arranque automático al iniciar sesión en el Mac

Solo biblioteca estándar. Compatible con el Python 3.9 que trae Xcode.
"""
import argparse
import datetime
import json
import os
import plistlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True  # La skill se instala con hash: no debe aparecer un __pycache__.
from server import MOUNT, SLUG, load, purge  # noqa: E402

HOME = Path(os.environ.get("FLUTTER_IOS_REMOTE_HOME") or Path.home() / "Library/Application Support/flutter-ios-remote")
LABEL = "dev.flutter-ios-remote"
AGENT = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
SOURCE = Path(__file__).resolve().parent / "server.py"
SERVER = HOME / "server.py"  # Copia propia: el servidor es de todas las apps, no de un repo.
FIRST_PORT = 8790  # Sin uso conocido; si está ocupado se toma otro y queda en config.json.


class Problem(Exception):
    """Falla con una explicación que la persona puede seguir."""


def run(args, timeout=60, **kwargs):
    try:
        return subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=timeout, **kwargs)
    except FileNotFoundError:
        raise Problem(f"Falta el programa `{args[0]}` en este Mac.") from None
    except subprocess.TimeoutExpired as e:
        shown = "".join(o.decode() if isinstance(o, bytes) else o for o in (e.stdout, e.stderr) if o)
        raise Problem(f"`{Path(str(args[0])).name} {args[1]}` no respondió en {timeout} s.\n{shown}".strip()) from None


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


# --- Tailscale ---


def tailscale(*args, timeout=30):
    app = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    return run([shutil.which("tailscale") or (app if os.path.exists(app) else "tailscale"), *args], timeout)


def network():
    """Dirección pública y dueño, o Problem si Tailscale no está listo."""
    result = tailscale("status", "--json")
    if result.returncode:
        raise Problem(f"Tailscale no responde: {(result.stderr or result.stdout).strip()}")
    data = json.loads(result.stdout)
    if data.get("BackendState") != "Running":
        raise Problem("Tailscale está desconectado en este Mac: ábrelo y conéctalo.")
    host = data["Self"]["DNSName"].rstrip(".")
    owner = data.get("User", {}).get(str(data["Self"]["UserID"]), {}).get("LoginName", "")
    if data["Self"].get("Tags") or not owner:
        raise Problem("Este Mac está etiquetado (tag) en Tailscale y no tiene dueño: usa uno con tu cuenta.")
    if host not in (data.get("CertDomains") or []):
        raise Problem(
            "Falta habilitar HTTPS en Tailscale (una sola vez, lo hace la persona):\n"
            f"  https://login.tailscale.com/admin/dns -> HTTPS Certificates -> Enable\n"
            f"  Entra con la cuenta {owner} y revisa que la red sea {host.split('.', 1)[-1]}."
        )
    return host, owner


def check_route(host, port):
    """Impide publicar a internet o pisar otra cosa que ya use la ruta."""
    result = tailscale("serve", "status", "--json")
    if result.returncode:
        raise Problem(f"No pude leer la configuración de `tailscale serve`: {result.stderr.strip()}")
    config = json.loads(result.stdout or "{}") or {}
    if (config.get("AllowFunnel") or {}).get(f"{host}:443"):
        raise Problem("Funnel está activo en el puerto 443: la app quedaría en internet. Apágalo antes de publicar.")
    web = (config.get("Web") or {}).get(f"{host}:443") or {}
    current = (web.get("Handlers") or {}).get(MOUNT)
    if current and current.get("Proxy") != f"http://127.0.0.1:{port}":
        raise Problem(f"La ruta {MOUNT} ya la usa otro servicio en Tailscale: {current}")
    return bool(current)


# --- Servidor ---


def config():
    return load(HOME / "config.json")


def health(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            data = json.loads(r.read())
            return data["version"] if data.get("app") == "flutter-ios-remote" else None
    except (OSError, ValueError, KeyError):
        return None


def port_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def stop_server():
    if AGENT.exists():
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
    pid_file = HOME / "server.pid"
    try:
        pid = int(pid_file.read_text())
    except (OSError, ValueError):
        return
    # El PID pudo pasar a otro programa: solo se cierra si sigue siendo este servidor.
    if str(SERVER) in run(["ps", "-ww", "-p", pid, "-o", "command="]).stdout:
        os.kill(pid, signal.SIGTERM)
    pid_file.unlink()


def start_server(host, owner):
    """Deja corriendo la versión actual y devuelve su puerto."""
    current = config()
    port = current.get("port", FIRST_PORT)
    if (current.get("host"), current.get("owner")) != (host, owner):
        write(HOME / "config.json", json.dumps({"port": port, "host": host, "owner": owner}))
    if not SERVER.exists() or SERVER.read_bytes() != SOURCE.read_bytes():
        write(SERVER, SOURCE.read_text(encoding="utf-8"))
    wanted = run([sys.executable, "-B", "-c", "import server; print(server.VERSION)"], cwd=HOME).stdout.strip()
    if health(port) == wanted:
        return port
    stop_server()
    deadline = time.time() + 5
    while not port_free(port) and time.time() < deadline:
        time.sleep(0.1)
    if not port_free(port):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        write(HOME / "config.json", json.dumps({"port": port, "host": host, "owner": owner}))
    if AGENT.exists():
        run(["launchctl", "bootstrap", f"gui/{os.getuid()}", AGENT])
    else:
        with (HOME / "server.log").open("w") as log:
            process = subprocess.Popen(
                [sys.executable, str(SERVER), str(HOME)], stdout=log, stderr=log,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )
        (HOME / "server.pid").write_text(str(process.pid))
    deadline = time.time() + 10
    while time.time() < deadline:
        if health(port) == wanted:
            return port
        time.sleep(0.1)
    raise Problem(f"El servidor no arrancó. Revisa {HOME / 'server.log'}")


def expose():
    """Servidor y ruta de Tailscale listos. Devuelve la dirección pública."""
    host, owner = network()
    previous = config().get("port", FIRST_PORT)
    routed = check_route(host, previous)
    port = start_server(host, owner)
    if not routed or port != previous:
        result = tailscale("serve", "--bg", "--https=443", f"--set-path={MOUNT}", f"http://127.0.0.1:{port}")
        if result.returncode:
            raise Problem(f"`tailscale serve` falló: {(result.stderr or result.stdout).strip()}")
    return f"https://{host}{MOUNT}"


def fetch_status(url, head=False):
    # 90 s: la primera vez Tailscale emite el certificado.
    args = ["curl", "-sS", "-o", os.devnull, "-w", "%{http_code}", "--max-time", "90", *(["-I"] if head else []), url]
    result = run(args, timeout=100)
    return result.stdout.strip() if result.returncode == 0 else result.stderr.strip()


# --- App ---


def find_project(path):
    project = Path(path).resolve()
    if not (project / "pubspec.yaml").exists() or not (project / "ios").is_dir():
        raise Problem(f"{project} no es una app Flutter con carpeta ios/.")
    name = re.search(r"^name:\s*['\"]?(\w+)", (project / "pubspec.yaml").read_text(encoding="utf-8"), re.M)
    if not name:
        raise Problem("pubspec.yaml no tiene `name`.")
    return project, name[1].lower().replace("_", "-").strip("-")


def check_profile(profile, now):
    """Problemas del perfil de firma que harían fallar la instalación en el iPhone."""
    expires = profile.get("ExpirationDate")
    if expires and expires <= now:
        return f"El perfil de firma venció el {expires:%d-%m-%Y}: abre el proyecto en Xcode para renovarlo."
    if not profile.get("ProvisionedDevices") and not profile.get("ProvisionsAllDevices"):
        return "El perfil no incluye dispositivos (¿es de App Store?): compila con --export-method development o ad-hoc."
    return None


def inspect(ipa):
    """Comprueba firma y perfil del .ipa, y devuelve lo que dice su Info.plist."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            with zipfile.ZipFile(ipa) as z:
                roots = {m[1] for m in (re.match(r"Payload/([^/]+\.app)/", n) for n in z.namelist()) if m}
        except (OSError, zipfile.BadZipFile) as e:
            raise Problem(f"No pude leer {ipa}: {e}") from None
        if len(roots) != 1:
            raise Problem(f"{ipa} no contiene exactamente una app.")
        if run(["ditto", "-x", "-k", ipa, folder], 120).returncode:
            raise Problem(f"No pude descomprimir {ipa}.")
        app = Path(folder) / "Payload" / roots.pop()
        signed = run(["codesign", "--verify", "--deep", "--strict", app], 120)
        if signed.returncode:
            raise Problem(f"La firma no es válida: {signed.stderr.strip()}")
        raw = run(["security", "cms", "-D", "-i", app / "embedded.mobileprovision"])
        if raw.returncode:
            raise Problem("La app no trae perfil de firma: no se puede instalar fuera de la App Store.")
        profile = plistlib.loads(raw.stdout.encode())
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        problem = check_profile(profile, now)
        if problem:
            raise Problem(problem)
        info = plistlib.loads((app / "Info.plist").read_bytes())
    return {
        "name": info.get("CFBundleDisplayName") or info["CFBundleName"],
        "bundle_id": info["CFBundleIdentifier"],
        "version": info["CFBundleShortVersionString"],
        "build": info["CFBundleVersion"],
        "devices": len(profile.get("ProvisionedDevices", [])),
        "profile_expires": f"{profile['ExpirationDate']:%Y-%m-%d}",
    }


def build(project, args, slug, url):
    now = datetime.datetime.now()
    # Fecha y hora: siempre crece, y en el iPhone se reconoce qué versión quedó instalada.
    number = f"{now:%y%m%d}.{int(f'{now:%H%M}')}"
    command = ["flutter", "build", "ipa", "--release", "--export-method", args.export_method, "--build-number", number]
    if args.logs:
        command += [f"--dart-define=REMOTE_LOG_URL={url}/logs/{slug}", f"--dart-define=REMOTE_LOG_BUILD={number}"]
    started = time.time()
    try:
        # La salida de Flutter va a stderr: stdout queda para el resultado.
        code = subprocess.run([*command, *args.flutter_args], cwd=project, stdout=sys.stderr).returncode
    except FileNotFoundError:
        raise Problem("Falta `flutter` en el PATH.") from None
    if code:
        raise Problem("Flutter no pudo compilar: el motivo está arriba.")
    built = [p for p in (project / "build/ios/ipa").glob("*.ipa") if p.stat().st_mtime >= started - 1]
    if not built:
        raise Problem("Flutter compiló, pero no exportó un .ipa: revisa la firma (`Signing & Capabilities` en Xcode).")
    return max(built, key=lambda p: p.stat().st_mtime)


def publish(args):
    project, name = find_project(args.project)
    slug = args.slug or name
    if not re.fullmatch(SLUG, slug):
        raise Problem(f"`{slug}` no sirve como nombre: usa minúsculas, números y guiones.")
    if args.logs and not args.ipa and not any(
        "REMOTE_LOG_URL" in f.read_text(encoding="utf-8") for f in (project / "lib").rglob("*.dart")
    ):
        raise Problem("La app no tiene remote_log.dart: instálalo como dice reference/logs.md, o publica sin --logs.")
    purge(HOME)
    url = expose()  # Antes de compilar: si falta algo de Tailscale, se sabe de inmediato.
    ipa = Path(args.ipa).resolve() if args.ipa else build(project, args, slug, url)
    app = inspect(ipa)
    folder = HOME / "apps" / slug
    old = load(folder / "app.json")
    if old and old["bundle_id"] != app["bundle_id"]:
        raise Problem(f"`{slug}` ya es {old['bundle_id']}. Publica esta con --slug OTRO-NOMBRE.")

    token = secrets.token_hex(16)
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ipa, folder / f"{token}.ipa")
    files = f"{url}/files/{slug}/{token}"
    (folder / f"{token}.plist").write_bytes(plistlib.dumps({"items": [{
        "assets": [{"kind": "software-package", "url": f"{files}.ipa"}],
        "metadata": {"bundle-identifier": app["bundle_id"], "bundle-version": app["build"],
                     "kind": "software", "title": app["name"]},
    }]}))
    # Se siguen aceptando aunque esta versión no los mande: en el iPhone puede quedar una anterior que sí.
    logs = args.logs or bool(old.get("logs"))
    app.update(slug=slug, published=time.time(), manifest_url=f"{files}.plist", project=str(project), logs=logs)
    # app.json va al final: el catálogo nunca apunta a archivos a medio copiar.
    write(folder / "app.json", json.dumps(app, ensure_ascii=False, indent=2))
    for file in folder.iterdir():
        if file.suffix in (".ipa", ".plist") and file.stem != token:
            file.unlink()

    for target in (f"{files}.plist", f"{files}.ipa"):
        status = fetch_status(target, head=True)
        if status != "200":
            raise Problem(f"Quedó publicada, pero el link no responde desde este Mac ({status}).")
    print(json.dumps({
        "url": f"{url}/", "app": slug, "version": f"{app['version']} ({app['build']})", "devices": app["devices"],
        "profile_expires": app["profile_expires"], "logs": args.logs,
    }, ensure_ascii=False, indent=2))


# --- Comandos ---


def doctor(_):
    failed = False

    def report(label, check):
        nonlocal failed
        try:
            print(f"ok     {label}: {check()}")
        except Problem as e:
            failed = True
            print(f"falla  {label}: {e}")

    def first_line(*command):
        result = run(command)
        if result.returncode:
            raise Problem((result.stderr or result.stdout).strip())
        return result.stdout.splitlines()[0]

    def identity():
        count = run(["security", "find-identity", "-v", "-p", "codesigning"]).stdout.count('"Apple ')
        if not count:
            raise Problem("no hay certificado de Apple: agrega tu cuenta en Xcode -> Settings -> Accounts.")
        return f"{count} certificado(s)"

    def route():
        host, _ = network()
        check_route(host, config().get("port", FIRST_PORT))
        return f"https://{host}{MOUNT}/ (privada)"

    report("Flutter", lambda: first_line("flutter", "--version"))
    report("Xcode", lambda: first_line("xcodebuild", "-version"))
    report("Firma", identity)
    report("Tailscale", route)
    print(f"{'ok    ' if health(config().get('port', FIRST_PORT)) else 'aviso '} Servidor: "
          f"{'corriendo' if health(config().get('port', FIRST_PORT)) else 'apagado; publish o start lo encienden'}")
    return int(failed)


def status(_):
    current = config()
    apps = [load(p) for p in sorted(HOME.glob("apps/*/app.json"))]
    keys = ("slug", "name", "version", "build", "profile_expires", "logs", "project")
    print(json.dumps({
        "server": "corriendo" if current and health(current["port"]) else "apagado",
        "autostart": AGENT.exists(),
        "apps": [{k: a.get(k) for k in keys} for a in apps if a],
    }, ensure_ascii=False, indent=2))


def logs(args):
    slug = args.app or find_project(".")[1]
    if not re.fullmatch(SLUG, slug):
        raise Problem(f"`{slug}` no es un nombre de app.")
    files = sorted((HOME / "logs" / slug).glob("*.jsonl"))
    if not files:
        raise Problem(f"No han llegado logs de `{slug}`. ¿Se publicó con --logs y se abrió con Tailscale activo?")
    lines = []
    for file in reversed(files):
        lines = file.read_text(encoding="utf-8").splitlines() + lines
        if len(lines) >= args.n:
            break
    print("\n".join(lines[-args.n:]))


def unpublish(args):
    folder = HOME / "apps" / args.app
    if not re.fullmatch(SLUG, args.app) or not (folder / "app.json").exists():
        raise Problem(f"`{args.app}` no está publicada.")
    shutil.rmtree(folder)
    print(f"`{args.app}` ya no se publica. En el iPhone sigue instalada.")


def start(_):
    print(f"{expose()}/")


def stop(_):
    host = json.loads(tailscale("status", "--json").stdout or "{}").get("Self", {}).get("DNSName", "").rstrip(".")
    if host and check_route(host, config().get("port", FIRST_PORT)):
        result = tailscale("serve", "--https=443", f"--set-path={MOUNT}", "off")
        if result.returncode:
            raise Problem(f"No pude quitar la ruta de Tailscale: {result.stderr.strip()}")
    stop_server()
    print("Apagado. Las apps siguen guardadas; `start` las vuelve a publicar.")
    if AGENT.exists():
        print("El arranque automático sigue instalado: volverá al iniciar sesión, salvo con `service uninstall`.")


def service(args):
    if args.action == "uninstall":
        stop_server()
        if AGENT.exists():
            AGENT.unlink()
        print("Arranque automático quitado. `start` enciende el servidor a mano.")
        return
    start_server(*network())
    stop_server()
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    # /usr/bin/python3 no cambia de ruta al actualizar Homebrew.
    AGENT.write_bytes(plistlib.dumps({
        "Label": LABEL, "ProgramArguments": ["/usr/bin/python3", str(SERVER), str(HOME)],
        "RunAtLoad": True, "KeepAlive": True, "StandardErrorPath": str(HOME / "server.log"),
    }))
    print(f"Listo: arranca solo al iniciar sesión. {expose()}/")


def main():
    os.umask(0o077)
    argv = sys.argv[1:]
    extra = argv[argv.index("--") + 1:] if "--" in argv else []
    argv = argv[:argv.index("--")] if "--" in argv else argv
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, action in {"doctor": doctor, "status": status, "start": start, "stop": stop}.items():
        commands.add_parser(name).set_defaults(run=action)
    p = commands.add_parser("publish")
    p.add_argument("--project", default=".")
    p.add_argument("--slug", help="nombre en la dirección; por defecto, el de pubspec.yaml")
    p.add_argument("--ipa", help="publica este archivo en vez de compilar")
    p.add_argument("--logs", action="store_true", help="compila con el envío de logs activado")
    p.add_argument("--export-method", choices=["development", "ad-hoc"], default="development")
    p.set_defaults(run=publish, flutter_args=extra)
    p = commands.add_parser("logs")
    p.add_argument("app", nargs="?")
    p.add_argument("-n", type=int, default=100)
    p.set_defaults(run=logs)
    p = commands.add_parser("unpublish")
    p.add_argument("app")
    p.set_defaults(run=unpublish)
    p = commands.add_parser("service")
    p.add_argument("action", choices=["install", "uninstall"])
    p.set_defaults(run=service)
    args = parser.parse_args(argv)
    try:
        return args.run(args) or 0
    except Problem as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
