import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../core/constants/app_constants.dart';
import '../services/chat_service.dart';
import '../services/chat_sessions_service.dart';
import 'chat_sessions_provider.dart' show chatSessionsServiceProvider;

// Re-export so consumers only need to import this file
export '../services/chat_service.dart' show ToolCallInfo;

// ---------------------------------------------------------------------------
// Model
// ---------------------------------------------------------------------------

enum ChatRole { user, assistant }

/// Distinguishes regular text messages from compaction summary blocks.
/// `resume` only exists in sessions written by <= 0.2.5 (the old 2-tier
/// compaction); it is still loaded and displayed, never produced anymore.
enum MessageType { text, compress, resume }

class ChatMessage {
  final ChatRole role;
  final String content;
  final DateTime timestamp;
  /// Type of message — text (default), compress (summary), or resume (merged summaries).
  final MessageType messageType;
  /// Tool calls made by the agent while generating this message (assistant only).
  final List<ToolCallInfo> toolCalls;
  /// Claude thinking blocks emitted during this turn.
  final List<String> thinkingBlocks;
  /// Whether visible reasoning was requested for this turn. Lets the UI tell
  /// "empty because not asked for" from "empty because the model answered
  /// directly" — the strong models (opus-4-8, sonnet-5) reason adaptively and emit
  /// nothing on trivial questions, which without this reads as a broken toggle.
  final bool thinkingRequested;

  const ChatMessage({
    required this.role,
    required this.content,
    required this.timestamp,
    this.messageType = MessageType.text,
    this.toolCalls = const [],
    this.thinkingBlocks = const [],
    this.thinkingRequested = false,
  });

  /// Create a copy with additional fields appended (used during streaming).
  ChatMessage copyAppending({
    String? content,
    ToolCallInfo? toolCall,
    String? thinkingBlock,
  }) {
    return ChatMessage(
      role: role,
      content: content ?? this.content,
      timestamp: timestamp,
      messageType: messageType,
      toolCalls: toolCall != null ? [...toolCalls, toolCall] : toolCalls,
      thinkingBlocks: thinkingBlock != null
          ? [...thinkingBlocks, thinkingBlock]
          : thinkingBlocks,
      thinkingRequested: thinkingRequested,
    );
  }
}

/// A tool call that's started but not yet resolved (spinner in UI).
class PendingToolCall {
  final String name;
  final String inputSummary;

  const PendingToolCall({required this.name, required this.inputSummary});
}

class ChatState {
  final List<ChatMessage> messages;
  final bool loading;
  final String? error;
  final String? sessionId;
  /// Tool calls currently in progress (shown with spinner).
  final List<PendingToolCall> pendingTools;
  /// Messages typed while the LLM was busy — will be fused and sent after.
  final List<String> messageQueue;
  /// Cumulative token usage across the entire session (not reset between turns).
  /// inputTokens = last reported input (context size), outputTokens = cumulative output.
  final int inputTokens;
  final int outputTokens;
  /// Session-wide cumulative total (sum of all rounds' input+output).
  final int sessionTotalTokens;
  /// Active session name + tags (displayed in AppBar)
  final String sessionName;
  final List<String> sessionTags;

  const ChatState({
    this.messages = const [],
    this.loading = false,
    this.error,
    this.sessionId,
    this.pendingTools = const [],
    this.messageQueue = const [],
    this.inputTokens = 0,
    this.outputTokens = 0,
    this.sessionTotalTokens = 0,
    this.sessionName = '',
    this.sessionTags = const [],
  });

  ChatState copyWith({
    List<ChatMessage>? messages,
    bool? loading,
    String? error,
    String? sessionId,
    List<PendingToolCall>? pendingTools,
    List<String>? messageQueue,
    int? inputTokens,
    int? outputTokens,
    int? sessionTotalTokens,
    String? sessionName,
    List<String>? sessionTags,
    bool clearError = false,
    bool clearSession = false,
  }) {
    return ChatState(
      messages: messages ?? this.messages,
      loading: loading ?? this.loading,
      error: clearError ? null : (error ?? this.error),
      sessionId: clearSession
          ? null
          : (sessionId ?? this.sessionId),
      pendingTools: pendingTools ?? this.pendingTools,
      messageQueue: messageQueue ?? this.messageQueue,
      inputTokens: inputTokens ?? this.inputTokens,
      outputTokens: outputTokens ?? this.outputTokens,
      sessionTotalTokens: sessionTotalTokens ?? this.sessionTotalTokens,
      sessionName: sessionName ?? this.sessionName,
      sessionTags: sessionTags ?? this.sessionTags,
    );
  }
}

