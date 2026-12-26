import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;

final _digits = RegExp(r'\d');
final _email = RegExp(r'[\w.+-]+@[\w-]+\.[\w.]+');
final _token = RegExp(r'[A-Za-z0-9_\-+=]{24,}'); // Sin / ni punto: taparía rutas enteras.
final _secretKey = RegExp(
  r'token|pass|clave|secret|auth|session|cookie|jwt|api.?key|pin$|nombre|name$|apellido|email|correo|'
  r'rut$|dni|address|direccion|dirección|phone|telefono|teléfono|celular',
  caseSensitive: false,
);

/// Tapa correos, tokens y todos los números. No reconoce nombres sueltos: no le pases texto de la persona.
String maskText(String s) => s
    .replaceAll(_email, '<correo>')
    .replaceAllMapped(_token, (m) => m[0]!.contains(_digits) ? '<token>' : m[0]!)
    .replaceAll(_digits, '9');

Object? maskJson(Object? value, [String key = '']) => switch (value) {
      null || bool() => value,
      _ when _secretKey.hasMatch(key) => '<oculto>',
      Map() => {for (final e in value.entries) maskText('${e.key}'): maskJson(e.value, '${e.key}')},
      Iterable() => [for (final v in value) maskJson(v, key)],
      _ => maskText('$value'),
    };

/// Manda al Mac, por Tailscale, qué hizo la app y qué falló.
/// Sin REMOTE_LOG_URL (la pone `ios-remote.py publish --logs`) no registra ni envía nada.
class RemoteLog {
  RemoteLog({this.url = const String.fromEnvironment('REMOTE_LOG_URL')});
  final String url;

  static const _build = String.fromEnvironment('REMOTE_LOG_BUILD');
  static const _max = 1000; // Sin conexión se conservan los más nuevos.
  static const _batch = 200;
  static const _retry = Duration(seconds: 30);
  final _run = DateTime.now().millisecondsSinceEpoch.toRadixString(36);
  final _pending = <String>[];
  File? _file;
  Timer? _timer;
  bool _sending = false;
  String _lastError = '';

  bool get enabled => url.isNotEmpty;

  /// Retoma lo que quedó sin enviar la vez anterior. [dir] debe ser privada de la app.
  void open(Directory dir) {
    if (!enabled) return;
    _file = File('${dir.path}/remote-log.jsonl');
    try {
      if (_file!.existsSync()) _pending.insertAll(0, _file!.readAsLinesSync().where((l) => l.isNotEmpty));
    } on Exception {
      // Un archivo dañado no debe impedir que la app abra.
    }
    event('inicio');
  }

  /// [data] se enmascara. [numbers] va tal cual: solo códigos y conteos, nunca montos ni identificadores.
  void event(
    String type, {
    Map<String, Object?> data = const {},
    Map<String, num> numbers = const {},
    StackTrace? stack,
  }) {
    if (!enabled) return;
    _pending.add(jsonEncode({
      'ts': DateTime.now().toIso8601String(),
      'run': _run,
      'build': _build,
      'type': type,
      if (data.isNotEmpty) 'data': maskJson(data),
      if (numbers.isNotEmpty) 'numbers': numbers,
      if (stack != null) 'stack': '$stack'.split('\n').take(25).toList(),
    }));
    if (_pending.length > _max) {
      _pending.removeRange(0, _pending.length - _max);
      _rewrite();
    } else {
      _write('${_pending.last}\n', FileMode.append);
    }
    _schedule(const Duration(seconds: 1));
  }

  /// El mensaje solo va en errores de programación: una excepción puede citar los datos que procesaba.
  void error(Object e, StackTrace? stack, {String where = ''}) {
    final key = '${e.runtimeType} $stack';
    if (key == _lastError) return; // Un error de dibujo se repite en cada cuadro.
    _lastError = key;
    event('error', data: {
      'where': where,
      'kind': '${e.runtimeType}',
      if (e is TypeError || e is StateError || e is AssertionError) 'message': '$e',
    }, stack: stack);
  }

  void clear() {
    _pending.clear();
    _rewrite();
  }

  void _rewrite() => _write(_pending.map((l) => '$l\n').join(), FileMode.write);

  void _write(String text, FileMode mode) {
    try {
      _file?.writeAsStringSync(text, mode: mode);
    } on FileSystemException {
      // Registrar nunca debe botar la app.
    }
  }

  void _schedule(Duration wait) {
    if (_timer?.isActive ?? false) return;
    _timer = Timer(wait, flush);
  }

  Future<void> flush() async {
    if (!enabled || _sending || _pending.isEmpty) return;
    _sending = true;
    _timer?.cancel();
    final batch = _pending.take(_batch).toList();
    var ok = false;
    try {
      final response = await http
          .post(Uri.parse(url), headers: {'X-Remote-Log': '1'}, body: utf8.encode(batch.join('\n')))
          .timeout(const Duration(seconds: 15));
      ok = response.statusCode == 204;
    } catch (_) {
      // Sin red o Mac apagado: queda guardado y se reintenta.
    }
    if (ok) {
      final sent = batch.toSet();
      _pending.removeWhere(sent.contains);
      _rewrite();
    }
    _sending = false;
    if (_pending.isNotEmpty) _schedule(ok ? Duration.zero : _retry);
  }
}

final remoteLog = RemoteLog();
