import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../core/constants/app_constants.dart';
import '../services/trash_service.dart';

export '../services/trash_service.dart' show TrashItem, TrashRestoreException;

/// The bot's trash routes. Overridden in tests with a fake.
final trashServiceProvider = Provider<TrashService>(
  (_) => TrashService(port: AppConstants.botDefaultPort),
);

/// Restorable trash items. Fetched, not streamed — call
/// `ref.invalidate(trashItemsProvider)` after a restore to refresh.
final trashItemsProvider = FutureProvider<List<TrashItem>>((ref) {
  return ref.watch(trashServiceProvider).listItems();
});
