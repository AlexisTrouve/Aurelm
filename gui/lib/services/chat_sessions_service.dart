import 'dart:convert';
import 'package:http/http.dart' as http;

import '../core/constants/app_constants.dart';

/// Session metadata (preview for list).
class ChatSessionPreview {
  final String sessionId;
  final String name;
  final int messageCount;
  final List<String> tags;
  final bool archived;
  final String createdAt;
  final String updatedAt;
  final String? lastMessage;

  ChatSessionPreview({
    required this.sessionId,
    required this.name,
    required this.messageCount,
    required this.tags,
    required this.archived,
    required this.createdAt,
    required this.updatedAt,
    this.lastMessage,
  });

  factory ChatSessionPreview.fromJson(Map<String, dynamic> json) {
    return ChatSessionPreview(
      sessionId: json['session_id'] as String? ?? '',
      name: json['name'] as String? ?? '',
      messageCount: json['message_count'] as int? ?? 0,
      tags: List<String>.from((json['tags'] as List?) ?? []),
      archived: json['archived'] as bool? ?? false,
      createdAt: json['created_at'] as String? ?? '',
      updatedAt: json['updated_at'] as String? ?? '',
      lastMessage: json['last_message'] as String?,
    );
  }
}

/// Report of one compaction pass (POST /chat/sessions/{id}/compact).
///
/// Mirrors the bot's `_compact_session` report. [compacted] false = no-op, with
/// [reason] one of: underThreshold, tooFewMessages, summaryFailed, wouldGrow,
/// concurrentPass, agentUnavailable — in every no-op case the conversation is
/// left untouched by the bot.
class CompactionResult {
  final bool compacted;
  final String? reason;
  final int tokensBefore;
  final int tokensAfter;
  final int messagesSummarized;
  final String? summary;

  const CompactionResult({
    required this.compacted,
    this.reason,
    required this.tokensBefore,
    required this.tokensAfter,
    required this.messagesSummarized,
    this.summary,
  });

  factory CompactionResult.fromJson(Map<String, dynamic> json) => CompactionResult(
        compacted: json['status'] == 'compacted',
        reason: json['reason'] as String?,
        tokensBefore: json['tokens_before'] as int? ?? 0,
        tokensAfter: json['tokens_after'] as int? ?? 0,
        messagesSummarized: json['messages_summarized'] as int? ?? 0,
        summary: json['summary'] as String?,
      );

  /// One-line French report for the GM (shown in a SnackBar).
  String get userMessage {
    String k(int t) => t < 1000 ? '$t' : '${(t / 1000).toStringAsFixed(1)}k';
    if (compacted) {
      return 'Conversation compactée : ${k(tokensBefore)} → ${k(tokensAfter)} tokens '
          '($messagesSummarized messages résumés)';
    }
    return switch (reason) {
      'underThreshold' =>
        'Rien à compacter : la conversation est sous le seuil automatique.',
      'tooFewMessages' => 'Rien à compacter : la conversation est encore courte.',
      'summaryFailed' => 'Le résumé a échoué — conversation conservée telle quelle.',
      'wouldGrow' => 'Compaction inutile : le résumé ne serait pas plus court.',
      'concurrentPass' => 'Une compaction est déjà en cours.',
      'agentUnavailable' => 'Agent indisponible (clé du proxy manquante ?).',
      _ => 'Compaction non effectuée.',
    };
  }
}

/// HTTP client for session management endpoints.
class ChatSessionsService {
  final int port;
  late final String _baseUrl;

  ChatSessionsService({this.port = AppConstants.botDefaultPort}) {
    _baseUrl = 'http://127.0.0.1:$port';
  }

