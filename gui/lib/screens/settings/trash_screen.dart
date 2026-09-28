import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../providers/trash_provider.dart';

/// Corbeille — every game-data delete (by the agent or by the GM in the app),
/// restorable in one click.
///
/// WHAT: lists the trash items still restorable (newest first) with what each
/// delete took down with it, and a "Restaurer" button per item.
/// WHY a screen and not only the agent's restoreData tool: the trash is the
/// GM's safety net against an agent mistake — it must work without asking the
/// agent (and without trusting it) to undo itself.
/// E2E keys: `trash-item-<id>`, `trash-restore-<id>`, `trash-empty`.
class TrashScreen extends ConsumerWidget {
  const TrashScreen({super.key});

  static const _kindLabels = {
    'entity': 'Entité',
    'alias': 'Alias',
    'entityRelation': 'Relation',
    'subject': 'Sujet',
    'note': 'Note',
    'civRelation': 'Relation entre civs',
    'civAlias': 'Alias de civ',
    'civilization': 'Civilisation',
    'memory': "Mémoire de l'agent",
  };

  static const _kindIcons = {
    'entity': Icons.category_outlined,
    'alias': Icons.label_outline,
    'entityRelation': Icons.share_outlined,
    'subject': Icons.forum_outlined,
    'note': Icons.sticky_note_2_outlined,
    'civRelation': Icons.handshake_outlined,
    'civAlias': Icons.flag_outlined,
    'civilization': Icons.public,
    'memory': Icons.psychology_outlined,
  };

  Future<void> _restore(BuildContext context, WidgetRef ref, TrashItem item) async {
    final messenger = ScaffoldMessenger.of(context);
    String text;
    try {
      final label = await ref.read(trashServiceProvider).restore(item.id);
      text = 'Restauré : $label';
    } on TrashRestoreException catch (e) {
      text = e.message;
    } catch (_) {
      text = 'Restauration impossible : bot injoignable.';
    }
    ref.invalidate(trashItemsProvider);
    messenger.showSnackBar(SnackBar(
      key: const ValueKey('trash-restore-report'),
      content: Text(text),
    ));
  }

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final items = ref.watch(trashItemsProvider);
    return Scaffold(
      appBar: AppBar(
        title: const Text('Corbeille'),
        actions: [
          IconButton(
            icon: const Icon(Icons.refresh),
            tooltip: 'Actualiser',
            onPressed: () => ref.invalidate(trashItemsProvider),
          ),
        ],
      ),
      body: items.when(
        loading: () => const Center(child: CircularProgressIndicator()),
        error: (e, _) => Center(
          child: Padding(
            padding: const EdgeInsets.all(24),
            child: Text(
              'Corbeille indisponible — le bot doit être démarré.\n$e',
              textAlign: TextAlign.center,
            ),
          ),
        ),
        data: (list) {
          if (list.isEmpty) {
            return const Center(
              key: ValueKey('trash-empty'),
              child: Text('La corbeille est vide.'),
            );
          }
          return ListView.separated(
            padding: const EdgeInsets.all(16),
            itemCount: list.length,
            separatorBuilder: (_, __) => const SizedBox(height: 8),
            itemBuilder: (context, i) {
              final item = list[i];
              final kind = _kindLabels[item.kind] ?? item.kind;
              final linked = item.rows > 1 ? ' · +${item.rows - 1} lié(s)' : '';
              final date = item.deletedAt.length >= 16
                  ? item.deletedAt.substring(0, 16).replaceFirst('T', ' ')
                  : item.deletedAt;
              return Card(
                key: ValueKey('trash-item-${item.id}'),
                child: ListTile(
                  leading: Icon(_kindIcons[item.kind] ?? Icons.delete_outline),
                  title: Text(item.label),
                  subtitle: Text(
                    '#${item.id} · $kind · $date · par ${item.deletedBy}$linked'
                    '${item.reason != null && item.reason!.isNotEmpty ? '\n${item.reason}' : ''}',
                  ),
                  isThreeLine: item.reason != null && item.reason!.isNotEmpty,
                  trailing: FilledButton.tonalIcon(
                    key: ValueKey('trash-restore-${item.id}'),
                    icon: const Icon(Icons.restore, size: 18),
                    label: const Text('Restaurer'),
                    onPressed: () => _restore(context, ref, item),
                  ),
                ),
              );
            },
          );
        },
      ),
    );
  }
}
