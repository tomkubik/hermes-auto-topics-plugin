/**
 * Auto-Topics Desktop UI plugin for Hermes Agent.
 *
 * Compatible with both the Redesigned (Portal) interface (Simple + Engineer modes)
 * and the Classic interface:
 *  - Global left rail icon + `/auto-topics` master-detail workspace page
 *  - Compact live topic switcher bar above the chat composer (toggleable in Settings)
 *  - Right-hand Side Panel tab (`surface: 'tool-panel'`) for side-by-side topic browsing
 *  - Native Settings → Plugins → Auto-Topics page
 *  - Command Palette commands + `Mod+Alt+T` shortcut + Status Bar chip
 */
import { useState, useMemo } from 'react';
import { jsx, jsxs } from 'react/jsx-runtime';
import {
  atom,
  Badge,
  Button,
  Codicon,
  COMPOSER_AREAS,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
  EmptyState,
  GlyphSpinner,
  host,
  Input,
  isSubmitEnter,
  KEYBINDS_AREA,
  ListRow,
  PALETTE_AREA,
  queryClient,
  ROUTES_AREA,
  ScrollArea,
  SegmentedControl,
  SESSION_ROW_AREAS,
  SIDEBAR_NAV_AREA,
  StatusDot,
  Tip,
  ToggleRow,
  useMutation,
  usePortalShell,
  useQuery,
  useQueryClient,
  useValue,
} from '@hermes/plugin-sdk';

const PLUGIN_ID = 'auto-topics';
const ROUTE_PATH = '/auto-topics';
const QUERY_KEY = ['auto-topics', 'list'];
const MODES = ['hybrid', 'llm', 'off'];
const MODE_OPTIONS = [
  { id: 'hybrid', label: 'Hybrid' },
  { id: 'llm', label: 'LLM' },
  { id: 'off', label: 'Off' },
];
const PREVIEW_LIMIT = 420;
const DEFAULT_PREFS = {
  showComposerBar: true,
  autoRouteChats: true,
};
const DRAFT_STASH_KEY = 'hermes:composer-drafts:v4';
const LEGACY_DRAFTS_KEY = 'hermes:composer-drafts';

let _restClient = null;
let _preferRest = false;
let _bypassMiddlewareText = null;
let _pendingNewTopicBind = null;

function clearStashedDraftForRedirect(oldSessionId, sentText) {
  if (!oldSessionId || typeof window === 'undefined' || !window.localStorage) {
    return;
  }
  setTimeout(() => {
    try {
      const raw = window.localStorage.getItem(DRAFT_STASH_KEY);
      if (raw) {
        const parsed = JSON.parse(raw) || {};
        const drafts = parsed.drafts && typeof parsed.drafts === 'object' ? parsed.drafts : {};
        const cleared = parsed.cleared && typeof parsed.cleared === 'object' ? parsed.cleared : {};
        if (!drafts[oldSessionId] || drafts[oldSessionId].text === sentText) {
          delete drafts[oldSessionId];
          cleared[oldSessionId] = Date.now() + 25;
          window.localStorage.setItem(
            DRAFT_STASH_KEY,
            JSON.stringify({ ...parsed, drafts, cleared, mirrored: false })
          );
        }
      }
      const legacyRaw = window.localStorage.getItem(LEGACY_DRAFTS_KEY);
      if (legacyRaw) {
        const legacy = JSON.parse(legacyRaw) || {};
        if (legacy[oldSessionId] === sentText) {
          delete legacy[oldSessionId];
          window.localStorage.setItem(LEGACY_DRAFTS_KEY, JSON.stringify(legacy));
        }
      }
    } catch (_err) {
      // Best-effort draft cleanup.
    }
  }, 45);
}

async function openTopicChat(topicOrSessionId) {
  const sessionId =
    typeof topicOrSessionId === 'string'
      ? topicOrSessionId.trim()
      : String((topicOrSessionId && topicOrSessionId.session_id) || '').trim();
  if (sessionId && typeof host.openSession === 'function') {
    try {
      await host.openSession(sessionId, { intent: 'main', awaitHydration: true });
      return true;
    } catch (_err) {
      host.navigate(`/${encodeURIComponent(sessionId)}`);
      return true;
    }
  }
  if (typeof host.newChat === 'function') {
    host.newChat();
    return true;
  }
  host.navigate('/');
  return false;
}

