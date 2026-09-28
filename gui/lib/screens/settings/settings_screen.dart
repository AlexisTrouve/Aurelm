import 'dart:io';

import 'package:flutter/material.dart';
import 'package:go_router/go_router.dart';

import 'update_section.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:file_picker/file_picker.dart';

import '../../core/constants/app_constants.dart';
import '../../providers/bot_provider.dart';
import '../../providers/database_provider.dart';
import '../../providers/settings_provider.dart';
import 'bot_config_section.dart';

class SettingsScreen extends ConsumerWidget {
  const SettingsScreen({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final dbPath = ref.watch(dbPathProvider);
    final themeMode = ref.watch(themeModeProvider);

    return Scaffold(
      appBar: AppBar(title: const Text('Settings')),
      body: ListView(
        padding: const EdgeInsets.all(24),
        children: [
          // Database section
          Text('Database', style: Theme.of(context).textTheme.titleMedium),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Icon(
                        dbPath != null
                            ? Icons.check_circle
                            : Icons.warning_amber,
                        color: dbPath != null ? Colors.green : Colors.orange,
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          dbPath ?? 'No database configured',
                          style: Theme.of(context).textTheme.bodyMedium,
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 12),
                  FilledButton.tonalIcon(
                    onPressed: () => _pickDatabase(context, ref),
                    icon: const Icon(Icons.folder_open),
                    label: const Text('Select database file'),
                  ),
                ],
              ),
            ),
          ),

          const SizedBox(height: 24),

          // Theme section
          Text('Appearance', style: Theme.of(context).textTheme.titleMedium),
          const SizedBox(height: 12),
          Card(
            child: Column(
              children: [
                RadioListTile<ThemeMode>(
                  title: const Text('Dark'),
                  value: ThemeMode.dark,
                  groupValue: themeMode,
                  onChanged: (v) =>
                      ref.read(themeModeProvider.notifier).setMode(v!),
                ),
                RadioListTile<ThemeMode>(
                  title: const Text('Light'),
                  value: ThemeMode.light,
                  groupValue: themeMode,
                  onChanged: (v) =>
                      ref.read(themeModeProvider.notifier).setMode(v!),
                ),
                RadioListTile<ThemeMode>(
                  title: const Text('System'),
                  value: ThemeMode.system,
                  groupValue: themeMode,
                  onChanged: (v) =>
                      ref.read(themeModeProvider.notifier).setMode(v!),
                ),
              ],
            ),
          ),

          const SizedBox(height: 24),

          // Bot & Discord section
          Text('Bot & Discord',
              style: Theme.of(context).textTheme.titleMedium),
          const SizedBox(height: 12),
          BotConfigSection(key: ValueKey(dbPath)),

          const SizedBox(height: 24),

          // Agent section
          Text('Agent', style: Theme.of(context).textTheme.titleMedium),
          const SizedBox(height: 12),
          Card(
            child: ListTile(
              leading: const Icon(Icons.psychology_outlined),
              title: const Text('Mémoire de l\'agent'),
              subtitle: const Text(
                  'Revoir, corriger ou oublier ce que l\'agent retient de tes retours'),
              trailing: const Icon(Icons.chevron_right, size: 18),
              onTap: () => context.push('/agent-memory'),
            ),
          ),
          const SizedBox(height: 8),
          Card(
            child: ListTile(
              key: const ValueKey('settings-trash'),
              leading: const Icon(Icons.restore_from_trash_outlined),
              title: const Text('Corbeille'),
              subtitle: const Text(
                  "Tout ce qui a été supprimé (par toi ou l'agent) — restaurable en un clic"),
              trailing: const Icon(Icons.chevron_right, size: 18),
              onTap: () => context.push('/trash'),
            ),
          ),
          const SizedBox(height: 24),

          // Updates section
          Text('Mises à jour', style: Theme.of(context).textTheme.titleMedium),
          const SizedBox(height: 12),
          const UpdateSection(),
          const SizedBox(height: 24),

          // About section
          Text('About', style: Theme.of(context).textTheme.titleMedium),
          const SizedBox(height: 12),
          Card(
            child: Column(
              children: [
                ListTile(
                  leading: const Icon(Icons.auto_stories),
                  title: const Text(AppConstants.appName),
                  subtitle: Text(
                    'v${AppConstants.appVersion} — GM Dashboard for Civilization RPGs',
                  ),
                ),
                const Divider(height: 1),
                ListTile(
                  leading: const Icon(Icons.open_in_new),
                  title: const Text('GitHub'),
                  subtitle: const Text(
                      'github.com/AlexisTrouve/Aurelm'),
                  trailing: const Icon(Icons.chevron_right, size: 18),
                  onTap: () => _openGitHub(),
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  /// Opens the GitHub repository in the system browser (Windows: cmd /c start).
  void _openGitHub() {
    Process.run(
      'cmd',
      ['/c', 'start', 'https://github.com/AlexisTrouve/Aurelm'],
    );
  }

  Future<void> _pickDatabase(BuildContext context, WidgetRef ref) async {
    final result = await FilePicker.platform.pickFiles(
      type: FileType.custom,
      allowedExtensions: ['db', 'sqlite', 'sqlite3'],
      dialogTitle: 'Select Aurelm database',
    );
    if (result != null && result.files.single.path != null) {
      final newPath = result.files.single.path!;

      // Persist the new path in app settings
      ref.read(dbPathProvider.notifier).setPath(newPath);

      // Stop the bot — the agent caches db_path at init time so hot-swap is
      // unreliable. The user restarts it from the chat screen with the new DB.
      ref.read(botServiceProvider).stop();
    }
  }
}