// ---------------------------------------------------------------------------
// Provider
// ---------------------------------------------------------------------------

final chatServiceProvider = Provider<ChatService>(
  (_) => ChatService(port: AppConstants.botDefaultPort),
);

/// Persists the input field text across navigation — survives ChatScreen rebuild.
/// Cleared on send and when the active session changes.
final chatInputTextProvider = StateProvider<String>((ref) => '');

final chatProvider = StateNotifierProvider<ChatNotifier, ChatState>(
  (ref) => ChatNotifier(
    ref.watch(chatServiceProvider),
    ref.watch(chatSessionsServiceProvider),
  ),
);

/// Models the etheryale proxy currently serves + the default (model picker).
final chatModelsProvider = FutureProvider<ChatModels>(
  (ref) => ref.watch(chatServiceProvider).fetchModels(),
);

/// Currently selected model (null = use the bot's configured default).
final selectedModelProvider = StateProvider<String?>((ref) => null);

/// Currently selected reasoning effort (null = use the bot's configured default).
final selectedEffortProvider = StateProvider<String?>((ref) => null);

/// Whether to ask the agent for a readable reasoning summary.
///
/// Off by default: it costs nothing to request, but the newest opus models fill
/// the summary only sporadically, so leaving it on would show an empty panel more
/// often than not. The classic models (sonnet-4-6, haiku) stream thinking anyway.
final showThinkingProvider = StateProvider<bool>((ref) => false);

class ChatNotifier extends StateNotifier<ChatState> {
  final ChatService _service;
  final ChatSessionsService _sessionsService;
  bool _cancelled = false; // set to true to silently ignore incoming events
  String? _model; // per-request model override, set from the picker
  String? _effort; // per-request reasoning effort, set from the effort picker
  bool _showThinking = false; // ask for a readable reasoning summary

  ChatNotifier(this._service, this._sessionsService) : super(const ChatState());

  /// Set the model used for subsequent sends (from the model picker dropdown).
  void setModel(String? model) => _model = model;

  /// Set the reasoning effort for subsequent sends (from the effort dropdown).
  void setEffort(String? effort) => _effort = effort;

  /// Toggle whether subsequent sends ask for a visible reasoning summary.
  void setShowThinking(bool show) => _showThinking = show;

  /// Send a user message and stream the agent's response events.
  ///
  /// If the LLM is busy, the message is queued and will be fused with other
  /// queued messages when the current turn finishes.
  Future<void> send(String message) async {
    final trimmed = message.trim();
    if (trimmed.isEmpty) return;

    // LLM is busy → queue the message (shown as faded bubble)
    if (state.loading) {
      state = state.copyWith(messageQueue: [...state.messageQueue, trimmed]);
      return;
    }

    await _sendImmediate(trimmed);
  }