async function submitToTargetComposer(targetAddress, text) {
  if (!host.composer || typeof host.composer.submit !== 'function') {
    return false;
  }
  for (let attempt = 0; attempt < 30; attempt += 1) {
    _bypassMiddlewareText = text;
    try {
      if (host.composer.submit(targetAddress, text)) {
        return true;
      }
    } catch (_err) {
      // Wait for target composer surface to mount and claim address.
    }
    _bypassMiddlewareText = null;
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  if (typeof host.composer.setDraft === 'function') {
    await host.composer.setDraft(null, text).catch(() => false);
  }
  return false;
}

function tryFlushPendingBind(storedSessionId) {
  const cleanSid = String(storedSessionId || '').trim();
  if (!cleanSid || !_pendingNewTopicBind) {
    return;
  }
  const pending = _pendingNewTopicBind;
  if (Date.now() - pending.armedAt > 30000) {
    _pendingNewTopicBind = null;
    return;
  }
  _pendingNewTopicBind = null;
  void callBackend('bind_session', {
    topic_id: pending.topicId,
    session_id: cleanSid,
    title: pending.title || '',
  })
    .then((res) => {
      if (res && Array.isArray(res.topics)) {
        queryClient.setQueryData(QUERY_KEY, res);
      }
      const runtimeId = host.state && host.state.activeSessionId ? host.state.activeSessionId.get() : null;
      if (runtimeId && pending.title) {
        void host.request('session.title', { session_id: runtimeId, title: pending.title }).catch(() => {});
      }
    })
    .catch(() => {});
}

async function callBackend(method, params = {}) {
  const tryRest = async () => {
    if (typeof _restClient !== 'function') {
      throw new Error('Auto-Topics REST client unavailable');
    }
    if (method === 'list') {
      return _restClient('/list', { method: 'GET' });
    }
    return _restClient(`/${method}`, { method: 'POST', body: params });
  };

  if (_preferRest && typeof _restClient === 'function') {
    try {
      return await tryRest();
    } catch (_restErr) {
      _preferRest = false;
    }
  }

  try {
    return await host.request(`plugin.auto-topics.${method}`, params);
  } catch (rpcErr) {
    if (typeof _restClient === 'function') {
      const res = await tryRest();
      _preferRest = true;
      return res;
    }
    throw rpcErr;
  }
}

function useTopicsData() {
  const qc = useQueryClient();

  const listQuery = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => callBackend('list', {}),
    refetchInterval: 5000,
  });

  const syncData = (res) => {
    if (res && Array.isArray(res.topics)) {
      qc.setQueryData(QUERY_KEY, res);
    } else {
      qc.invalidateQueries({ queryKey: QUERY_KEY });
    }
  };

  const switchMut = useMutation({
    mutationFn: (topicId) => callBackend('switch', { topic_id: topicId }),
    onSuccess: syncData,
  });

  const pinMut = useMutation({
    mutationFn: (topicId) => callBackend('pin', { topic_id: topicId }),
    onSuccess: (res, topicId) => {
      syncData(res);
      const matched =
        (res && Array.isArray(res.topics) && res.topics.find((t) => t.id === topicId)) || null;
      const sid = (res && res.session_id) || (matched && matched.session_id);
      if (sid && host.sessions && typeof host.sessions.pin === 'function') {
        try {
          host.sessions.pin(sid, Boolean(res && res.pinned));
        } catch (_err) {
          // Ignore pin sync errors on older hosts.
        }
      }
    },
  });

  const modeMut = useMutation({
    mutationFn: (nextMode) => callBackend('set_mode', { mode: nextMode }),
    onSuccess: syncData,
  });

  const verboseMut = useMutation({
    mutationFn: (verbose) => callBackend('set_verbose', { verbose: Boolean(verbose) }),
    onSuccess: syncData,
  });

  const renameMut = useMutation({
    mutationFn: ({ topicId, title }) => callBackend('rename', { topic_id: topicId, title }),
    onSuccess: (res) => {
      syncData(res);
      qc.invalidateQueries({ queryKey: ['auto-topics', 'turns'] });
    },
  });

  const deleteMut = useMutation({
    mutationFn: (topicId) => callBackend('delete', { topic_id: topicId }),
    onSuccess: syncData,
  });

  const data = listQuery.data;
  const topics = data && Array.isArray(data.topics) ? data.topics : [];
  const mode = (data && data.mode) || 'hybrid';
  const verbose = Boolean(data && data.verbose);
  const activeTopic = topics.find((t) => t.active) || null;

  const cycleMode = () => {
    const idx = MODES.indexOf(mode);
    const next = MODES[(idx + 1) % MODES.length];
    modeMut.mutate(next);
  };

  return {
    ...listQuery,
    topics,
    mode,
    verbose,
    activeTopic,
    cycleMode,
    switchMut,
    pinMut,
    modeMut,
    verboseMut,
    renameMut,
    deleteMut,
  };
}

function openTopicsSidePanel() {
  if (typeof host.openWorkspace === 'function') {
    try {
      host.openWorkspace('auto-topics:panel', {
        title: 'Auto-Topics',
        surface: 'tool-panel',
        minWidth: '20rem',
        render: () => jsx(AutoTopicsCompactPane, {}),
      });
      return;
    } catch (_err) {
      // Fall back to full route on older builds.
    }
  }
  host.navigate(ROUTE_PATH);
}

function MessageCard({ role, text, age }) {
  const [expanded, setExpanded] = useState(false);
  const content = (text || '').trim();
  if (!content) return null;

  const isUser = role === 'user';
  const isLong = content.length > PREVIEW_LIMIT;
  const shown = isLong && !expanded ? `${content.slice(0, PREVIEW_LIMIT).trimEnd()}…` : content;

  return jsxs('div', {
    style: {
      borderRadius: '6px',
      border: '1px solid var(--ui-stroke-secondary)',
      borderLeft: isUser ? '3px solid var(--ui-accent)' : '1px solid var(--ui-stroke-secondary)',
      padding: '10px 12px',
      display: 'flex',
      flexDirection: 'column',
      gap: '5px',
    },
    children: [
      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: '6px',
          fontSize: '10px',
          fontWeight: 600,
          textTransform: 'uppercase',
          letterSpacing: '0.04em',
          color: isUser ? 'var(--ui-accent)' : 'var(--ui-text-tertiary)',
        },
        children: [
          jsx('span', { children: isUser ? 'You' : 'Hermes' }),
          age
            ? jsx('span', {
                style: {
                  fontWeight: 400,
                  textTransform: 'none',
                  letterSpacing: 'normal',
                  color: 'var(--ui-text-quaternary)',
                },
                children: age,
              })
            : null,
        ],
      }),
      jsx('div', {
        style: {
          fontSize: '12.5px',
          lineHeight: '1.5',
          whiteSpace: 'pre-wrap',
          wordBreak: 'break-word',
          color: isUser ? 'var(--ui-text-primary)' : 'var(--ui-text-secondary)',
        },
        children: shown,
      }),
      isLong
        ? jsx(Button, {
            size: 'inline',
            variant: 'link',
            onClick: () => setExpanded((prev) => !prev),
            children: expanded ? 'Show less' : 'Show full message',
          })
        : null,
    ],
  });
}

