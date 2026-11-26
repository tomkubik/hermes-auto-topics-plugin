/**
 * Auto-Topics Desktop UI plugin for Hermes Agent.
 * Renders a crisp Topics header list in the sidebar; clicking any topic opens
 * all of its messages right inside the sidebar and activates that topic.
 */
import { useState, useEffect } from 'react';
import { jsx, jsxs } from 'react/jsx-runtime';
import {
  host,
  useQuery,
  useMutation,
  useQueryClient,
  Button,
  Badge,
  ScrollArea,
  EmptyState,
  GlyphSpinner,
  StatusDot,
  PALETTE_AREA,
} from '@hermes/plugin-sdk';

const QUERY_KEY = ['auto-topics', 'list'];
const MODES = ['hybrid', 'llm', 'off'];
const PREVIEW_LIMIT = 360;

let _restClient = null;
let _preferRest = false;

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
      borderLeft: isUser
        ? '3px solid var(--ui-accent)'
        : '1px solid var(--ui-stroke-secondary)',
      padding: '8px 10px',
      display: 'flex',
      flexDirection: 'column',
      gap: '4px',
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
          color: isUser ? 'var(--ui-accent)' : 'var(--ui-text-secondary)',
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
          fontSize: '12px',
          lineHeight: '1.45',
          whiteSpace: 'pre-wrap',
          wordBreak: 'break-word',
          color: isUser ? 'var(--ui-text-primary)' : 'var(--ui-text-secondary)',
        },
        children: shown,
      }),
      isLong
        ? jsx('button', {
            type: 'button',
            onClick: () => setExpanded((prev) => !prev),
            style: {
              all: 'unset',
              cursor: 'pointer',
              alignSelf: 'flex-start',
              fontSize: '11px',
              color: 'var(--ui-accent)',
              marginTop: '2px',
            },
            children: expanded ? 'Show less' : 'Show full message',
          })
        : null,
    ],
  });
}