  Future<void> _sendImmediate(String message) async {
    _cancelled = false;

    // Append user message immediately
    final userMsg = ChatMessage(
      role: ChatRole.user,
      content: message,
      timestamp: DateTime.now(),
    );
    state = state.copyWith(
      messages: [...state.messages, userMsg],
      loading: true,
      clearError: true,
      pendingTools: [],
      messageQueue: [],
    );

    // Prepare a partial assistant message that we'll build up incrementally
    final toolCalls = <ToolCallInfo>[];
    final thinkingBlocks = <String>[];
    String responseText = '';

    try {
      final stream = _service.sendMessageStream(
        message,
        sessionId: state.sessionId,
        model: _model,
        effort: _effort,
        showThinking: _showThinking,
      );

      await for (final event in stream) {
        // Cancelled — drain the stream silently without updating UI
        if (_cancelled) continue;

        switch (event) {
          case ToolStartEvent():
            state = state.copyWith(
              pendingTools: [
                ...state.pendingTools,
                PendingToolCall(
                  name: event.name,
                  inputSummary: event.inputSummary,
                ),
              ],
            );

          case ToolResultEvent():
            toolCalls.add(event.toolCall);
            final pending = state.pendingTools
                .where((p) => p.name != event.toolCall.name)
                .toList();
            _updateAssistantMessage(responseText, toolCalls, thinkingBlocks);
            state = state.copyWith(pendingTools: pending);

          case ThinkingEvent():
            thinkingBlocks.add(event.content);
            _updateAssistantMessage(responseText, toolCalls, thinkingBlocks);

          case UsageEvent():
            // API tokens — for cost tracking only, not displayed in badge
            state = state.copyWith(
              outputTokens: event.outputTokens,
            );

          case ContextEstimateEvent():
            // Local estimate (chars/4) — replaces API tokens for the badge display.
            // Shows what Claude actually receives after compression.
            state = state.copyWith(
              inputTokens: event.compressedTokens,
            );

          case TextDeltaEvent():
            // Live token — append and re-render the in-progress bubble.
            responseText += event.chunk;
            _updateAssistantMessage(responseText, toolCalls, thinkingBlocks);

          case TextEvent():
            // Authoritative final content (supersedes accumulated deltas).
            responseText = event.content;
            _updateAssistantMessage(responseText, toolCalls, thinkingBlocks);

          case CompressEvent():
            // Append compress block as a special system message
            state = state.copyWith(
              messages: [
                ...state.messages,
                ChatMessage(
                  role: ChatRole.assistant,
                  content: event.content,
                  timestamp: DateTime.now(),
                  messageType: MessageType.compress,
                ),
              ],
            );

          case DoneEvent():
            state = state.copyWith(
              loading: false,
              sessionId: event.sessionId,
              sessionName: event.sessionName.isNotEmpty
                  ? event.sessionName
                  : state.sessionName,
              sessionTags: event.sessionTags.isNotEmpty
                  ? event.sessionTags
                  : state.sessionTags,
              pendingTools: [],
            );

          case ErrorEvent():
            state = state.copyWith(
              loading: false,
              error: event.message,
              pendingTools: [],
            );
        }
      }

      // Safety: if stream ended without DoneEvent
      if (state.loading) {
        state = state.copyWith(loading: false, pendingTools: []);
      }
    } catch (_) {
      // Swallow connection errors (e.g. ClientException during cancel drain)
      if (state.loading) {
        state = state.copyWith(loading: false, pendingTools: [], messageQueue: []);
      }
    }

    // Drain the queue: fuse all pending messages into one and send
    if (!_cancelled) {
      final queue = state.messageQueue;
      if (queue.isNotEmpty) {
        final fused = queue.join('\n');
        state = state.copyWith(messageQueue: []);
        await _sendImmediate(fused);
      }
    }
    _cancelled = false;
  }

  /// Cancel: pop last queued message, or signal to ignore the ongoing LLM response.
  ///
  /// Does NOT close the HTTP connection (avoids ClientException).
  /// Sets _cancelled = true so incoming events are silently drained.
  /// Adds an "Annulé" indicator message instead of removing the user message.
  void cancelLast() {
    if (state.messageQueue.isNotEmpty) {
      // Remove last queued message
      final newQueue = [...state.messageQueue]..removeLast();
      state = state.copyWith(messageQueue: newQueue);
      return;
    }
    if (state.loading) {
      _cancelled = true;
      // Add "Annulé" indicator as assistant message
      final cancelMsg = ChatMessage(
        role: ChatRole.assistant,
        content: '_Action annulée._',
        timestamp: DateTime.now(),
      );
      // Remove any partial assistant message first
      final msgs = [...state.messages];
      if (msgs.isNotEmpty && msgs.last.role == ChatRole.assistant) {
        msgs.removeLast();
      }
      state = state.copyWith(
        messages: [...msgs, cancelMsg],
        loading: false,
        pendingTools: [],
        messageQueue: [],
        clearError: true,
      );
    }
  }

  /// Update or append the in-progress assistant message at the end of the list.
  void _updateAssistantMessage(
    String content,
    List<ToolCallInfo> toolCalls,
    List<String> thinkingBlocks,
  ) {
    final msgs = [...state.messages];
    final assistantMsg = ChatMessage(
      role: ChatRole.assistant,
      content: content,
      timestamp: DateTime.now(),
      toolCalls: List.unmodifiable(toolCalls),
      thinkingBlocks: List.unmodifiable(thinkingBlocks),
      // Stamp whether reasoning was asked for THIS turn, so the bubble can show a
      // "answered directly" note when an adaptive model emits no thinking.
      thinkingRequested: _showThinking,
    );

    // Replace or append the assistant message
    if (msgs.isNotEmpty && msgs.last.role == ChatRole.assistant) {
      msgs[msgs.length - 1] = assistantMsg;
    } else {
      msgs.add(assistantMsg);
    }
    state = state.copyWith(messages: msgs);
  }