function TopicDetailPanel({
  topic,
  onBack,
  onSwitch,
  onTogglePin,
  onRename,
  onDelete,
  showContinueInChat = false,
}) {
  const [editing, setEditing] = useState(false);
  const [draftTitle, setDraftTitle] = useState(topic.title || '');
  const [confirmDelete, setConfirmDelete] = useState(false);

  const turnsQuery = useQuery({
    queryKey: ['auto-topics', 'turns', topic.id],
    queryFn: () => callBackend('turns', { topic_id: topic.id, limit: 200 }),
    enabled: Boolean(topic && topic.id),
    refetchInterval: 5000,
  });

  const turns =
    turnsQuery.data && Array.isArray(turnsQuery.data.turns) ? turnsQuery.data.turns : [];
  const count = turns.length || topic.turn_count || 0;

  const commitRename = () => {
    const clean = draftTitle.trim();
    if (clean && clean !== topic.title) {
      onRename(topic.id, clean);
    }
    setEditing(false);
  };

  return jsxs('div', {
    style: {
      display: 'flex',
      flexDirection: 'column',
      height: '100%',
      minHeight: 0,
      gap: '10px',
    },
    children: [
      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: '6px',
          paddingBottom: '8px',
          borderBottom: '1px solid var(--ui-stroke-secondary)',
        },
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '6px', minWidth: 0, flex: 1 },
            children: [
              onBack
                ? jsx(Button, {
                    size: 'xs',
                    variant: 'ghost',
                    onClick: onBack,
                    children: '← Topics',
                  })
                : null,
              jsx(StatusDot, { tone: topic.active ? 'good' : 'muted' }),
              editing
                ? jsxs('div', {
                    style: { display: 'flex', alignItems: 'center', gap: '6px', flex: 1, minWidth: 0 },
                    children: [
                      jsx(Input, {
                        value: draftTitle,
                        onChange: (e) => setDraftTitle(e.target.value),
                        onKeyDown: (e) => {
                          if (isSubmitEnter(e)) commitRename();
                          else if (e.key === 'Escape') {
                            setDraftTitle(topic.title || '');
                            setEditing(false);
                          }
                        },
                        style: { height: '26px', fontSize: '12.5px' },
                        autoFocus: true,
                      }),
                      jsx(Button, { size: 'xs', variant: 'default', onClick: commitRename, children: 'Save' }),
                      jsx(Button, {
                        size: 'xs',
                        variant: 'ghost',
                        onClick: () => {
                          setDraftTitle(topic.title || '');
                          setEditing(false);
                        },
                        children: 'Cancel',
                      }),
                    ],
                  })
                : jsx('h3', {
                    style: {
                      margin: 0,
                      fontSize: '14px',
                      fontWeight: 600,
                      lineHeight: '1.3',
                      color: 'var(--ui-text-primary)',
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                    },
                    title: topic.title,
                    children: topic.title,
                  }),
            ],
          }),
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '4px', flexShrink: 0 },
            children: [
              !topic.active
                ? jsx(Button, {
                    size: 'xs',
                    variant: 'secondary',
                    onClick: () => onSwitch(topic.id),
                    children: 'Set Active',
                  })
                : null,
              showContinueInChat
                ? jsx(Button, {
                    size: 'xs',
                    variant: 'default',
                    onClick: () => {
                      if (!topic.active) onSwitch(topic.id);
                      void openTopicChat(topic);
                    },
                    children: 'Continue in Chat →',
                  })
                : null,
              jsx(Button, {
                size: 'xs',
                variant: topic.pinned ? 'secondary' : 'ghost',
                onClick: () => onTogglePin(topic.id),
                title: topic.pinned ? 'Unpin topic' : 'Pin routing to this topic',
                children: topic.pinned ? 'Pinned' : 'Pin',
              }),
              !editing
                ? jsx(Button, {
                    size: 'xs',
                    variant: 'ghost',
                    onClick: () => {
                      setDraftTitle(topic.title || '');
                      setEditing(true);
                    },
                    children: 'Rename',
                  })
                : null,
              confirmDelete
                ? jsxs('div', {
                    style: { display: 'flex', alignItems: 'center', gap: '4px' },
                    children: [
                      jsx(Button, {
                        size: 'xs',
                        variant: 'destructive',
                        onClick: () => {
                          setConfirmDelete(false);
                          onDelete(topic.id);
                        },
                        children: 'Confirm Delete',
                      }),
                      jsx(Button, {
                        size: 'xs',
                        variant: 'ghost',
                        onClick: () => setConfirmDelete(false),
                        children: 'Cancel',
                      }),
                    ],
                  })
                : jsx(Button, {
                    size: 'xs',
                    variant: 'ghost',
                    onClick: () => setConfirmDelete(true),
                    title: 'Delete topic',
                    children: jsx(Codicon, { name: 'trash', size: '0.75rem' }),
                  }),
            ],
          }),
        ],
      }),

      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '6px',
          fontSize: '11px',
          color: 'var(--ui-text-tertiary)',
        },
        children: [
          jsx('span', { children: `${count} ${count === 1 ? 'exchange' : 'exchanges'}` }),
          topic.age ? jsx('span', { children: `· updated ${topic.age}` }) : null,
          topic.active ? jsx(Badge, { variant: 'success', size: 'xs', children: 'Active' }) : null,
          topic.pinned ? jsx(Badge, { variant: 'default', size: 'xs', children: 'Pinned' }) : null,
        ],
      }),

      turnsQuery.isLoading && turns.length === 0
        ? jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '8px', padding: '12px' },
            children: [jsx(GlyphSpinner, {}), jsx('span', { children: 'Loading messages…' })],
          })
        : turns.length === 0
          ? jsx(EmptyState, {
              title: 'No messages yet',
              description: 'Messages routed to this topic will appear here.',
            })
          : jsx(ScrollArea, {
              style: { flex: 1, minHeight: 0 },
              children: jsx('div', {
                style: {
                  display: 'flex',
                  flexDirection: 'column',
                  gap: '10px',
                  paddingRight: '6px',
                  paddingBottom: '12px',
                },
                children: turns.map((turn, idx) =>
                  jsxs('div', {
                    key: turn.id || idx,
                    style: {
                      display: 'flex',
                      flexDirection: 'column',
                      gap: '6px',
                    },
                    children: [
                      jsx(MessageCard, {
                        role: 'user',
                        text: turn.user,
                        age: turn.age || '',
                      }),
                      turn.assistant
                        ? jsx(MessageCard, {
                            role: 'assistant',
                            text: turn.assistant,
                            age: '',
                          })
                        : null,
                    ],
                  })
                ),
              }),
            }),
    ],
  });
}

