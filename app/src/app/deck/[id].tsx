// Monter / Démonter a deck: the stops in shelf order (container › row), each card with its neighbours.
// Ticked cards are kept while the app runs, so leaving the screen does not lose the progress.

import { router, Stack, useLocalSearchParams } from 'expo-router';
import { useRef, useState } from 'react';
import { Pressable, ScrollView, StyleSheet, View, type LayoutChangeEvent, type ScrollViewInstance } from 'react-native';

import { RowBar } from '@/components/storage';
import { Button, Card, CardThumb, Chip, ErrorBox, Icon, Loading, ManaDot, Pill, Tag, Txt, spotText } from '@/components/ui';
import type { DeckRoute, PutAway, RouteItem, Stop } from '@/lib/api';
import { useApi } from '@/lib/session';
import { C, R } from '@/lib/theme';

const ticked = new Map<string, Set<string>>(); // per deck and mode, for the life of the app

function itemKey(stop: Stop, item: RouteItem) {
  return `${stop.container_id ?? stop.list ?? '?'}|${stop.row_id ?? ''}|${item.name}|${item.printing ?? ''}`;
}

export default function DeckScreen() {
  const { id, mode: modeParam } = useLocalSearchParams<{ id: string; mode?: string }>();
  const mode = modeParam === 'ranger' ? 'ranger' : 'monter';
  const path = mode === 'monter' ? `/decks/${id}/route` : `/decks/${id}/put-away`;
  const { data, error, reload } = useApi<DeckRoute & PutAway>(path);
  const store = `${mode}:${id}`;
  const [, refresh] = useState(0);
  const done = ticked.get(store) ?? new Set<string>();
  const scroll = useRef<ScrollViewInstance>(null);
  const offsets = useRef(new Map<number, number>());

  const toggle = (key: string) => {
    const next = new Set(done);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    ticked.set(store, next);
    refresh((n) => n + 1);
  };
  const reset = () => {
    ticked.delete(store);
    refresh((n) => n + 1);
  };
  const setMode = (m: string) => router.setParams({ mode: m });

  const stops = data?.stops ?? [];
  const total = stops.reduce((n, s) => n + s.count, 0);
  const taken = stops.reduce((n, s) => n + s.items.filter((i) => done.has(itemKey(s, i))).reduce((k, i) => k + i.qty, 0), 0);
  const nextStop = stops.findIndex((s) => s.items.some((i) => !done.has(itemKey(s, i))));

  return (
    <>
      <Stack.Screen options={{ title: data?.deck.name ?? '' }} />
      <ScrollView ref={scroll} contentInsetAdjustmentBehavior="automatic" contentContainerStyle={styles.page}>
        <View style={{ flexDirection: 'row', gap: 8 }}>
          <Chip label="Monter" active={mode === 'monter'} onPress={() => setMode('monter')} />
          <Chip label="Démonter" active={mode === 'ranger'} onPress={() => setMode('ranger')} />
        </View>

        {error ? <ErrorBox message={error.message} onRetry={reload} /> : null}
        {!data && !error ? <Loading /> : null}

        {data ? (
          <View style={{ gap: 8 }}>
            <Txt variant="h2">
              {mode === 'monter'
                ? total
                  ? `${total} carte${total > 1 ? 's' : ''} à prendre`
                  : 'Rien à prendre dans tes boîtes'
                : total
                  ? `${total} carte${total > 1 ? 's' : ''} à ranger`
                  : 'Aucune carte de ta collection dans ce deck'}
            </Txt>
            {total ? (
              <>
                <Txt variant="small">
                  {stops.length} arrêt{stops.length > 1 ? 's' : ''}, dans l’ordre de l’étagère · {taken} / {total}{' '}
                  {mode === 'monter' ? 'prises' : 'rangées'}
                </Txt>
                <View style={styles.progress}>
                  <View style={[styles.progressFill, { width: `${(taken / total) * 100}%` }]} />
                </View>
              </>
            ) : null}
            {data.message ? <Tag tone="warning" label={data.message} /> : null}
            {mode === 'ranger' && data.proxies ? <Txt variant="small">{data.proxies} proxy{data.proxies > 1 ? 's' : ''} à garder à part.</Txt> : null}
          </View>
        ) : null}

        {stops.map((stop, si) => (
          <View key={si} onLayout={(e: LayoutChangeEvent) => offsets.current.set(si, e.nativeEvent.layout.y)}>
            <StopCard stop={stop} index={si} done={done} onToggle={toggle} mode={mode} />
          </View>
        ))}

        {mode === 'monter' && data?.elsewhere.length ? (
          <View style={{ gap: 8 }}>
            <Txt variant="overline">Dans d’autres decks</Txt>
            {data.elsewhere.map((c) => (
              <Card key={c.name} style={styles.line}>
                <CardThumb uri={c.image_url} width={32} />
                <View style={{ flex: 1 }}>
                  <Txt variant="strong">{c.name_fr ?? c.name}</Txt>
                  <Txt variant="small">{c.decks?.length ? `Dans ${c.decks.join(', ')}` : 'Dans un autre deck'}</Txt>
                </View>
                {c.qty > 1 ? <Pill value={`×${c.qty}`} muted /> : null}
              </Card>
            ))}
          </View>
        ) : null}

        {mode === 'monter' && data?.to_buy.length ? (
          <View style={{ gap: 8 }}>
            <Txt variant="overline">À acheter</Txt>
            {data.to_buy.map((c) => (
              <Card key={c.name} style={styles.line}>
                <CardThumb uri={c.image_url} width={32} />
                <View style={{ flex: 1 }}>
                  <Txt variant="strong">{c.name_fr ?? c.name}</Txt>
                  {c.name_fr ? <Txt variant="small">{c.name}</Txt> : null}
                </View>
                {c.price_eur ? <Txt variant="small">{c.price_eur.toLocaleString('fr-FR', { style: 'currency', currency: 'EUR' })}</Txt> : null}
              </Card>
            ))}
          </View>
        ) : null}

        {taken ? <Button label="Tout décocher" variant="ghost" icon="undo" onPress={reset} /> : null}
      </ScrollView>
      {nextStop >= 0 && taken > 0 ? (
        <View style={styles.footer}>
          <Button
            label={`Arrêt suivant : ${stops[nextStop].row ?? stops[nextStop].container ?? stops[nextStop].list ?? ''}`}
            onPress={() => scroll.current?.scrollTo({ y: Math.max(0, (offsets.current.get(nextStop) ?? 0) - 8), animated: true })}
          />
        </View>
      ) : null}
    </>
  );
}

