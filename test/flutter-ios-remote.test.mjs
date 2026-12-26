/**
 * @file Tests for `flutter-ios-remote`. The server: only the owner's Tailscale
 * account gets in, the catalog escapes what the app says, files outside a
 * published app are out of reach, and logs are taken only from the app, for an
 * app that asked for them. The command: it refuses to publish through Funnel,
 * without HTTPS or over another service, and spots a signing profile that
 * would fail on the phone. A fake `tailscale` stands in for the real one.
 */
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { request } from "node:http";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { delimiter, dirname, join } from "node:path";
import { after, before, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

/** Scripts of the skill in the repo. */
const SCRIPTS = join(dirname(fileURLToPath(import.meta.url)), "..", "skills", "flutter-ios-remote", "scripts");

/** Account that owns the Mac. */
const OWNER = "ana@github";

/** Name of the Mac in Tailscale. */
const HOST = "mac.example.ts.net";

/** Random name of the published files. */
const TOKEN = "0123456789abcdef0123456789abcdef";

/** Headers the app sends its logs with, as `tailscale serve` forwards them. */
const LOG_HEADERS = { "Tailscale-User-Login": OWNER, "X-Remote-Log": "1" };

/** Temporary folder. */
let base;

/** Folder the server reads. */
let home;

/** Port of the server. */
let port;

/** Server process. */
let server;

/**
 * Finds a free local port.
 *
 * @returns The port.
 */
function freePort() {
  return new Promise((resolve) => {
    const probe = createServer().listen(0, "127.0.0.1", () => {
      const { port: found } = probe.address();
      probe.close(() => resolve(found));
    });
  });
}

/**
 * Publishes an app by hand in the server's folder.
 *
 * @param slug - Its name in the address.
 * @param app - Fields that differ from the default ones.
 */
function addApp(slug, app = {}) {
  const folder = join(home, "apps", slug);
  mkdirSync(folder, { recursive: true });
  writeFileSync(join(folder, `${TOKEN}.ipa`), "contenido");
  const manifest = `https://mac.example.ts.net/ios/files/${slug}/${TOKEN}.plist`;
  writeFileSync(join(folder, "app.json"), JSON.stringify({ slug, name: slug, version: "1.0", build: "1", published: 1, manifest_url: manifest, logs: false, ...app }));
}

/**
 * Requests the server without normalizing the path, unlike `fetch`.
 *
 * @param path - Raw path.
 * @param options - Method, headers and body.
 * @returns Status and body.
 */
function call(path, { method = "GET", headers = { "Tailscale-User-Login": OWNER }, body = "" } = {}) {
  return new Promise((resolve, reject) => {
    const sent = request({ host: "127.0.0.1", port, path, method, headers: { Host: HOST, ...headers, "Content-Length": Buffer.byteLength(body) } }, (response) => {
      let text = "";
      response.on("data", (chunk) => (text += chunk));
      response.on("end", () => resolve({ status: response.statusCode, text }));
    });
    sent.on("error", reject);
    sent.end(body);
  });
}

/**
 * Content of today's log of an app.
 *
 * @param slug - App.
 * @returns Its events.
 */
function savedLogs(slug) {
  const result = spawnSync("python3", ["-B", join(SCRIPTS, "ios-remote.py"), "logs", slug], { encoding: "utf8", env: { ...process.env, FLUTTER_IOS_REMOTE_HOME: home } });
  return result.status === 0 ? result.stdout.trim().split("\n").map((line) => JSON.parse(line)) : [];
}

before(async () => {
  base = mkdtempSync(join(tmpdir(), "flutter-ios-remote-"));
  home = join(base, "home");
  mkdirSync(home);
  port = await freePort();
  writeFileSync(join(home, "config.json"), JSON.stringify({ port, host: HOST, owner: OWNER }));
  addApp("tienda", { name: "<script>x</script>", logs: true });
  addApp("callada");
  server = spawn("python3", ["-B", join(SCRIPTS, "server.py"), home], { stdio: "ignore" });
  for (let tries = 0; tries < 100; tries += 1) {
    const up = await call("/health").catch(() => undefined);
    if (up?.status === 200) return;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  assert.fail("the server did not start");
});

after(() => {
  server.kill();
  rmSync(base, { recursive: true, force: true });
});

describe("server", () => {
  test("only the owner gets in, and requests without identity do not", async () => {
    for (const path of ["/", `/files/tienda/${TOKEN}.ipa`]) {
      assert.equal((await call(path)).status, 200, path);
      assert.equal((await call(path, { headers: {} })).status, 403, path);
      assert.equal((await call(path, { headers: { "Tailscale-User-Login": "otra@github" } })).status, 403, path);
    }
  });

  test("a web page that points its domain at this Mac cannot pose as the owner", async () => {
    for (const host of ["evil.example", `127.0.0.1:${port}`, `localhost:${port}`]) {
      assert.equal((await call("/", { headers: { "Tailscale-User-Login": OWNER, Host: host } })).status, 403, host);
      assert.equal((await call("/logs/tienda", { method: "POST", headers: { ...LOG_HEADERS, Host: host }, body: "{}" })).status, 403, host);
    }
  });

  test("the catalog links the encoded manifest and escapes the app's name", async () => {
    const { text } = await call("/");

    assert.ok(text.includes(encodeURIComponent(`https://mac.example.ts.net/ios/files/tienda/${TOKEN}.plist`)));
    assert.ok(text.includes("&lt;script&gt;"));
    assert.ok(!text.includes("<script>"));
  });

  test("nothing but published files can be read", async () => {
    for (const path of ["/config.json", "/files/tienda/app.json", `/files/../apps/tienda/${TOKEN}.ipa`, "/files/tienda/../../config.json", `/files/otra/${TOKEN}.ipa`, "/logs/tienda"]) {
      assert.equal((await call(path)).status, 404, path);
    }
  });

  test("logs are saved one event per line", async () => {
    const body = '{"type":"paso","data":{"step":"a\\nb"}}\n{"type":"error"}\n';

    assert.equal((await call("/logs/tienda", { method: "POST", headers: LOG_HEADERS, body })).status, 204);

    assert.deepEqual(savedLogs("tienda"), [{ type: "paso", data: { step: "a\nb" } }, { type: "error" }]);
  });

  test("logs older than two weeks are removed when new ones arrive, for every app", async () => {
    const old = join(home, "logs", "retirada", "2020-01-01.jsonl");
    mkdirSync(dirname(old), { recursive: true });
    writeFileSync(old, "{}\n");
    utimesSync(old, 0, 0);

    assert.equal((await call("/logs/tienda", { method: "POST", headers: LOG_HEADERS, body: "{}" })).status, 204);

    assert.ok(!existsSync(old));
  });

  test("logs are refused from others, from web pages, malformed, or for an app that did not ask", async () => {
    const before = savedLogs("tienda").length;
    const body = '{"type":"x"}';
    const post = (path, headers, content = body) => call(path, { method: "POST", headers, body: content });

    assert.equal((await post("/logs/tienda", { ...LOG_HEADERS, "Tailscale-User-Login": "otra@github" })).status, 403);
    assert.equal((await post("/logs/tienda", { "Tailscale-User-Login": OWNER })).status, 404);
    assert.equal((await post("/logs/tienda", LOG_HEADERS, "no es json")).status, 400);
    assert.equal((await post("/logs/tienda", LOG_HEADERS, "[1]")).status, 400);
    assert.equal((await post("/logs/tienda", LOG_HEADERS, "")).status, 413);
    assert.equal((await post("/logs/callada", LOG_HEADERS)).status, 404);
    assert.equal((await post("/logs/..%2f..", LOG_HEADERS)).status, 404);

    assert.equal(savedLogs("tienda").length, before);
    assert.ok(!existsSync(join(home, "logs", "callada")));
  });
});

/**
 * Runs `publish` in an empty Flutter app against a fake `tailscale`.
 *
 * @param state - What differs from a Mac ready to publish.
 * @param options - Options of `publish`.
 * @returns Exit status, stderr and the changes asked of `tailscale serve`.
 */
function publishWith({ certs = ["mac.example.ts.net"], serve = {}, tags } = {}, options = ["--ipa", "no-existe.ipa"]) {
  const folder = mkdtempSync(join(base, "case-"));
  const app = join(folder, "app");
  mkdirSync(join(app, "ios"), { recursive: true });
  writeFileSync(join(app, "pubspec.yaml"), "name: mi_app\n");
  const status = { BackendState: "Running", CertDomains: certs, Self: { DNSName: "mac.example.ts.net.", UserID: 7, Tags: tags }, User: { 7: { LoginName: OWNER } } };
  writeFileSync(join(folder, "status.json"), JSON.stringify(status));
  writeFileSync(join(folder, "serve.json"), JSON.stringify(serve));
  writeFileSync(join(folder, "calls"), "");
  const fake = join(folder, "tailscale");
  writeFileSync(fake, `#!/bin/sh\ncase "$1 $2" in\n"status --json") cat "${folder}/status.json" ;;\n"serve status") cat "${folder}/serve.json" ;;\n*) echo "$@" >> "${folder}/calls" ;;\nesac\n`);
  chmodSync(fake, 0o755);
  const result = spawnSync("python3", ["-B", join(SCRIPTS, "ios-remote.py"), "publish", "--project", app, ...options], {
    encoding: "utf8",
    env: { ...process.env, PATH: `${folder}${delimiter}${process.env.PATH}`, FLUTTER_IOS_REMOTE_HOME: join(folder, "home") },
  });
  const pid = join(folder, "home", "server.pid");
  if (existsSync(pid)) process.kill(Number(readFileSync(pid, "utf8")));
  return { status: result.status, stderr: result.stderr, calls: readFileSync(join(folder, "calls"), "utf8") };
}

describe("publish", () => {
  test("a ready Mac gets the server and a private route, never funnel", () => {
    const { stderr, calls } = publishWith();

    assert.match(calls, /^serve --bg --https=443 --set-path=\/ios http:\/\/127\.0\.0\.1:\d+\n$/);
    assert.match(stderr, /no-existe\.ipa/);
  });

  const refusals = {
    "Funnel is on": [{ serve: { AllowFunnel: { "mac.example.ts.net:443": true } } }, /Funnel/],
    "HTTPS is off": [{ certs: null }, /HTTPS/],
    "another service has the route": [{ serve: { Web: { "mac.example.ts.net:443": { Handlers: { "/ios": { Proxy: "http://127.0.0.1:1" } } } } } }, /otro servicio/],
    "the Mac is tagged and has no owner": [{ tags: ["tag:server"] }, /etiquetado/],
  };
  for (const [name, [state, message]] of Object.entries(refusals)) {
    test(`stops before changing anything when ${name}`, () => {
      const { status, stderr, calls } = publishWith(state);

      assert.equal(status, 1);
      assert.match(stderr, message);
      assert.equal(calls, "");
    });
  }

  test("--logs stops before building when the app cannot send them", () => {
    const { status, stderr, calls } = publishWith({}, ["--logs"]);

    assert.equal(status, 1);
    assert.match(stderr, /remote_log\.dart/);
    assert.equal(calls, "");
  });

  test("a profile that would fail on the phone is caught", () => {
    const code = `
import datetime, importlib.util, json, sys
sys.path.insert(0, sys.argv[1])
spec = importlib.util.spec_from_file_location("ios_remote", sys.argv[1] + "/ios-remote.py")
tool = importlib.util.module_from_spec(spec); spec.loader.exec_module(tool)
now = datetime.datetime(2030, 1, 10)
day = datetime.timedelta(days=1)
print(json.dumps([tool.check_profile(p, now) for p in (
    {"ExpirationDate": now + day, "ProvisionedDevices": ["x"]},
    {"ExpirationDate": now - day, "ProvisionedDevices": ["x"]},
    {"ExpirationDate": now + day},
)]))`;
    const result = spawnSync("python3", ["-B", "-c", code, SCRIPTS], { encoding: "utf8" });
    assert.equal(result.status, 0, result.stderr);
    const [good, expired, store] = JSON.parse(result.stdout);

    assert.equal(good, null);
    assert.match(expired, /venció el 09-01-2030/);
    assert.match(store, /no incluye dispositivos/);
  });
});