function TopicRowCard({ topic, selected, onSelect, onTogglePin }) {
  const highlighted = Boolean(selected || topic.active);

  return jsxs('div', {
    style: {
      borderRadius: '6px',
      border: highlighted
        ? '1px solid var(--ui-accent)'
        : '1px solid var(--ui-stroke-secondary)',
      background: selected ? 'var(--chrome-action-hover)' : 'transparent',
      padding: '9px 10px',
      display: 'flex',
      flexDirection: 'column',
      gap: '5px',
    },
    children: [
      jsxs('button', {
        type: 'button',
        onClick: () => onSelect(topic),
        style: {
          all: 'unset',
          cursor: 'pointer',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: '8px',
          width: '100%',
        },
        children: [
          jsxs('div', {
            style: {
              display: 'flex',
              alignItems: 'center',
              gap: '7px',
              minWidth: 0,
              flex: 1,
            },
            children: [
              jsx(StatusDot, { tone: topic.active ? 'good' : 'muted' }),
              jsx('span', {
                style: {
                  fontSize: '12.5px',
                  fontWeight: 600,
                  color: 'var(--ui-text-primary)',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                },
                title: topic.title,
                children: topic.title,
              }),
            ],
          }),
          jsx(Codicon, {
            name: 'chevron-right',
            size: '0.75rem',
            style: { color: 'var(--ui-text-quaternary)', flexShrink: 0 },
          }),
        ],
      }),
      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: '6px',
          paddingLeft: '13px',
          color: 'var(--ui-text-tertiary)',
          fontSize: '11px',
        },
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '5px', minWidth: 0 },
            children: [
              jsx('span', {
                children: `${topic.turn_count} ${topic.turn_count === 1 ? 'exchange' : 'exchanges'}`,
              }),
              jsx('span', { style: { color: 'var(--ui-text-quaternary)' }, children: '·' }),
              jsx('span', { children: topic.age }),
              topic.active ? jsx(Badge, { variant: 'success', size: 'xs', children: 'Active' }) : null,
            ],
          }),
          jsx(Button, {
            size: 'xs',
            variant: topic.pinned ? 'secondary' : 'ghost',
            onClick: (e) => {
              e.stopPropagation();
              onTogglePin(topic.id);
            },
            title: topic.pinned ? 'Unpin topic' : 'Pin routing to this topic',
            children: topic.pinned ? 'Pinned' : 'Pin',
          }),
        ],
      }),
    ],
  });
}

/**
 * Compact single-column view used inside the right-hand Side Panel (`tool-panel`).
 */
function AutoTopicsCompactPane() {
  const {
    data,
    topics,
    mode,
    isLoading,
    isError,
    refetch,
    cycleMode,
    switchMut,
    pinMut,
    renameMut,
    deleteMut,
  } = useTopicsData();

  const [viewingId, setViewingId] = useState(null);
  const viewingTopic = viewingId ? topics.find((t) => t.id === viewingId) : null;

  const handleOpenTopic = (topic) => {
    setViewingId(topic.id);
    if (!topic.active) {
      switchMut.mutate(topic.id);
    }
  };

  return jsxs('div', {
    style: {
      display: 'flex',
      flexDirection: 'column',
      height: '100%',
      minHeight: 0,
      padding: '10px 12px',
      gap: '8px',
      fontSize: '12px',
    },
    children: viewingTopic
      ? [
          jsx(TopicDetailPanel, {
            key: viewingTopic.id,
            topic: viewingTopic,
            onBack: () => setViewingId(null),
            onSwitch: (id) => switchMut.mutate(id),
            onTogglePin: (id) => pinMut.mutate(id),
            onRename: (topicId, title) => renameMut.mutate({ topicId, title }),
            onDelete: (id) => {
              setViewingId(null);
              deleteMut.mutate(id);
            },
          }),
        ]
      : [
          jsxs('div', {
            style: {
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: '6px',
              paddingBottom: '6px',
              borderBottom: '1px solid var(--ui-stroke-secondary)',
            },
            children: [
              jsxs('div', {
                style: { display: 'flex', alignItems: 'center', gap: '6px' },
                children: [
                  jsx('span', {
                    style: { fontSize: '13px', fontWeight: 600, color: 'var(--ui-text-primary)' },
                    children: 'Auto-Topics',
                  }),
                  topics.length > 0
                    ? jsx(Badge, { variant: 'muted', size: 'xs', children: String(topics.length) })
                    : null,
                  jsx(Badge, {
                    variant: mode === 'off' ? 'warn' : 'default',
                    size: 'xs',
                    onClick: cycleMode,
                    style: { cursor: 'pointer' },
                    title: 'Click to cycle routing mode (hybrid / llm / off)',
                    children: mode,
                  }),
                ],
              }),
              jsxs('div', {
                style: { display: 'flex', alignItems: 'center', gap: '2px' },
                children: [
                  jsx(Tip, {
                    label: 'Open full Auto-Topics view',
                    children: jsx(Button, {
                      size: 'icon-xs',
                      variant: 'ghost',
                      onClick: () => host.navigate(ROUTE_PATH),
                      'aria-label': 'Open full Auto-Topics view',
                      children: jsx(Codicon, { name: 'layers', size: '0.75rem' }),
                    }),
                  }),
                  jsx(Tip, {
                    label: 'Refresh topics',
                    children: jsx(Button, {
                      size: 'icon-xs',
                      variant: 'ghost',
                      onClick: () => refetch(),
                      'aria-label': 'Refresh topics',
                      children: jsx(Codicon, { name: 'refresh', size: '0.75rem' }),
                    }),
                  }),
                ],
              }),
            ],
          }),

          isLoading && !data
            ? jsxs('div', {
                style: { display: 'flex', alignItems: 'center', gap: '8px', padding: '12px' },
                children: [jsx(GlyphSpinner, {}), jsx('span', { children: 'Loading topics…' })],
              })
            : isError
              ? jsx(EmptyState, {
                  title: 'Auto-Topics backend not reachable',
                  description: 'Confirm auto-topics is enabled in plugins and the gateway is running.',
                })
              : topics.length === 0
                ? jsx(EmptyState, {
                    title: 'No topics yet',
                    description: 'Chat normally — Hermes groups messages into topics automatically.',
                  })
                : jsx(ScrollArea, {
                    style: { flex: 1, minHeight: 0 },
                    children: jsx('div', {
                      style: {
                        display: 'flex',
                        flexDirection: 'column',
                        gap: '6px',
                        paddingRight: '4px',
                      },
                      children: topics.map((topic) =>
                        jsx(TopicRowCard, {
                          key: topic.id,
                          topic,
                          selected: false,
                          onSelect: handleOpenTopic,
                          onTogglePin: (id) => pinMut.mutate(id),
                        })
                      ),
                    }),
                  }),
        ],
  });
}

/**
 * Full `/auto-topics` workspace page reachable from the global left rail & Command Palette.
 */
