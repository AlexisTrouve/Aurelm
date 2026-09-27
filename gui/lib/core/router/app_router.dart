import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../screens/dashboard/dashboard_screen.dart';
import '../../screens/civilization/civ_detail_screen.dart';
import '../../screens/civilization/civ_alias_resolver_screen.dart';
import '../../screens/civilization/civ_relations_screen.dart';
import '../../screens/civilization/civ_relation_detail_screen.dart';
import '../../screens/entities/entity_browser_screen.dart';
import '../../screens/entities/entity_detail_screen.dart';
import '../../screens/entities/disabled_entities_screen.dart';
import '../../screens/timeline/timeline_screen.dart';
import '../../screens/timeline/turn_detail_screen.dart';
import '../../screens/graph/graph_screen.dart';
import '../../screens/settings/settings_screen.dart';
import '../../screens/settings/agent_memory_screen.dart';
import '../../screens/settings/trash_screen.dart';
import '../../screens/subjects/subject_browser_screen.dart';
import '../../screens/subjects/subject_detail_screen.dart';
import '../../screens/chat/chat_screen.dart';
import '../../screens/chat/chat_sessions_screen.dart';
import '../../screens/map/map_screen.dart';
import '../navigation/app_shell.dart';

final _rootNavigatorKey = GlobalKey<NavigatorState>();
final _shellNavigatorKey = GlobalKey<NavigatorState>();

final routerProvider = Provider<GoRouter>((ref) {
  return GoRouter(
    navigatorKey: _rootNavigatorKey,
    initialLocation: '/entities', // DEV: start on entities for faster testing
    routes: [
      ShellRoute(
        navigatorKey: _shellNavigatorKey,
        builder: (context, state, child) => AppShell(child: child),
        routes: [
          GoRoute(
            path: '/',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: DashboardScreen(),
            ),
          ),
          GoRoute(
            path: '/civs/relations',
            pageBuilder: (context, state) {
              // Optional focusCivId — highlights a specific civ in the graph
              final extra = state.extra as Map<String, dynamic>?;
              final focusCivId = extra?['focusCivId'] as int?;
              return NoTransitionPage(
                child: CivRelationsScreen(focusCivId: focusCivId),
              );
            },
          ),
          GoRoute(
            path: '/civs/relations/:id',
            pageBuilder: (context, state) {
              final id = int.parse(state.pathParameters['id']!);
              return NoTransitionPage(
                child: CivRelationDetailScreen(relationId: id),
              );
            },
          ),
          GoRoute(
            path: '/civs/alias-resolver',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: CivAliasResolverScreen(),
            ),
          ),
          GoRoute(
            path: '/agent-memory',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: AgentMemoryScreen(),
            ),
          ),
          GoRoute(
            path: '/trash',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: TrashScreen(),
            ),
          ),
          GoRoute(
            path: '/civs/:id',
            pageBuilder: (context, state) {
              final id = int.parse(state.pathParameters['id']!);
              return NoTransitionPage(child: CivDetailScreen(civId: id));
            },
          ),
          GoRoute(
            path: '/entities',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: EntityBrowserScreen(),
            ),
          ),
          GoRoute(
            path: '/entities/disabled',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: DisabledEntitiesScreen(),
            ),
          ),
          GoRoute(
            path: '/entities/:id',
            pageBuilder: (context, state) {
              final id = int.parse(state.pathParameters['id']!);
              return NoTransitionPage(child: EntityDetailScreen(entityId: id));
            },
          ),
          GoRoute(
            path: '/timeline',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: TimelineScreen(),
            ),
          ),
          GoRoute(
            path: '/turns/:id',
            pageBuilder: (context, state) {
              final id = int.parse(state.pathParameters['id']!);
              // Optional highlight param: passed via context.push extra {'highlight': 'EntityName'}
              final extra = state.extra as Map<String, dynamic>?;
              final highlight = extra?['highlight'] as String?;
              return NoTransitionPage(
                child: TurnDetailScreen(turnId: id, highlightText: highlight),
              );
            },
          ),
          GoRoute(
            path: '/graph',
            pageBuilder: (context, state) {
              final extra = state.extra as Map<String, dynamic>?;
              final entityId = extra?['entityId'] as int?;
              return NoTransitionPage(child: GraphScreen(initialEntityId: entityId));
            },
          ),
          GoRoute(
            path: '/subjects',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: SubjectBrowserScreen(),
            ),
          ),
          GoRoute(
            path: '/subjects/:id',
            pageBuilder: (context, state) {
              final id = int.parse(state.pathParameters['id']!);
              return NoTransitionPage(child: SubjectDetailScreen(subjectId: id));
            },
          ),
          GoRoute(
            path: '/map',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: MapScreen(),
            ),
          ),
          GoRoute(
            path: '/chat/sessions',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: ChatSessionsScreen(),
            ),
          ),
          GoRoute(
            path: '/chat',
            pageBuilder: (context, state) {
              // Optionally accept a sessionId via extra parameter
              final sessionId = state.extra as String?;
              return NoTransitionPage(
                child: ChatScreen(initialSessionId: sessionId),
              );
            },
          ),
          GoRoute(
            path: '/settings',
            pageBuilder: (context, state) => const NoTransitionPage(
              child: SettingsScreen(),
            ),
          ),
        ],
      ),
    ],
  );
});
