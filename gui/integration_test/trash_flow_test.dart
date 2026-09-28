// E2E for the Corbeille screen — the GM's one-click undo of an agent delete.
//
// WHY: the trash is the safety net that makes letting the agent delete data
// acceptable. It only counts if clicking "Restaurer" really restores and the
// item really leaves the list — asserted here on the rendered widget tree with
// real taps. Only the network boundary (TrashService) is faked; the screen,
// its provider and the refresh-after-restore wiring are real.
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';

import 'package:aurelm_gui/data/repositories/agent_memory_repository.dart';
import 'package:aurelm_gui/providers/agent_memory_provider.dart';
import 'package:aurelm_gui/providers/database_provider.dart';
import 'package:aurelm_gui/providers/trash_provider.dart';
import 'package:aurelm_gui/screens/settings/agent_memory_screen.dart';
import 'package:aurelm_gui/screens/settings/trash_screen.dart';
import 'package:aurelm_gui/services/trash_service.dart';

/// In-memory stand-in for the bot's /trash routes.
class _FakeTrashService extends TrashService {
  _FakeTrashService(this.items, {this.refuse = const {}}) : super(port: 0);

  final List<TrashItem> items;
  /// Ids whose restore the "bot" refuses, with its message.
  final Map<int, String> refuse;
  final List<int> restored = [];
  /// (table, id) of every GM delete the app routed through the trash.
  final List<(String, int)> moved = [];

  @override
  Future<({int trashId, String label})> moveToTrash(String table, int id) async {
    moved.add((table, id));
    items.insert(0, _item(90 + moved.length, 'Mémoire « $table#$id »', kind: 'memory'));
    return (trashId: 90 + moved.length, label: 'Mémoire « bronze »');
  }

  @override
  Future<List<TrashItem>> listItems() async => List.of(items);

  @override
  Future<String> restore(int id) async {
    if (refuse.containsKey(id)) throw TrashRestoreException(refuse[id]!);
    restored.add(id);
    final item = items.firstWhere((i) => i.id == id);
    items.remove(item);
    return item.label;
  }
}

TrashItem _item(int id, String label, {String kind = 'entity', int rows = 1}) => TrashItem(
      id: id,
      kind: kind,
      label: label,
      deletedBy: 'agent',
      deletedAt: '2026-09-27 17:02:11',
      rows: rows,
      reason: 'doublon',
    );

Future<void> _settle(WidgetTester tester) async {
  for (var i = 0; i < 6; i++) {
    await tester.pump(const Duration(milliseconds: 60));
  }
}

Future<void> _boot(WidgetTester tester, _FakeTrashService fake) async {
  await tester.binding.setSurfaceSize(const Size(1200, 800));
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(ProviderScope(
    overrides: [trashServiceProvider.overrideWithValue(fake)],
    child: const MaterialApp(home: TrashScreen()),
  ));
  await _settle(tester);
}

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();

  testWidgets('empty trash says so', (tester) async {
    await _boot(tester, _FakeTrashService([]));
    expect(find.byKey(const ValueKey('trash-empty')), findsOneWidget);
  });

  testWidgets('lists items with what each delete took down', (tester) async {
    await _boot(tester, _FakeTrashService([
      _item(4, 'Entité « Argile Vivante » (Confluence)', rows: 6),
      _item(3, 'Note #500 « Rappel »', kind: 'note'),
    ]));
    expect(find.byKey(const ValueKey('trash-item-4')), findsOneWidget);
    expect(find.byKey(const ValueKey('trash-item-3')), findsOneWidget);
    expect(find.textContaining('+5 lié(s)'), findsOneWidget,
        reason: 'the GM sees how much a delete took down');
  });

  testWidgets('clicking Restaurer restores and removes the item', (tester) async {
    final fake = _FakeTrashService([
      _item(4, 'Entité « Argile Vivante » (Confluence)'),
      _item(3, 'Note #500 « Rappel »', kind: 'note'),
    ]);
    await _boot(tester, fake);

    await tester.tap(find.byKey(const ValueKey('trash-restore-4')));
    await _settle(tester);

    expect(fake.restored, [4], reason: 'the button must call restore(4)');
    expect(find.byKey(const ValueKey('trash-item-4')), findsNothing,
        reason: 'a restored item leaves the list (list refreshed)');
    expect(find.byKey(const ValueKey('trash-item-3')), findsOneWidget);
    expect(find.textContaining('Restauré : Entité « Argile Vivante »'), findsOneWidget);
  });

  testWidgets('a refused restore shows the bot explanation and keeps the item',
      (tester) async {
    final fake = _FakeTrashService(
      [_item(4, 'Entité « Caste du Feu » (Confluence)')],
      refuse: {4: 'Restauration impossible (conflit avec les données actuelles).'},
    );
    await _boot(tester, fake);

    await tester.tap(find.byKey(const ValueKey('trash-restore-4')));
    await _settle(tester);

    expect(fake.restored, isEmpty);
    expect(find.byKey(const ValueKey('trash-item-4')), findsOneWidget,
        reason: 'a refused restore changes nothing');
    expect(find.textContaining('conflit'), findsOneWidget);
  });

  testWidgets('a GM delete in the app goes to the trash and "Annuler" restores it',
      (tester) async {
    final fake = _FakeTrashService([]);
    await tester.binding.setSurfaceSize(const Size(1200, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    const mem = AgentMemory(
      id: 42, memKey: 'bronze', description: 'd', content: 'Pas de bronze avant T20',
      civId: null, civName: null, memType: 'fact', sourceTurn: null,
      active: true, updatedAt: '2026-09-27',
    );
    await tester.pumpWidget(ProviderScope(
      overrides: [
        trashServiceProvider.overrideWithValue(fake),
        agentMemoryProvider.overrideWith((ref) async => [mem]),
        databaseProvider.overrideWithValue(null), // no DB: nothing to refresh
      ],
      child: const MaterialApp(home: AgentMemoryScreen()),
    ));
    await _settle(tester);

    await tester.tap(find.byTooltip('Supprimer'));
    await _settle(tester);
    expect(find.textContaining('corbeille'), findsOneWidget,
        reason: 'the confirm dialog says it goes to the trash');
    await tester.tap(find.widgetWithText(FilledButton, 'Supprimer'));
    await _settle(tester);

    expect(fake.moved, [('agent_memory', 42)],
        reason: 'the delete must go through the trash, not a direct DELETE');
    expect(find.byKey(const ValueKey('trash-moved-report')), findsOneWidget);

    await tester.tap(find.text('Annuler'));
    await _settle(tester);
    expect(fake.restored, [91], reason: '"Annuler" restores the trash item');
  });
}