function AutoTopicsPage() {
  const viewport = useValue(host.state.viewport);
  const portal = usePortalShell();
  const stacked = Boolean(viewport && viewport.width < 820);

  const {
    data,
    topics,
    mode,
    activeTopic,
    isLoading,
    isError,
    refetch,
    switchMut,
    pinMut,
    modeMut,
    renameMut,
    deleteMut,
  } = useTopicsData();

  const [selectedId, setSelectedId] = useState(null);
  const [filter, setFilter] = useState('');

  const filteredTopics = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!q) return topics;
    return topics.filter(
      (t) =>
        (t.title && t.title.toLowerCase().includes(q)) ||
        (t.summary && t.summary.toLowerCase().includes(q))
    );
  }, [topics, filter]);

  const effectiveTopic = useMemo(() => {
    if (selectedId) {
      const found = topics.find((t) => t.id === selectedId);
      if (found) return found;
    }
    if (stacked) return null;
    return activeTopic || filteredTopics[0] || null;
  }, [selectedId, topics, stacked, activeTopic, filteredTopics]);

  const handleSelectTopic = (topic) => {
    setSelectedId(topic.id);
    if (!topic.active) {
      switchMut.mutate(topic.id);
    }
  };

  return jsxs('div', {
    style: {
      height: '100%',
      display: 'flex',
      flexDirection: 'column',
      overflow: 'hidden',
      padding: stacked ? '12px 14px' : '18px 24px',
      gap: '14px',
    },
    children: [
      jsxs('div', {
        style: {
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: '10px',
          paddingBottom: '12px',
          borderBottom: '1px solid var(--ui-stroke-secondary)',
        },
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' },
            children: [
              jsx(Codicon, {
                name: 'layers',
                size: '1rem',
                style: { color: 'var(--ui-accent)' },
              }),
              jsx('h2', {
                style: {
                  margin: 0,
                  fontSize: '16px',
                  fontWeight: 600,
                  color: 'var(--ui-text-primary)',
                },
                children: 'Auto-Topics',
              }),
              topics.length > 0
                ? jsx(Badge, { variant: 'muted', children: `${topics.length} topics` })
                : null,
              activeTopic
                ? jsx(Badge, {
                    variant: 'default',
                    children: `Active: ${activeTopic.title}`,
                  })
                : null,
            ],
          }),
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' },
            children: [
              jsx(SegmentedControl, {
                options: MODE_OPTIONS,
                value: mode,
                sizing: 'content',
                onChange: (next) => modeMut.mutate(next),
              }),
              portal
                ? jsx(Button, {
                    size: 'xs',
                    variant: 'outline',
                    onClick: () => {
                      host.navigate('/');
                      setTimeout(() => openTopicsSidePanel(), 30);
                    },
                    children: 'Dock in Side Panel',
                  })
                : null,
              jsx(Button, {
                size: 'xs',
                variant: 'secondary',
                onClick: () => host.navigate('/'),
                children: 'Back to Chat',
              }),
              jsx(Tip, {
                label: 'Refresh topics',
                children: jsx(Button, {
                  size: 'icon-xs',
                  variant: 'ghost',
                  onClick: () => refetch(),
                  'aria-label': 'Refresh topics',
                  children: jsx(Codicon, { name: 'refresh', size: '0.8125rem' }),
                }),
              }),
            ],
          }),
        ],
      }),

      isLoading && !data
        ? jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '8px', padding: '16px' },
            children: [jsx(GlyphSpinner, {}), jsx('span', { children: 'Loading topics…' })],
          })
        : isError
          ? jsx(EmptyState, {
              title: 'Auto-Topics backend not reachable',
              description: 'Confirm auto-topics is enabled in plugins and the gateway is running.',
            })
          : topics.length === 0
            ? jsx(EmptyState, {
                title: 'No topics yet',
                description:
                  'Send messages in any chat — Auto-Topics automatically routes and groups ongoing subjects here.',
              })
            : stacked && effectiveTopic
              ? jsx('div', {
                  style: { flex: 1, minHeight: 0 },
                  children: jsx(TopicDetailPanel, {
                    key: effectiveTopic.id,
                    topic: effectiveTopic,
                    onBack: () => setSelectedId(null),
                    onSwitch: (id) => switchMut.mutate(id),
                    onTogglePin: (id) => pinMut.mutate(id),
                    onRename: (topicId, title) => renameMut.mutate({ topicId, title }),
                    onDelete: (id) => {
                      setSelectedId(null);
                      deleteMut.mutate(id);
                    },
                    showContinueInChat: true,
                  }),
                })
              : jsxs('div', {
                  style: {
                    flex: 1,
                    minHeight: 0,
                    display: 'grid',
                    gridTemplateColumns: stacked ? 'minmax(0, 1fr)' : 'minmax(260px, 320px) minmax(0, 1fr)',
                    gap: '16px',
                  },
                  children: [
                    jsxs('div', {
                      style: {
                        display: 'flex',
                        flexDirection: 'column',
                        minHeight: 0,
                        gap: '8px',
                        borderRight: stacked ? 'none' : '1px solid var(--ui-stroke-secondary)',
                        paddingRight: stacked ? 0 : '14px',
                      },
                      children: [
                        jsx(Input, {
                          value: filter,
                          onChange: (e) => setFilter(e.target.value),
                          placeholder: 'Filter topics…',
                          style: { height: '28px', fontSize: '12px' },
                        }),
                        filteredTopics.length === 0
                          ? jsx(EmptyState, {
                              title: 'No matching topics',
                              description: 'Try a different filter.',
                            })
                          : jsx(ScrollArea, {
                              style: { flex: 1, minHeight: 0 },
                              children: jsx('div', {
                                style: {
                                  display: 'flex',
                                  flexDirection: 'column',
                                  gap: '6px',
                                  paddingRight: '4px',
                                },
                                children: filteredTopics.map((topic) =>
                                  jsx(TopicRowCard, {
                                    key: topic.id,
                                    topic,
                                    selected: Boolean(effectiveTopic && effectiveTopic.id === topic.id),
                                    onSelect: handleSelectTopic,
                                    onTogglePin: (id) => pinMut.mutate(id),
                                  })
                                ),
                              }),
                            }),
                      ],
                    }),
                    !stacked
                      ? jsx('div', {
                          style: { minWidth: 0, minHeight: 0, height: '100%' },
                          children: effectiveTopic
                            ? jsx(TopicDetailPanel, {
                                key: effectiveTopic.id,
                                topic: effectiveTopic,
                                onSwitch: (id) => switchMut.mutate(id),
                                onTogglePin: (id) => pinMut.mutate(id),
                                onRename: (topicId, title) => renameMut.mutate({ topicId, title }),
                                onDelete: (id) => {
                                  setSelectedId(null);
                                  deleteMut.mutate(id);
                                },
                                showContinueInChat: true,
                              })
                            : jsx(EmptyState, {
                                title: 'Select a topic',
                                description: 'Choose a topic on the left to inspect its exchanges.',
                              }),
                        })
                      : null,
                  ],
                }),
    ],
  });
}

