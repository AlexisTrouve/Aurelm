import 'dart:convert';

import 'package:http/http.dart' as http;

import '../core/constants/app_constants.dart';

/// One restorable item of the trash (corbeille) — see bot/trash.py.
///
/// A delete made by the agent (deleteData) snapshots the row AND everything its
/// FK cascade took down with it; [rows] is that count (1 = the item alone).
class TrashItem {
  final int id;
  final String kind; // entity | alias | entityRelation | subject | note | civRelation | civAlias
  final String label;
  final String? reason;
  final String deletedBy;
  final String deletedAt;
  final int rows;

  const TrashItem({
    required this.id,
    required this.kind,
    required this.label,
    this.reason,
    required this.deletedBy,
    required this.deletedAt,
    required this.rows,
  });

  factory TrashItem.fromJson(Map<String, dynamic> json) => TrashItem(
        id: json['id'] as int,
        kind: json['kind'] as String? ?? '',
        label: json['label'] as String? ?? '',
        reason: json['reason'] as String?,
        deletedBy: json['deleted_by'] as String? ?? 'agent',
        deletedAt: json['deleted_at'] as String? ?? '',
        rows: json['rows'] as int? ?? 1,
      );
}

/// A restore the bot refused (already restored, conflict with current data).
/// [message] is French and GM-readable, shown as is.
class TrashRestoreException implements Exception {
  final String message;
  const TrashRestoreException(this.message);
  @override
  String toString() => message;
}

/// HTTP client for the bot's trash routes (GET /trash, POST /trash/{id}/restore).
///
/// WHY through the bot and not raw SQL like the agent-memory screen: the
/// restore walks the FK graph and re-inserts a whole snapshot in one deferred-FK
/// transaction — that logic lives once, in Python (bot/trash.py).
class TrashService {
  final String _baseUrl;

  TrashService({int port = AppConstants.botDefaultPort})
      : _baseUrl = 'http://127.0.0.1:$port';

  /// Items still restorable, newest first. Throws if the bot is unreachable.
  Future<List<TrashItem>> listItems() async {
    final resp = await http
        .get(Uri.parse('$_baseUrl/trash'))
        .timeout(const Duration(seconds: 10));
    if (resp.statusCode != 200) {
      throw Exception('Corbeille indisponible (${resp.statusCode})');
    }
    final data = jsonDecode(resp.body) as Map<String, dynamic>;
    return (data['items'] as List? ?? [])
        .cast<Map<String, dynamic>>()
        .map(TrashItem.fromJson)
        .toList();
  }

  /// GM delete from the app: move row [id] of [table] to the trash
  /// (POST /trash/delete). Returns (trashId, label). Throws with the bot's
  /// message if refused, or if the bot is unreachable — the row is then
  /// left untouched (never deleted without its copy).
  Future<({int trashId, String label})> moveToTrash(String table, int id) async {
    final resp = await http
        .post(Uri.parse('$_baseUrl/trash/delete'),
            headers: {'Content-Type': 'application/json'},
            body: jsonEncode({'table': table, 'id': id}))
        .timeout(const Duration(seconds: 60));
    final data = jsonDecode(resp.body) as Map<String, dynamic>;
    if (resp.statusCode != 200) {
      throw Exception(data['error'] ?? 'erreur ${resp.statusCode}');
    }
    return (trashId: data['trash_id'] as int, label: data['label'] as String? ?? '');
  }

  /// Restore [id]. Returns the restored item's label; throws
  /// [TrashRestoreException] with the bot's explanation on a refused restore.
  Future<String> restore(int id) async {
    final resp = await http
        .post(Uri.parse('$_baseUrl/trash/$id/restore'))
        .timeout(const Duration(seconds: 30));
    final data = jsonDecode(resp.body) as Map<String, dynamic>;
    if (resp.statusCode == 200) return data['label'] as String? ?? '';
    throw TrashRestoreException(
        data['error'] as String? ?? 'Restauration impossible (${resp.statusCode}).');
  }
}
