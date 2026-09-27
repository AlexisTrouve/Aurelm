// CompactionResult.userMessage — the one-line report shown after "Compacter".
//
// WHY: every no-op reason the bot can return (bot/server.py _compact_session)
// must get its own French explanation; an unmapped reason fell through to the
// generic "Compaction non effectuée.", which tells the GM nothing
// (underThreshold was missing — flagged by an independent code review 26/09).
import 'package:flutter_test/flutter_test.dart';
import 'package:aurelm_gui/services/chat_sessions_service.dart';

CompactionResult _noop(String reason) => CompactionResult(
      compacted: false,
      reason: reason,
      tokensBefore: 100,
      tokensAfter: 100,
      messagesSummarized: 0,
    );

void main() {
  test('every bot no-op reason has a specific message', () {
    const reasons = [
      'underThreshold',
      'tooFewMessages',
      'summaryFailed',
      'wouldGrow',
      'concurrentPass',
      'agentUnavailable',
    ];
    for (final r in reasons) {
      expect(_noop(r).userMessage, isNot('Compaction non effectuée.'),
          reason: 'reason "$r" must be explained to the GM');
    }
  });

  test('a compaction reports tokens before -> after', () {
    const r = CompactionResult(
      compacted: true,
      tokensBefore: 45200,
      tokensAfter: 8100,
      messagesSummarized: 24,
    );
    expect(r.userMessage, contains('45.2k → 8.1k tokens'));
    expect(r.userMessage, contains('24 messages'));
  });
}