/**
 * Compact topic switcher bar rendered right above the chat composer (`COMPOSER_AREAS.top`).
 * Gives immediate visibility + 1-click topic switching in the Redesigned interface.
 */
function ComposerTopicBar({ prefsAtom }) {
  const prefs = useValue(prefsAtom);
  const { topics, mode, activeTopic, isError, cycleMode, switchMut, pinMut, modeMut } = useTopicsData();

  if (!prefs.showComposerBar || isError) {
    return null;
  }

  const label =
    mode === 'off'
      ? 'Auto-Topics: Off'
      : activeTopic
        ? activeTopic.title
        : 'Auto-Topics: Ready';

  return jsxs('div', {
    style: {
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'space-between',
      gap: '8px',
      padding: '3px 8px',
      fontSize: '11.5px',
      color: 'var(--ui-text-secondary)',
    },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: '6px', minWidth: 0, flex: 1 },
        children: [
          jsxs(DropdownMenu, {
            children: [
              jsx(DropdownMenuTrigger, {
                asChild: true,
                children: jsxs('button', {
                  type: 'button',
                  style: {
                    all: 'unset',
                    cursor: 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: '6px',
                    minWidth: 0,
                    maxWidth: '100%',
                    padding: '2px 6px',
                    borderRadius: '4px',
                  },
                  title: 'Switch or pin active Auto-Topic',
                  children: [
                    jsx(StatusDot, {
                      tone: mode === 'off' ? 'warn' : activeTopic ? 'good' : 'muted',
                    }),
                    jsx('span', {
                      style: {
                        color: 'var(--ui-text-tertiary)',
                        fontSize: '11px',
                        flexShrink: 0,
                      },
                      children: '↪',
                    }),
                    jsx('span', {
                      style: {
                        fontWeight: 500,
                        color: 'var(--ui-text-primary)',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      },
                      children: label,
                    }),
                    activeTopic && activeTopic.pinned
                      ? jsx(Badge, { variant: 'default', size: 'xs', children: 'Pinned' })
                      : null,
                    jsx(Codicon, {
                      name: 'chevron-down',
                      size: '0.6875rem',
                      style: { color: 'var(--ui-text-quaternary)', flexShrink: 0 },
                    }),
                  ],
                }),
              }),
              jsxs(DropdownMenuContent, {
                align: 'start',
                sideOffset: 6,
                style: { minWidth: '240px', maxWidth: '320px' },
                children: [
                  jsx('div', {
                    style: {
                      padding: '4px 8px',
                      fontSize: '10.5px',
                      fontWeight: 600,
                      color: 'var(--ui-text-tertiary)',
                      textTransform: 'uppercase',
                      letterSpacing: '0.04em',
                    },
                    children: 'Recent Topics',
                  }),
                  ...(topics.length === 0
                    ? [
                        jsx(DropdownMenuItem, {
                          disabled: true,
                          children: 'No topics yet — start chatting',
                        }),
                      ]
                    : topics.slice(0, 10).map((t) =>
                      jsxs(
                        DropdownMenuItem,
                        {
                          onSelect: () => {
                            switchMut.mutate(t.id);
                            void openTopicChat(t);
                          },
                          children: [
                              jsx(StatusDot, { tone: t.active ? 'good' : 'muted' }),
                              jsx('span', {
                                style: {
                                  flex: 1,
                                  minWidth: 0,
                                  overflow: 'hidden',
                                  textOverflow: 'ellipsis',
                                  whiteSpace: 'nowrap',
                                },
                                children: t.title,
                              }),
                              jsx('span', {
                                style: { fontSize: '10.5px', color: 'var(--ui-text-quaternary)' },
                                children: `${t.turn_count}`,
                              }),
                            ],
                          },
                          t.id
                        )
                      )),
                  jsx(DropdownMenuSeparator, {}),
                  activeTopic
                    ? jsx(DropdownMenuItem, {
                        onSelect: () => pinMut.mutate(activeTopic.id),
                        children: activeTopic.pinned
                          ? `Unpin "${activeTopic.title}"`
                          : `Pin "${activeTopic.title}"`,
                      })
                    : null,
                  ...MODES.map((m) =>
                    jsxs(
                      DropdownMenuItem,
                      {
                        onSelect: () => modeMut.mutate(m),
                        children: [
                          jsx('span', {
                            style: { flex: 1 },
                            children: `Routing mode: ${m.toUpperCase()}`,
                          }),
                          mode === m
                            ? jsx(Codicon, { name: 'check', size: '0.75rem' })
                            : null,
                        ],
                      },
                      `mode-${m}`
                    )
                  ),
                  jsx(DropdownMenuSeparator, {}),
                  jsx(DropdownMenuItem, {
                    onSelect: () => openTopicsSidePanel(),
                    children: 'Open in Side Panel',
                  }),
                  jsx(DropdownMenuItem, {
                    onSelect: () => host.navigate(ROUTE_PATH),
                    children: 'Open All Topics…',
                  }),
                ],
              }),
            ],
          }),
        ],
      }),
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: '4px', flexShrink: 0 },
        children: [
          jsx(Badge, {
            variant: mode === 'off' ? 'warn' : 'muted',
            size: 'xs',
            onClick: cycleMode,
            style: { cursor: 'pointer' },
            title: 'Click to cycle routing mode (hybrid / llm / off)',
            children: mode,
          }),
          jsx(Tip, {
            label: 'Open Auto-Topics in Side Panel',
            children: jsx(Button, {
              size: 'icon-xs',
              variant: 'ghost',
              onClick: () => openTopicsSidePanel(),
              'aria-label': 'Open Auto-Topics in Side Panel',
              children: jsx(Codicon, { name: 'layout-sidebar-right', size: '0.75rem' }),
            }),
          }),
          jsx(Tip, {
            label: 'Open Auto-Topics Page',
            children: jsx(Button, {
              size: 'icon-xs',
              variant: 'ghost',
              onClick: () => host.navigate(ROUTE_PATH),
              'aria-label': 'Open Auto-Topics Page',
              children: jsx(Codicon, { name: 'layers', size: '0.75rem' }),
            }),
          }),
        ],
      }),
    ],
  });
}