function TopicMessagesView({ topic, onBack, onTogglePin }) {
  const turnsQuery = useQuery({
    queryKey: ['auto-topics', 'turns', topic.id],
    queryFn: () => callBackend('turns', { topic_id: topic.id, limit: 200 }),
    enabled: Boolean(topic && topic.id),
    refetchInterval: 5000,
  });

  const turns = (turnsQuery.data && Array.isArray(turnsQuery.data.turns))
    ? turnsQuery.data.turns
    : [];
  const count = turns.length || topic.turn_count || 0;

  return jsxs('div', {
    style: {
      display: 'flex',
      flexDirection: 'column',
      height: '100%',
      minHeight: 0,
      gap: '8px',
    },
    children: [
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
          jsx(Button, {
            size: 'sm',
            variant: 'ghost',
            onClick: onBack,
            children: '← Topics',
          }),
          jsx(Button, {
            size: 'sm',
            variant: topic.pinned ? 'secondary' : 'ghost',
            onClick: () => onTogglePin(topic.id),
            title: topic.pinned ? 'Unpin topic' : 'Pin routing to this topic',
            children: topic.pinned ? 'Pinned' : 'Pin',
          }),
        ],
      }),

      jsxs('div', {
        style: {
          display: 'flex',
          flexDirection: 'column',
          gap: '4px',
          paddingBottom: '6px',
          borderBottom: '1px solid var(--ui-stroke-secondary)',
        },
        children: [
          jsxs('div', {
            style: {
              display: 'flex',
              alignItems: 'center',
              gap: '6px',
            },
            children: [
              jsx(StatusDot, { status: topic.active ? 'active' : 'idle' }),
              jsx('h3', {
                style: {
                  margin: 0,
                  fontSize: '14px',
                  fontWeight: 700,
                  lineHeight: '1.25',
                  color: 'var(--ui-text-primary)',
                },
                children: topic.title,
              }),
            ],
          }),
          jsxs('div', {
            style: {
              display: 'flex',
              alignItems: 'center',
              gap: '6px',
              fontSize: '11px',
              color: 'var(--ui-text-secondary)',
            },
            children: [
              jsx('span', { children: `${count} ${count === 1 ? 'exchange' : 'exchanges'}` }),
              topic.active
                ? jsx(Badge, { variant: 'secondary', children: 'Active' })
                : null,
            ],
          }),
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
                  paddingRight: '4px',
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

function AutoTopicsPane() {
  const queryClient = useQueryClient();
  const [viewingId, setViewingId] = useState(null);

  useEffect(() => {
    const offRouted = host.onEvent('plugin.auto-topics.routed', () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ['auto-topics', 'turns'] });
    });
    const offDone = host.onEvent('message.complete', () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ['auto-topics', 'turns'] });
    });
    return () => {
      if (typeof offRouted === 'function') offRouted();
      if (typeof offDone === 'function') offDone();
    };
  }, [queryClient]);

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => callBackend('list', {}),
    refetchInterval: 5000,
  });

  const switchMut = useMutation({
    mutationFn: (topicId) => callBackend('switch', { topic_id: topicId }),
    onSuccess: (res) => {
      queryClient.setQueryData(QUERY_KEY, res);
    },
  });

  const pinMut = useMutation({
    mutationFn: (topicId) => callBackend('pin', { topic_id: topicId }),
    onSuccess: (res) => {
      queryClient.setQueryData(QUERY_KEY, res);
    },
  });

  const modeMut = useMutation({
    mutationFn: (nextMode) => callBackend('set_mode', { mode: nextMode }),
    onSuccess: (res) => {
      queryClient.setQueryData(QUERY_KEY, res);
    },
  });

  const topics = (data && Array.isArray(data.topics)) ? data.topics : [];
  const mode = (data && data.mode) || 'hybrid';
  const viewingTopic = viewingId ? topics.find((t) => t.id === viewingId) : null;

  const cycleMode = () => {
    const idx = MODES.indexOf(mode);
    const next = MODES[(idx + 1) % MODES.length];
    modeMut.mutate(next);
  };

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
      padding: '10px',
      gap: '8px',
      fontSize: '12px',
    },
    children: viewingTopic
      ? [
          jsx(TopicMessagesView, {
            key: viewingTopic.id,
            topic: viewingTopic,
            onBack: () => setViewingId(null),
            onTogglePin: (id) => pinMut.mutate(id),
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
                    style: { fontSize: '13px', fontWeight: 700 },
                    children: 'Topics',
                  }),
                  topics.length > 0
                    ? jsx(Badge, { variant: 'secondary', children: String(topics.length) })
                    : null,
                  jsx(Badge, {
                    variant: 'secondary',
                    onClick: cycleMode,
                    style: { cursor: 'pointer' },
                    title: 'Click to cycle routing mode (hybrid / llm / off)',
                    children: mode,
                  }),
                ],
              }),
              jsx(Button, {
                size: 'sm',
                variant: 'ghost',
                onClick: () => refetch(),
                title: 'Refresh topics',
                children: '↻',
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
                  description: 'Enable the auto-topics plugin and restart the gateway.',
                })
              : topics.length === 0
                ? jsx(EmptyState, {
                    title: 'No topics yet',
                    description: 'Chat normally — Hermes will group messages into topics here automatically.',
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
                        jsxs('div', {
                          key: topic.id,
                          style: {
                            borderRadius: '8px',
                            border: topic.active
                              ? '1px solid var(--ui-accent)'
                              : '1px solid var(--ui-stroke-secondary)',
                            padding: '10px',
                            display: 'flex',
                            flexDirection: 'column',
                            gap: '6px',
                          },
                          children: [
                            jsxs('button', {
                              type: 'button',
                              onClick: () => handleOpenTopic(topic),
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
                                    jsx(StatusDot, {
                                      status: topic.active ? 'active' : 'idle',
                                    }),
                                    jsx('span', {
                                      style: {
                                        fontSize: '13px',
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
                                jsx('span', {
                                  style: {
                                    color: 'var(--ui-text-quaternary)',
                                    fontSize: '14px',
                                    lineHeight: 1,
                                    flexShrink: 0,
                                  },
                                  children: '›',
                                }),
                              ],
                            }),
                            jsxs('div', {
                              style: {
                                display: 'flex',
                                alignItems: 'center',
                                justifyContent: 'space-between',
                                gap: '6px',
                                paddingLeft: '14px',
                                color: 'var(--ui-text-secondary)',
                                fontSize: '11px',
                              },
                              children: [
                                jsxs('div', {
                                  style: {
                                    display: 'flex',
                                    alignItems: 'center',
                                    gap: '6px',
                                  },
                                  children: [
                                    jsx('span', {
                                      children: `${topic.turn_count} ${topic.turn_count === 1 ? 'exchange' : 'exchanges'}`,
                                    }),
                                    jsx('span', {
                                      style: { color: 'var(--ui-text-quaternary)' },
                                      children: '·',
                                    }),
                                    jsx('span', { children: topic.age }),
                                  ],
                                }),
                                jsx(Button, {
                                  size: 'sm',
                                  variant: topic.pinned ? 'secondary' : 'ghost',
                                  onClick: (e) => {
                                    e.stopPropagation();
                                    pinMut.mutate(topic.id);
                                  },
                                  title: topic.pinned ? 'Unpin topic' : 'Pin routing to this topic',
                                  children: topic.pinned ? 'Pinned' : 'Pin',
                                }),
                              ],
                            }),
                          ],
                        })
                      ),
                    }),
                  }),
        ],
  });
}

function AutoTopicsStatusChip() {
  const { data } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => callBackend('list', {}),
    refetchInterval: 5000,
  });

  const topics = (data && Array.isArray(data.topics)) ? data.topics : [];
  const active = topics.find((t) => t.active);
  const label = active ? `↪ ${active.title}${active.pinned ? ' (pinned)' : ''}` : '↪ Auto-Topics';

  return jsx('span', {
    style: {
      fontSize: '11px',
      color: 'var(--ui-text-secondary)',
      whiteSpace: 'nowrap',
    },
    title: 'Active Auto-Topic',
    children: label,
  });
}

export default {
  id: 'auto-topics',
  name: 'Auto-Topics',
  register(ctx) {
    _restClient = typeof ctx.rest === 'function' ? ctx.rest.bind(ctx) : null;
    _preferRest = false;

    ctx.register({
      id: 'auto-topics-pane',
      area: 'panes',
      title: 'Auto-Topics',
      data: {
        placement: 'left',
        width: '280px',
        collapsible: true,
        hideOnly: true,
        dock: { pane: 'sessions', pos: 'center' },
      },
      render: () => jsx(AutoTopicsPane, {}),
    });

    ctx.register({
      id: 'auto-topics-status',
      area: 'statusBar.right',
      order: 40,
      render: () => jsx(AutoTopicsStatusChip, {}),
    });

    ctx.register({
      id: 'auto-topics-refresh',
      area: PALETTE_AREA,
      data: {
        title: 'Auto-Topics: Refresh Topics',
        run: () => callBackend('list', {}),
      },
    });
  },
};
