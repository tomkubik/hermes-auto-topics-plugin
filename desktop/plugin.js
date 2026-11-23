/**
 * Auto-Topics Desktop UI plugin for Hermes Agent.
 * Renders a clickable Topics pane + status bar indicator over plugin.auto-topics.* RPC.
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

function AutoTopicsPane() {
  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState(null);

  useEffect(() => {
    const offRouted = host.onEvent('plugin.auto-topics.routed', () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
    });
    const offDone = host.onEvent('message.complete', () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
    });
    return () => {
      if (typeof offRouted === 'function') offRouted();
      if (typeof offDone === 'function') offDone();
    };
  }, [queryClient]);

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => host.request('plugin.auto-topics.list', {}),
    refetchInterval: 5000,
  });

  const turnsQuery = useQuery({
    queryKey: ['auto-topics', 'turns', selectedId],
    queryFn: () => host.request('plugin.auto-topics.turns', { topic_id: selectedId, limit: 8 }),
    enabled: Boolean(selectedId),
  });

  const switchMut = useMutation({
    mutationFn: (topicId) => host.request('plugin.auto-topics.switch', { topic_id: topicId }),
    onSuccess: (res) => {
      queryClient.setQueryData(QUERY_KEY, res);
      if (res && res.switched_to) {
        host.notify({
          kind: 'info',
          message: `Active topic: ${res.switched_to} (next message continues it)`,
        });
      }
    },
  });

  const pinMut = useMutation({
    mutationFn: (topicId) => host.request('plugin.auto-topics.pin', { topic_id: topicId }),
    onSuccess: (res) => {
      queryClient.setQueryData(QUERY_KEY, res);
    },
  });

  const modeMut = useMutation({
    mutationFn: (nextMode) => host.request('plugin.auto-topics.set_mode', { mode: nextMode }),
    onSuccess: (res) => {
      queryClient.setQueryData(QUERY_KEY, res);
    },
  });

  const topics = (data && Array.isArray(data.topics)) ? data.topics : [];
  const mode = (data && data.mode) || 'hybrid';

  const cycleMode = () => {
    const idx = MODES.indexOf(mode);
    const next = MODES[(idx + 1) % MODES.length];
    modeMut.mutate(next);
  };

  const handleSelect = (topic) => {
    setSelectedId((prev) => (prev === topic.id ? null : topic.id));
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
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '6px' },
            children: [
              jsx('span', { style: { fontWeight: 600 }, children: 'Auto-Topics' }),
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
            children: 'Refresh',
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
                description: 'Chat normally — Hermes will sort messages into topics here automatically.',
              })
            : jsx(ScrollArea, {
                style: { flex: 1, minHeight: 0 },
                children: jsx('div', {
                  style: { display: 'flex', flexDirection: 'column', gap: '4px' },
                  children: topics.map((topic) => {
                    const expanded = selectedId === topic.id;
                    return jsxs('div', {
                      key: topic.id,
                      style: {
                        borderRadius: '6px',
                        border: topic.active
                          ? '1px solid var(--ui-accent)'
                          : '1px solid var(--ui-stroke-secondary)',
                        padding: '8px',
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
                          },
                          children: [
                            jsxs('button', {
                              type: 'button',
                              onClick: () => handleSelect(topic),
                              style: {
                                all: 'unset',
                                cursor: 'pointer',
                                display: 'flex',
                                alignItems: 'center',
                                gap: '6px',
                                flex: 1,
                                minWidth: 0,
                                fontWeight: topic.active ? 600 : 500,
                              },
                              children: [
                                jsx(StatusDot, {
                                  status: topic.active ? 'active' : 'idle',
                                }),
                                jsx('span', {
                                  style: {
                                    overflow: 'hidden',
                                    textOverflow: 'ellipsis',
                                    whiteSpace: 'nowrap',
                                  },
                                  children: topic.title,
                                }),
                              ],
                            }),
                            jsx(Button, {
                              size: 'sm',
                              variant: topic.pinned ? 'secondary' : 'ghost',
                              onClick: () => pinMut.mutate(topic.id),
                              title: topic.pinned ? 'Unpin topic' : 'Pin routing to this topic',
                              children: topic.pinned ? 'Pinned' : 'Pin',
                            }),
                          ],
                        }),
                        jsxs('div', {
                          style: {
                            display: 'flex',
                            justifyContent: 'space-between',
                            color: 'var(--ui-text-secondary)',
                            fontSize: '11px',
                          },
                          children: [
                            jsx('span', {
                              children: `${topic.turn_count} ${topic.turn_count === 1 ? 'turn' : 'turns'}`,
                            }),
                            jsx('span', { children: topic.age }),
                          ],
                        }),
                        expanded
                          ? jsx('div', {
                              style: {
                                marginTop: '6px',
                                paddingTop: '6px',
                                borderTop: '1px solid var(--ui-stroke-secondary)',
                                display: 'flex',
                                flexDirection: 'column',
                                gap: '6px',
                                fontSize: '11px',
                              },
                              children: turnsQuery.isLoading
                                ? jsx('span', {
                                    style: { color: 'var(--ui-text-secondary)' },
                                    children: 'Loading turns…',
                                  })
                                : ((turnsQuery.data && turnsQuery.data.turns) || []).length === 0
                                  ? jsx('span', {
                                      style: { color: 'var(--ui-text-secondary)' },
                                      children: 'No turns stored yet.',
                                    })
                                  : turnsQuery.data.turns.map((turn, idx) =>
                                      jsxs('div', {
                                        key: idx,
                                        style: {
                                          display: 'flex',
                                          flexDirection: 'column',
                                          gap: '2px',
                                        },
                                        children: [
                                          jsx('div', {
                                            style: { fontWeight: 500 },
                                            children: `You: ${turn.user}`,
                                          }),
                                          turn.assistant
                                            ? jsx('div', {
                                                style: { color: 'var(--ui-text-secondary)' },
                                                children: `Hermes: ${turn.assistant}`,
                                              })
                                            : null,
                                        ],
                                      })
                                    ),
                            })
                          : null,
                      ],
                    });
                  }),
                }),
              }),
    ],
  });
}

function AutoTopicsStatusChip() {
  const { data } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => host.request('plugin.auto-topics.list', {}),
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
    ctx.register({
      id: 'auto-topics-pane',
      area: 'panes',
      title: 'Auto-Topics',
      data: { placement: 'left', width: '280px' },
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
        run: () => host.request('plugin.auto-topics.list', {}),
      },
    });
  },
};