function AutoTopicsStatusChip() {
  const { activeTopic, mode } = useTopicsData();
  const label =
    mode === 'off'
      ? '↪ Auto-Topics (off)'
      : activeTopic
        ? `↪ ${activeTopic.title}${activeTopic.pinned ? ' (pinned)' : ''}`
        : '↪ Auto-Topics';

  return jsx(Tip, {
    label: 'Open Auto-Topics',
    children: jsx('button', {
      type: 'button',
      onClick: () => host.navigate(ROUTE_PATH),
      style: {
        all: 'unset',
        cursor: 'pointer',
        fontSize: '11px',
        padding: '0 6px',
        color: 'var(--ui-text-tertiary)',
        whiteSpace: 'nowrap',
      },
      children: label,
    }),
  });
}

function AutoTopicsSettings({ prefsAtom, updatePrefs }) {
  const prefs = useValue(prefsAtom);
  const { mode, verbose, topics, modeMut, verboseMut } = useTopicsData();

  return jsxs('div', {
    children: [
      jsx(ListRow, {
        title: 'Routing mode',
        description:
          'Hybrid uses fast local CPU ONNX embeddings first with LLM fallback; LLM routes every message with the auxiliary model; Off pauses topic routing.',
        action: jsx(SegmentedControl, {
          options: MODE_OPTIONS,
          value: mode,
          onChange: (next) => modeMut.mutate(next),
        }),
      }),
      jsx(ToggleRow, {
        label: 'Auto-route messages into topic chats',
        description:
          'Automatically jump to the matching topic chat (or start a fresh chat for a new topic) whenever you send a message.',
        checked: prefs.autoRouteChats !== false,
        onChange: (on) => updatePrefs({ autoRouteChats: on }),
      }),
      jsx(ToggleRow, {
        label: 'Show topic bar above composer',
        description:
          'Displays the active Auto-Topic, quick topic switcher menu, and Side Panel button directly above the chat input.',
        checked: Boolean(prefs.showComposerBar),
        onChange: (on) => updatePrefs({ showComposerBar: on }),
      }),
      jsx(ToggleRow, {
        label: 'Verbose routing footers',
        description:
          'Append the routed topic footer on every reply, not only when switching or creating a topic.',
        checked: verbose,
        onChange: (on) => verboseMut.mutate(on),
      }),
      jsx(ListRow, {
        title: 'Browse topics',
        description: `${topics.length} stored ${topics.length === 1 ? 'topic' : 'topics'} in Auto-Topics.`,
        action: jsxs('div', {
          style: { display: 'flex', alignItems: 'center', gap: '6px' },
          children: [
            jsx(Button, {
              size: 'sm',
              variant: 'secondary',
              onClick: () => openTopicsSidePanel(),
              children: 'Open Side Panel',
            }),
            jsx(Button, {
              size: 'sm',
              variant: 'default',
              onClick: () => host.navigate(ROUTE_PATH),
              children: 'Open Auto-Topics',
            }),
          ],
        }),
      }),
    ],
  });
}

