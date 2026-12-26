# Logs de la app

Qué mandar, cómo instalarlo y cómo leerlo.

## Instalarlo en la app

Cambia código de la app: hazlo solo si el usuario aceptó instalarlos. Pedir que
revises una falla no es aceptarlo.

1. Copia `templates/remote_log.dart` a `lib/` (por ejemplo `lib/core/remote_log.dart`).
   La copia es del repo y se puede adaptar.
2. Agrega lo que falte: `flutter pub add http path_provider`.
3. En `main.dart`, antes de `runApp`:

   ```dart
   WidgetsFlutterBinding.ensureInitialized();
   if (remoteLog.enabled) {
     remoteLog.open(await getApplicationSupportDirectory());
     final present = FlutterError.onError;
     FlutterError.onError = (d) {
       remoteLog.error(d.exception, d.stack, where: 'flutter');
       present?.call(d);
     };
     PlatformDispatcher.instance.onError = (e, stack) {
       remoteLog.error(e, stack, where: 'async');
       return false;
     };
   }
   ```

   Si la app ya define esos manejadores (Sentry, Crashlytics), súmate a ellos:
   no los reemplaces.
4. Anota la ruta y los eventos propios en `project.md`, y publica con `--logs`.

Sin `--logs` la app no registra ni envía nada, así que la versión de la App
Store queda limpia.

## Qué registrar

Lo justo para saber hasta dónde llegó y qué falló:

```dart
remoteLog.event('paso', data: {'step': 'Abriendo pedidos'});
remoteLog.event('red', data: {'path': uri.path}, numbers: {'status': response.statusCode});
remoteLog.error(e, stack, where: 'pedidos');
```

- **`data` se enmascara:** los números salen como 9, y los correos, tokens y
  claves de nombre sensible, ocultos.
- **`numbers` va tal cual:** solo códigos y conteos.

**Nunca se envía:** claves, tokens, cookies, datos bancarios o de salud,
contenido de pantallas, cuerpos de respuestas, ni texto que escribió la
persona. La máscara es una red de seguridad: no reconoce, por ejemplo, el
nombre de alguien. Lo que lee el agente también sale del Mac hacia el proveedor
del modelo. Si una falla necesita más detalle, pregunta antes de agregarlo.

## Dónde quedan

En `~/Library/Application Support/flutter-ios-remote/logs/<app>/AAAA-MM-DD.jsonl`,
fuera del repo. Los de más de 14 días se
borran al publicar o al recibir nuevos, y no se pueden leer por la red. El Mac
solo los acepta desde la cuenta de Tailscale de su dueño.

Sin conexión la app guarda los últimos 1000 y los manda después. No llegan los
cierres nativos de iOS: esos se ven en Xcode, con el iPhone conectado.