  /// Manually compact the active session ("Compacter" button).
  ///
  /// WHAT: asks the bot to fold the older history into one rolling summary.
  /// WHY here: the bot does all the work (it owns the history); the notifier
  /// only mirrors the result — a compress bubble + the new context size.
  /// Returns the bot's report for the UI to display, or null when there is no
  /// session yet or a turn is in flight (compacting mid-turn would race the
  /// turn's own persistence). Throws if the bot is unreachable.
  Future<CompactionResult?> compactNow() async {
    final sessionId = state.sessionId;
    if (sessionId == null || state.loading) return null;
    final result = await _sessionsService.compactSession(sessionId);
    if (result.compacted) {
      state = state.copyWith(
        messages: [
          ...state.messages,
          ChatMessage(
            role: ChatRole.assistant,
            content: result.summary ?? '',
            timestamp: DateTime.now(),
            messageType: MessageType.compress,
          ),
        ],
        inputTokens: result.tokensAfter,
      );
    }
    return result;
  }

  /// Start a fresh session (clears history and creates new session in DB).
  /// This is async but we fire-and-forget since the UI doesn't wait.
  Future<void> newSession() async {
    _service.cancel();
    state = const ChatState();

    // Create new session in the backend
    try {
      final sessionId = await _sessionsService.createSession('New Session');
      state = state.copyWith(sessionId: sessionId, sessionName: 'New Session', sessionTags: []);
    } catch (e) {
      // Silently fail — user can still chat without a saved session
    }
  }

  /// Set the current session ID and load its message history from the backend.
  ///
  /// Clears the current chat view immediately, then populates it with the
  /// session's stored messages. Silently falls back to an empty view on error
  /// (e.g. bot not running).
  Future<void> setSessionId(
    String sessionId, {
    String? name,
    List<String>? tags,
  }) async {
    // Clear immediately so the UI shows a clean slate while loading
    state = state.copyWith(
      sessionId: sessionId,
      messages: [],
      clearError: true,
      sessionName: name ?? '',
      sessionTags: tags ?? const [],
    );

    // If name not provided, fetch it from the sessions list
    if (name == null || name.isEmpty) {
      try {
        final sessions = await _sessionsService.listSessions();
        final match = sessions.where((s) => s.sessionId == sessionId).firstOrNull;
        if (match != null) {
          state = state.copyWith(
            sessionName: match.name,
            sessionTags: match.tags,
          );
        }
      } catch (_) {}
    }

    try {
      final rawMessages = await _sessionsService.getSessionMessages(sessionId);

      final chatMessages = rawMessages.map((m) {
        // Rebuild tool calls from the persisted JSON
        final toolCallsRaw = m['tool_calls'] as List? ?? [];
        final toolCalls = toolCallsRaw
            .cast<Map<String, dynamic>>()
            .map(ToolCallInfo.fromJson)
            .toList();

        // Map backend message_type to Flutter enum
        final rawType = m['message_type'] as String? ?? 'text';
        final messageType = switch (rawType) {
          'compress' => MessageType.compress,
          'resume' => MessageType.resume,
          _ => MessageType.text,
        };

        return ChatMessage(
          role: (m['role'] as String?) == 'user' ? ChatRole.user : ChatRole.assistant,
          content: m['content'] as String? ?? '',
          timestamp: DateTime.tryParse(m['created_at'] as String? ?? '') ?? DateTime.now(),
          messageType: messageType,
          toolCalls: toolCalls,
          // Thinking blocks are not persisted — they're transient during streaming
        );
      }).toList();

      state = state.copyWith(messages: chatMessages);

      // Fetch context size estimate — same pipeline as LLM send
      try {
        final estimate = await _sessionsService.getContextSize(sessionId);
        state = state.copyWith(inputTokens: estimate);
      } catch (_) {
        // Non-critical — badge just won't show until first message
      }
    } catch (_) {
      // Silently ignore — the session ID is still set, history just won't show
    }
  }

  /// Copie le contenu d'un message dans le presse-papier.
  void copyMessage(int index) {
    if (index < 0 || index >= state.messages.length) return;
    final msg = state.messages[index];
    Clipboard.setData(ClipboardData(text: msg.content));
  }