export default {
  id: PLUGIN_ID,
  name: 'Auto-Topics',
  register(ctx) {
    _restClient = typeof ctx.rest === 'function' ? ctx.rest.bind(ctx) : null;
    _preferRest = false;

    const savedPrefs =
      ctx.storage && typeof ctx.storage.get === 'function'
        ? ctx.storage.get('prefs', DEFAULT_PREFS)
        : DEFAULT_PREFS;
    const prefsAtom = atom({ ...DEFAULT_PREFS, ...(savedPrefs || {}) });

    const updatePrefs = (patch) => {
      const next = { ...prefsAtom.get(), ...patch };
      prefsAtom.set(next);
      if (ctx.storage && typeof ctx.storage.set === 'function') {
        ctx.storage.set('prefs', next);
      }
    };

    const subscribeEvent = (eventName, fn) => {
      if (typeof ctx.onEvent === 'function') {
        ctx.onEvent(eventName, fn);
      } else if (typeof host.onEvent === 'function') {
        const off = host.onEvent(eventName, fn);
        if (typeof ctx.onDispose === 'function' && typeof off === 'function') {
          ctx.onDispose(off);
        }
      }
    };

    const invalidateAll = () => {
      queryClient.invalidateQueries({ queryKey: ['auto-topics'] });
    };

    subscribeEvent('plugin.auto-topics.routed', invalidateAll);
    subscribeEvent('plugin.auto-topics.updated', invalidateAll);
    subscribeEvent('message.complete', invalidateAll);
    subscribeEvent('session.info', () => {
      const focused =
        host.state && host.state.focusedStoredSessionId
          ? host.state.focusedStoredSessionId.get()
          : null;
      if (focused) {
        tryFlushPendingBind(focused);
      }
    });

    if (
      host.state &&
      host.state.focusedStoredSessionId &&
      typeof host.state.focusedStoredSessionId.listen === 'function'
    ) {
      const offFocus = host.state.focusedStoredSessionId.listen((nextSid) => {
        if (nextSid) {
          tryFlushPendingBind(nextSid);
        }
      });
      if (typeof ctx.onDispose === 'function' && typeof offFocus === 'function') {
        ctx.onDispose(offFocus);
      }
    }

    // 0. Pre-submit composer middleware: `1 Topic = 1 Real Hermes Chat`.
    // Routes each outgoing message to its matching topic chat (or opens a new chat
    // for a brand-new topic) so you immediately continue the conversation there.
    if (COMPOSER_AREAS && COMPOSER_AREAS.middleware) {
      ctx.register({
        id: 'topic-session-router',
        area: COMPOSER_AREAS.middleware,
        order: 15,
        data: {
          handler: async (draft) => {
            const text = String((draft && draft.text) || '');
            const trimmed = text.trim();
            if (!trimmed || trimmed.startsWith('/')) {
              return draft;
            }
            if (_bypassMiddlewareText !== null && _bypassMiddlewareText === text) {
              _bypassMiddlewareText = null;
              return draft;
            }

            const prefs = prefsAtom.get();
            if (prefs.autoRouteChats === false) {
              return draft;
            }

            const currentStoredId =
              (host.state &&
                host.state.focusedStoredSessionId &&
                host.state.focusedStoredSessionId.get()) ||
              '';

            let routeRes;
            try {
              routeRes = await callBackend('route', {
                text,
                session_id: currentStoredId,
              });
            } catch (_err) {
              return draft;
            }

            if (routeRes && Array.isArray(routeRes.topics)) {
              queryClient.setQueryData(QUERY_KEY, routeRes);
            }

            if (!routeRes || !routeRes.ok || routeRes.action === 'passthrough' || !routeRes.topic_id) {
              return draft;
            }

            const targetSid = String(routeRes.session_id || '').trim();
            const hasAttachments = Boolean(draft.attachments && draft.attachments.length > 0);

            // Case 1: Continuing the current chat (or starting a new topic on an already-blank New Chat).
            if (
              (targetSid && targetSid === currentStoredId) ||
              (!targetSid && !currentStoredId)
            ) {
              if (!currentStoredId) {
                _pendingNewTopicBind = {
                  topicId: routeRes.topic_id,
                  title: routeRes.topic_title || '',
                  armedAt: Date.now(),
                };
              }
              return draft;
            }

            // Case 2: Switching to an existing topic's chat.
            if (targetSid && targetSid !== currentStoredId) {
              // From a blank New Chat (`composerScope === null`), opening the target session
              // and returning `draft` submits directly into `targetSid` (even with attachments!).
              if (!currentStoredId) {
                await openTopicChat(targetSid);
                await new Promise((resolve) => setTimeout(resolve, 20));
                if (host.notify && routeRes.topic_title) {
                  host.notify({
                    kind: 'info',
                    message: `↪ Switched to topic "${routeRes.topic_title}"`,
                  });
                }
                return draft;
              }

              // From an occupied chat: if the user staged binary file/image attachments on this
              // composer, don't drop them via text-only cross-composer submit — let it pass through.
              if (hasAttachments) {
                return draft;
              }

              await openTopicChat(targetSid);
              const sent = await submitToTargetComposer(targetSid, text);
              if (sent) {
                clearStashedDraftForRedirect(currentStoredId, text);
                if (host.notify && routeRes.topic_title) {
                  host.notify({
                    kind: 'info',
                    message: `↪ Switched to topic "${routeRes.topic_title}"`,
                  });
                }
              }
              return null;
            }

            // Case 3: Brand-new topic typed while viewing an existing chat (`!targetSid && currentStoredId`).
            if (!targetSid && currentStoredId) {
              if (hasAttachments) {
                return draft;
              }
              _pendingNewTopicBind = {
                topicId: routeRes.topic_id,
                title: routeRes.topic_title || '',
                armedAt: Date.now(),
              };
              if (typeof host.newChat === 'function') {
                host.newChat();
              } else {
                host.navigate('/');
              }
              const sent = await submitToTargetComposer('new', text);
              if (sent) {
                clearStashedDraftForRedirect(currentStoredId, text);
                if (host.notify && routeRes.topic_title) {
                  host.notify({
                    kind: 'info',
                    message: `✦ New topic "${routeRes.topic_title}"`,
                  });
                }
              }
              return null;
            }

            return draft;
          },
        },
      });
    }

    // Decorate topic-linked rows in the native Chats sidebar with a subtle `↪` mark.
    if (SESSION_ROW_AREAS && SESSION_ROW_AREAS.trailing) {
      ctx.register({
        id: 'session-row-topic-mark',
        area: SESSION_ROW_AREAS.trailing,
        order: 50,
        data: {
          render: ({ sessionId }) => {
            const cached = queryClient.getQueryData(QUERY_KEY);
            const list = cached && Array.isArray(cached.topics) ? cached.topics : [];
            const match = sessionId ? list.find((t) => t.session_id === sessionId) : null;
            if (!match) return null;
            return jsx('span', {
              title: `Auto-Topic: ${match.title}`,
              style: {
                fontSize: '10.5px',
                color: 'var(--ui-text-quaternary)',
                padding: '0 2px',
                userSelect: 'none',
              },
              children: '↪',
            });
          },
        },
      });
    }

    // 1. Full `/auto-topics` workspace page + global 60px rail button (works in Redesign & Classic).
    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: ROUTE_PATH },
      render: () => jsx(AutoTopicsPage, {}),
    });

    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      order: 45,
      data: {
        path: ROUTE_PATH,
        label: 'Auto-Topics',
        codicon: 'layers',
      },
    });

    // 2. Live active-topic bar right above the chat composer.
    if (COMPOSER_AREAS && COMPOSER_AREAS.top) {
      ctx.register({
        id: 'composer-bar',
        area: COMPOSER_AREAS.top,
        order: 20,
        render: () => jsx(ComposerTopicBar, { prefsAtom }),
      });
    }

    // 3. Status bar chip (Classic status bar + Redesign System popover).
    ctx.register({
      id: 'auto-topics-status',
      area: 'statusBar.right',
      order: 40,
      render: () => jsx(AutoTopicsStatusChip, {}),
    });

    // 4. Settings → Plugins → Auto-Topics page (also linked from right-click on the rail icon).
    ctx.registerSettingsPage?.({
      id: 'settings',
      title: 'Auto-Topics',
      icon: 'layers',
      render: () => jsx(AutoTopicsSettings, { prefsAtom, updatePrefs }),
    });

    // 5. Command Palette entries + Mod+Alt+T shortcut (updated to PaletteContribution `{ id, label, run }`).
    ctx.register({
      id: 'open-keybind',
      area: KEYBINDS_AREA,
      data: {
        id: 'auto-topics.open',
        category: 'view',
        defaults: ['mod+alt+t'],
        label: 'Auto-Topics: Open Topics',
        run: () => host.navigate(ROUTE_PATH),
      },
    });

    ctx.register({
      id: 'open-page',
      area: PALETTE_AREA,
      data: {
        id: 'auto-topics.open',
        action: 'auto-topics.open',
        label: 'Auto-Topics: Open Topics',
        keywords: ['topics', 'auto-topics', 'routing', 'sessionless'],
        run: () => host.navigate(ROUTE_PATH),
      },
    });

    ctx.register({
      id: 'open-side-panel',
      area: PALETTE_AREA,
      data: {
        id: 'auto-topics.sidePanel',
        label: 'Auto-Topics: Open in Side Panel',
        keywords: ['topics', 'auto-topics', 'panel', 'sidebar', 'drawer'],
        run: () => openTopicsSidePanel(),
      },
    });

    ctx.register({
      id: 'refresh-topics',
      area: PALETTE_AREA,
      data: {
        id: 'auto-topics.refresh',
        label: 'Auto-Topics: Refresh Topics',
        keywords: ['topics', 'auto-topics', 'refresh', 'reload'],
        run: () => {
          void callBackend('list', {}).then((res) => {
            queryClient.setQueryData(QUERY_KEY, res);
          });
        },
      },
    });
  },
};