  /// GET /chat/sessions — List all sessions.
  Future<List<ChatSessionPreview>> listSessions({
    bool archived = false,
    String? tagFilter,
  }) async {
    final uri = Uri.parse('$_baseUrl${AppConstants.botChatEndpoint}/sessions')
        .replace(queryParameters: {
      'archived': archived.toString(),
      if (tagFilter != null) 'tag': tagFilter,
    });

    try {
      final response = await http.get(uri).timeout(const Duration(seconds: 10));
      if (response.statusCode != 200) {
        throw Exception('Failed to list sessions: ${response.statusCode}');
      }

      final json = jsonDecode(response.body) as Map<String, dynamic>;
      final sessions = (json['sessions'] as List<dynamic>? ?? [])
          .cast<Map<String, dynamic>>()
          .map(ChatSessionPreview.fromJson)
          .toList();

      return sessions;
    } catch (e) {
      throw Exception('Error listing sessions: $e');
    }
  }

  /// POST /chat/sessions — Create a new session.
  Future<String> createSession(String name) async {
    final uri = Uri.parse('$_baseUrl${AppConstants.botChatEndpoint}/sessions');
    final body = jsonEncode({'name': name});

    try {
      final response = await http
          .post(
            uri,
            headers: {'Content-Type': 'application/json'},
            body: body,
          )
          .timeout(const Duration(seconds: 10));

      if (response.statusCode != 201) {
        throw Exception('Failed to create session: ${response.statusCode}');
      }

      final json = jsonDecode(response.body) as Map<String, dynamic>;
      return json['session_id'] as String? ?? '';
    } catch (e) {
      throw Exception('Error creating session: $e');
    }
  }

  /// POST /chat/sessions/{session_id}/rename — Rename a session.
  Future<void> renameSession(String sessionId, String newName) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/rename');
    final body = jsonEncode({'name': newName});

