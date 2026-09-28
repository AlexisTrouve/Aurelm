import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../providers/database_provider.dart';
import '../../providers/trash_provider.dart';

/// The ONE way the app deletes game data: through the bot's trash.
///
/// WHAT: moves row [id] of [table] to the trash (bot/trash.py snapshots it with
/// everything its FK cascade takes down), refreshes every Drift-watched screen,
/// and shows "Mis à la corbeille : …" with an "Annuler" action that restores it.
/// WHY through the bot: the snapshot/restore logic exists once, in Python; a
/// Dart copy would drift from it. The write happens on the bot's connection,
/// so Drift is not notified by itself — hence markTablesUpdated(allTables).
/// HOW: the ProviderContainer is captured up front — the calling widget may be
/// gone when "Annuler" is pressed (e.g. a civ delete navigates away).
/// Returns false (and says why) if the bot refused or is unreachable; the row
/// is then untouched.
/// E2E key of the report: `trash-moved-report`.
Future<bool> moveToTrash(BuildContext context,
    {required String table, required int id}) async {
  final container = ProviderScope.containerOf(context, listen: false);
  final messenger = ScaffoldMessenger.maybeOf(context);
  final service = container.read(trashServiceProvider);

  void refresh() {
    final db = container.read(databaseProvider);
    db?.markTablesUpdated(db.allTables);
    container.invalidate(trashItemsProvider);
  }

  final ({int trashId, String label}) moved;
  try {
    moved = await service.moveToTrash(table, id);
  } catch (e) {
    messenger?.showSnackBar(SnackBar(
      content: Text('Suppression impossible : ${e.toString().replaceFirst('Exception: ', '')}'),
    ));
    return false;
  }
  refresh();
  messenger?.showSnackBar(SnackBar(
    key: const ValueKey('trash-moved-report'),
    content: Text('Mis à la corbeille : ${moved.label}'),
    duration: const Duration(seconds: 8),
    action: SnackBarAction(
      label: 'Annuler',
      onPressed: () async {
        try {
          await service.restore(moved.trashId);
          refresh();
        } catch (e) {
          messenger.showSnackBar(SnackBar(content: Text('$e')));
        }
      },
    ),
  ));
  return true;
}