  /// Copie toute la conversation (depuis [fromIndex]) en texte brut.
  ///
  /// Format : "User:\n...\n\nAssistant:\n...\n\n..."
  void copyConversationFrom(int fromIndex) {
    if (fromIndex < 0) fromIndex = 0;
    final msgs = state.messages.sublist(fromIndex);
    final buffer = StringBuffer();
    for (final m in msgs) {
      buffer.write(m.role == ChatRole.user ? 'User:\n' : 'Assistant:\n');
      buffer.writeln(m.content);
      buffer.writeln();
    }
    Clipboard.setData(ClipboardData(text: buffer.toString().trimRight()));
  }

  /// Copie toute la conversation depuis le début.
  void copyConversation() => copyConversationFrom(0);

  /// Supprime le message à l'index donné et tous les suivants.
  ///
  /// Mise à jour immédiate de l'UI, puis persiste la suppression
  /// via DELETE /messages?from_order=index sur le bot.
  Future<void> deleteMessageFrom(int index) async {
    if (index < 0 || index >= state.messages.length) return;
    final sessionId = state.sessionId;

    // Mise à jour immédiate de l'UI
    state = state.copyWith(messages: state.messages.sublist(0, index));

    // Persister en DB
    if (sessionId != null) {
      await _sessionsService.deleteMessages(sessionId, index);
    }
  }

  /// Retry : retrouve le dernier message user avant [index], supprime depuis
  /// cet index user (inclus) — ce qui supprime aussi l'assistant — puis relance.
  ///
  /// On supprime depuis l'index user et pas depuis [index] pour éviter que
  /// _sendImmediate re-ajoute le user message en doublon (le msg original
  /// serait encore là sinon).
  Future<void> retryMessage(int index) async {
    if (index < 0 || index >= state.messages.length) return;

    // Trouver le dernier message user avant cet index (ou à cet index)
    int? userIndex;
    for (int i = index; i >= 0; i--) {
      if (state.messages[i].role == ChatRole.user) {
        userIndex = i;
        break;
      }
    }
    if (userIndex == null) return;

    final lastUserMessage = state.messages[userIndex].content;

    // Supprimer depuis le user message (inclus) — évite le doublon
    await deleteMessageFrom(userIndex);

    // Relancer : _sendImmediate ajoute le user message dans l'UI
    await _sendImmediate(lastUserMessage);
  }

  /// Duplique la session courante et switche vers la copie.
  ///
  /// Retourne le nouveau session_id, ou null si bot offline / pas de session.
  Future<String?> duplicateCurrentSession() async {
    final sessionId = state.sessionId;
    if (sessionId == null) return null;
    final newId = await _sessionsService.duplicateSession(sessionId);
    if (newId != null) await setSessionId(newId);
    return newId;
  }

  /// Duplique la session courante puis tronque la copie à partir de [fromIndex].
  ///
  /// Utile pour "fork" la conversation à un point précis. Switche vers la copie.
  Future<String?> duplicateCurrentSessionFrom(int fromIndex) async {
    final sessionId = state.sessionId;
    if (sessionId == null) return null;
    final newId = await _sessionsService.duplicateSession(sessionId);
    if (newId == null) return null;
    // Tronquer tout ce qui suit fromIndex dans la nouvelle session.
    // On passe fromIndex+1 pour garder le message cliqué lui-même.
    await _sessionsService.deleteMessages(newId, fromIndex + 1);
    await setSessionId(newId);
    return newId;
  }

  /// Edit : met à jour le contenu d'un message user et relance l'agent.
  ///
  /// Supprime depuis [index] dans l'UI + DB, puis relance avec [newContent].
  /// Ne fonctionne que sur les messages user (rôle vérifié).
  Future<void> editMessage(int index, String newContent) async {
    if (index < 0 || index >= state.messages.length) return;
    if (state.messages[index].role != ChatRole.user) return;
    final sessionId = state.sessionId;

    // Supprimer depuis index (inclus) dans l'UI + DB
    state = state.copyWith(messages: state.messages.sublist(0, index));
    if (sessionId != null) {
      await _sessionsService.deleteMessages(sessionId, index);
    }

    // Relancer avec le nouveau contenu
    await _sendImmediate(newContent);
  }
}