    try {
      final response = await http
          .post(
            uri,
            headers: {'Content-Type': 'application/json'},
            body: body,
          )
          .timeout(const Duration(seconds: 10));

      if (response.statusCode != 200) {
        throw Exception('Failed to rename session: ${response.statusCode}');
      }
    } catch (e) {
      throw Exception('Error renaming session: $e');
    }
  }

  /// POST /chat/sessions/{session_id}/archive — Archive/unarchive a session.
  Future<void> toggleArchive(String sessionId, bool archived) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/archive');
    final body = jsonEncode({'archived': archived});

    try {
      final response = await http
          .post(
            uri,
            headers: {'Content-Type': 'application/json'},
            body: body,
          )
          .timeout(const Duration(seconds: 10));

      if (response.statusCode != 200) {
        throw Exception('Failed to toggle archive: ${response.statusCode}');
      }
    } catch (e) {
      throw Exception('Error toggling archive: $e');
    }
  }

  /// DELETE /chat/sessions/{session_id} — Delete a session.
  Future<void> deleteSession(String sessionId) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId');

    try {
      final response =
          await http.delete(uri).timeout(const Duration(seconds: 10));

      if (response.statusCode != 200) {
        throw Exception('Failed to delete session: ${response.statusCode}');
      }
    } catch (e) {
      throw Exception('Error deleting session: $e');
    }
  }

  /// GET /chat/sessions/{session_id}/messages — Load full message history.
  ///
  /// Returns raw message maps from the backend. The caller ([ChatNotifier])
  /// is responsible for converting them into [ChatMessage] objects.
  Future<List<Map<String, dynamic>>> getSessionMessages(String sessionId) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/messages');

    try {
      final response = await http.get(uri).timeout(const Duration(seconds: 10));
      if (response.statusCode != 200) {
        throw Exception('Failed to load messages: ${response.statusCode}');
      }

      final data = jsonDecode(response.body) as Map<String, dynamic>;
      return List<Map<String, dynamic>>.from(data['messages'] as List? ?? []);
    } catch (e) {
      throw Exception('Error loading session messages: $e');
    }
  }

  /// GET /chat/sessions/{id}/context_size — Estimate context tokens.
  ///
  /// Uses the same pipeline as sending a message (build_llm_history ->
  /// compress -> estimate). Returns the compressed token count.
  Future<int> getContextSize(String sessionId) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/context_size');
    try {
      final response = await http.get(uri).timeout(const Duration(seconds: 5));
      if (response.statusCode != 200) return 0;
      final data = jsonDecode(response.body) as Map<String, dynamic>;
      return data['compressed_tokens'] as int? ?? 0;
    } catch (_) {
      return 0;
    }
  }

  /// POST /chat/sessions/{id}/compact — Manual compaction ("Compacter").
  ///
  /// Generous timeout: the bot waits for the summarizer model to answer.
  Future<CompactionResult> compactSession(String sessionId) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/compact');
    final response = await http.post(uri).timeout(const Duration(minutes: 3));
    if (response.statusCode != 200) {
      throw Exception('Compaction failed: ${response.statusCode}');
    }
    return CompactionResult.fromJson(
        jsonDecode(response.body) as Map<String, dynamic>);
  }

  /// POST /bot/reload-db — Hot-swap the active game database.
  ///
  /// Called from the settings screen when the user selects a new DB file.
  /// Silently succeeds if the bot is not running.
  Future<void> reloadDb(String dbPath) async {
    final uri = Uri.parse('$_baseUrl/bot/reload-db');

    final response = await http
        .post(
          uri,
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({'db_path': dbPath}),
        )
        .timeout(const Duration(seconds: 10));

    if (response.statusCode != 200) {
      throw Exception('Failed to reload db: ${response.statusCode}');
    }
  }

  /// POST /chat/sessions/{session_id}/tags — Add a tag to a session.
  Future<void> addTag(String sessionId, String tag) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/tags');
    final body = jsonEncode({'tag': tag});

    try {
      final response = await http
          .post(
            uri,
            headers: {'Content-Type': 'application/json'},
            body: body,
          )
          .timeout(const Duration(seconds: 10));

      if (response.statusCode != 200) {
        throw Exception('Failed to add tag: ${response.statusCode}');
      }
    } catch (e) {
      throw Exception('Error adding tag: $e');
    }
  }

  /// DELETE /chat/sessions/{session_id}/tags/{tag} — Remove a tag.
  Future<void> removeTag(String sessionId, String tag) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/tags/$tag');

    try {
      final response =
          await http.delete(uri).timeout(const Duration(seconds: 10));

      if (response.statusCode != 200) {
        throw Exception('Failed to remove tag: ${response.statusCode}');
      }
    } catch (e) {
      throw Exception('Error removing tag: $e');
    }
  }

  /// DELETE /chat/sessions/{id}/messages?from_order=N
  ///
  /// Truncates all messages at position >= fromOrder.
  /// Used by retryMessage and editMessage in ChatNotifier.
  Future<void> deleteMessages(String sessionId, int fromOrder) async {
    final uri = Uri.parse(
            '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/messages')
        .replace(queryParameters: {'from_order': fromOrder.toString()});
    try {
      await http.delete(uri).timeout(const Duration(seconds: 10));
    } catch (_) {}
  }

  /// POST /chat/sessions/{id}/messages/{order}/edit
  ///
  /// Updates the content of a message at position [order] in the DB.
  /// Used when the user edits a past message before resending.
  Future<void> editMessage(
      String sessionId, int order, String content) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/messages/$order/edit');
    try {
      await http
          .post(
            uri,
            headers: {'Content-Type': 'application/json'},
            body: jsonEncode({'content': content}),
          )
          .timeout(const Duration(seconds: 10));
    } catch (_) {}
  }

  /// POST /chat/sessions/{id}/duplicate
  ///
  /// Clones a session (all messages + tags) and returns the new session ID.
  /// Returns null on failure (bot offline or session not found).
  Future<String?> duplicateSession(String sessionId) async {
    final uri = Uri.parse(
        '$_baseUrl${AppConstants.botChatEndpoint}/sessions/$sessionId/duplicate');
    try {
      final response = await http.post(uri).timeout(const Duration(seconds: 10));
      if (response.statusCode == 201) {
        final data = jsonDecode(response.body) as Map<String, dynamic>;
        return data['session_id'] as String?;
      }
    } catch (_) {}
    return null;
  }
}