function StopCard({ stop, index, done, onToggle, mode }: {
  stop: Stop;
  index: number;
  done: Set<string>;
  onToggle: (key: string) => void;
  mode: 'monter' | 'ranger';
}) {
  const allDone = stop.items.every((i) => done.has(itemKey(stop, i)));
  const title =
    stop.kind === 'row'
      ? [stop.container, stop.row].filter(Boolean).join(' › ')
      : stop.kind === 'no_row'
        ? `${stop.container} · pas de rangée`
        : stop.kind === 'list'
          ? stop.list
          : 'Origine inconnue';
  const subtitle =
    stop.kind === 'row'
      ? [stop.place, stop.precision === 'voisines' || stop.precision === 'case' ? null : 'sans ordre : cherche dans le contenant']
          .filter(Boolean)
          .join(' · ')
      : stop.kind === 'no_row'
        ? stop.message
        : stop.kind === 'list'
          ? 'Liste Mythic sans contenant décrit'
          : mode === 'monter'
            ? 'Mythic ne dit pas dans quelle liste elle est libre'
            : 'Mythic ne dit pas de quelle liste elle vient';
  const markers = stop.precision === 'voisines'
    ? stop.items.map((i, n) => ({ position: i.position ?? 0, label: String(n + 1), done: done.has(itemKey(stop, i)) }))
    : [];

  return (
    <Card style={[{ gap: 10 }, allDone && { opacity: 0.6 }]}>
      <View style={styles.line}>
        <View style={styles.stopNumber}>
          {allDone ? <Icon name="check" size={14} color={C.onAccent} /> : <Txt variant="strong" style={{ color: C.onAccent }}>{index + 1}</Txt>}
        </View>
        {stop.category && stop.category !== '*' ? <ManaDot category={stop.category} size={12} /> : null}
        <View style={{ flex: 1 }}>
          <Txt variant="strong">{title}</Txt>
          {subtitle ? <Txt variant="small">{subtitle}</Txt> : null}
        </View>
        <Pill value={stop.count} muted={allDone} />
      </View>
      {markers.length ? <RowBar category={stop.category} markers={markers} done={allDone} /> : null}
      {!allDone || stop.items.length <= 3
        ? stop.items.map((item, n) => {
            const key = itemKey(stop, item);
            const isDone = done.has(key);
            const spot = spotText(item);
            const shown = item.printed ?? item.name;
            return (
              <Pressable
                key={key}
                accessibilityRole="checkbox"
                accessibilityState={{ checked: isDone }}
                onPress={() => onToggle(key)}
                style={({ pressed }) => [styles.item, isDone && styles.itemDone, pressed && { opacity: 0.8 }]}>
                <CardThumb uri={item.image_url} category={item.category} width={36} />
                <View style={{ flex: 1, gap: 1 }}>
                  <Txt variant="strong" style={isDone && styles.strike} numberOfLines={1}>
                    {markers.length ? `${n + 1}. ` : ''}
                    {shown}
                  </Txt>
                  {shown !== item.name ? <Txt variant="small" numberOfLines={1}>{item.name}</Txt> : null}
                  {spot ? <Txt variant="small" style={{ color: C.accent }} numberOfLines={2}>{spot}</Txt> : null}
                  {item.other_printing ? <Txt variant="small">Autre impression{item.printing ? ` · ${item.printing}` : ''}</Txt> : null}
                </View>
                {item.qty > 1 ? <Pill value={`×${item.qty}`} muted={isDone} /> : null}
                <View style={[styles.check, isDone && styles.checkOn]}>{isDone ? <Icon name="check" size={14} color={C.onAccent} /> : null}</View>
              </Pressable>
            );
          })
        : null}
    </Card>
  );
}

const styles = StyleSheet.create({
  page: { padding: 16, paddingBottom: 120, gap: 16 },
  line: { flexDirection: 'row', alignItems: 'center', gap: 10 },
  progress: { height: 6, borderRadius: R.full, backgroundColor: C.surface2, overflow: 'hidden' },
  progressFill: { height: '100%', borderRadius: R.full, backgroundColor: C.accent },
  stopNumber: {
    width: 26,
    height: 26,
    borderRadius: R.full,
    backgroundColor: C.accent,
    alignItems: 'center',
    justifyContent: 'center',
  },
  item: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 10,
    padding: 6,
    paddingRight: 10,
    borderRadius: R.md,
    backgroundColor: C.surface2,
  },
  itemDone: { opacity: 0.55 },
  strike: { textDecorationLine: 'line-through' },
  check: {
    width: 26,
    height: 26,
    borderRadius: R.full,
    borderWidth: 2,
    borderColor: C.border,
    alignItems: 'center',
    justifyContent: 'center',
  },
  checkOn: { backgroundColor: C.success, borderColor: C.success },
  footer: { position: 'absolute', left: 16, right: 16, bottom: 28 },
});
