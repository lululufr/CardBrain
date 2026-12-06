// Plan: every container with its rows, the lists not described yet, the decks with what is left to do.

import { router } from 'expo-router';
import { RefreshControl, ScrollView, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { FORME_ICON, Gauge, TopView } from '@/components/storage';
import { Button, Card, CardThumb, ErrorBox, Icon, Loading, ManaDot, Pill, Tag, Txt, TAB_TOP } from '@/components/ui';
import type { Container, Plan } from '@/lib/api';
import { useApi } from '@/lib/session';
import { C, R } from '@/lib/theme';

export default function PlanScreen() {
  const insets = useSafeAreaInsets();
  const { data: plan, error, loading, reload } = useApi<Plan>('/plan');

  const groups = new Map<string, Container[]>();
  for (const c of plan?.containers ?? []) {
    const key = c.place ?? '';
    groups.set(key, [...(groups.get(key) ?? []), c]);
  }
  const placed = plan?.containers.reduce((n, c) => n + c.count, 0) ?? 0;
  const toDescribe = plan?.lists.filter((l) => !l.described && l.copies > 0) ?? [];

  return (
    <ScrollView
      contentInsetAdjustmentBehavior="automatic"
      contentContainerStyle={[styles.page, { paddingTop: insets.top + TAB_TOP }]}
      refreshControl={<RefreshControl refreshing={loading && !!plan} onRefresh={reload} tintColor={C.accent} />}>
      <View style={{ gap: 2 }}>
        <Txt variant="title">Rangement</Txt>
        {plan?.described ? (
          <Txt variant="small">
            {placed.toLocaleString('fr-FR')} cartes dans {plan.containers.length} contenant{plan.containers.length > 1 ? 's' : ''}
          </Txt>
        ) : null}
      </View>

      {error ? <ErrorBox message={error.message} onRetry={reload} /> : null}
      {!plan && !error ? <Loading /> : null}

      {plan && !plan.described ? (
        <Card style={{ gap: 12 }}>
          <Txt variant="h2">Décris ton rangement</Txt>
          <Txt variant="small">
            Tes boîtes et classeurs, une seule fois. CardBrain en déduit la place de chaque carte : la rangée et ses deux
            voisines, sans rien saisir carte par carte.
          </Txt>
          <Button label="Ajouter un contenant" icon="plus" onPress={() => router.push('/container/new')} />
        </Card>
      ) : null}

      {[...groups.entries()].map(([place, containers]) => (
        <View key={place} style={{ gap: 10 }}>
          <Txt variant="overline">{place || 'Sans lieu'}</Txt>
          {containers.map((c) => (
            <ContainerTile key={c.id} container={c} />
          ))}
        </View>
      ))}

      {toDescribe.length ? (
        <View style={{ gap: 10 }}>
          <Txt variant="overline">Listes Mythic sans contenant</Txt>
          {toDescribe.map((l) => (
            <Card key={l.id} onPress={() => router.push({ pathname: '/container/[id]', params: { id: 'new', source: String(l.id), name: l.name } })}
              style={styles.line}>
              <View style={{ flex: 1, gap: 2 }}>
                <Txt variant="strong">{l.name}</Txt>
                <Txt variant="small">{l.copies.toLocaleString('fr-FR')} cartes · touche pour lui donner un contenant</Txt>
              </View>
              <Icon name="plus" size={18} color={C.accent} />
            </Card>
          ))}
        </View>
      ) : null}

      {plan?.decks.length ? (
        <View style={{ gap: 10 }}>
          <Txt variant="overline">Decks</Txt>
          {plan.decks.map((d) => {
            const todo = d.todo;
            const mode = todo && todo.take > 0 ? 'monter' : 'ranger';
            return (
              <Card key={d.id} style={styles.line} onPress={() => router.push({ pathname: '/deck/[id]', params: { id: String(d.id), mode } })}>
                <CardThumb uri={d.image_url} width={40} />
                <View style={{ flex: 1, gap: 4 }}>
                  <Txt variant="strong" numberOfLines={1}>{d.name}</Txt>
                  <View style={{ flexDirection: 'row', gap: 6, flexWrap: 'wrap' }}>
                    {!todo ? <Tag label={`${d.cards} cartes`} /> : null}
                    {todo && todo.take > 0 ? <Tag tone="accent" label={`${todo.take} à prendre`} /> : null}
                    {todo && todo.elsewhere > 0 ? <Tag tone="info" label={`${todo.elsewhere} dans d'autres decks`} /> : null}
                    {todo && todo.buy > 0 ? <Tag tone="warning" label={`${todo.buy} à acheter`} /> : null}
                    {todo?.complete ? <Tag tone="success" label="Complet" /> : null}
                  </View>
                </View>
                <Icon name="chevR" size={16} color={C.muted} />
              </Card>
            );
          })}
        </View>
      ) : null}

      {plan?.described ? (
        <Button label="Ajouter un contenant" icon="plus" variant="secondary" onPress={() => router.push('/container/new')} />
      ) : null}
    </ScrollView>
  );
}

function ContainerTile({ container: c }: { container: Container }) {
  return (
    <Card onPress={() => router.push({ pathname: '/container/[id]', params: { id: String(c.id) } })} style={{ gap: 12 }}>
      <View style={styles.line}>
        <View style={styles.badge}>
          <Icon name={FORME_ICON[c.type.forme]} size={20} color={C.accent} />
        </View>
        <View style={{ flex: 1, gap: 2 }}>
          <Txt variant="strong">{c.name}</Txt>
          <Txt variant="small" numberOfLines={1}>
            {c.type.name}
            {c.source?.name ? ` · ${c.source.name}` : ' · sans liste Mythic'}
          </Txt>
        </View>
        <Txt variant="number">
          {c.count.toLocaleString('fr-FR')}
          {c.capacity ? <Txt variant="small"> / {c.capacity.toLocaleString('fr-FR')}</Txt> : null}
        </Txt>
      </View>
      <TopView container={c} />
      <Gauge value={c.count} max={c.capacity} />
      {c.rows.length ? (
        <View style={styles.rows}>
          {c.rows.map((r) => (
            <View key={r.id} style={styles.rowChip}>
              <ManaDot category={r.category} />
              <Txt variant="small" style={{ color: C.text }}>{r.title}</Txt>
              <Pill value={r.count} muted={!r.count} />
            </View>
          ))}
        </View>
      ) : null}
      {c.unplaced ? <Tag tone="warning" label={`${c.unplaced} carte${c.unplaced > 1 ? 's' : ''} sans rangée`} /> : null}
    </Card>
  );
}

const styles = StyleSheet.create({
  page: { padding: 16, paddingBottom: 40, gap: 20 },
  line: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  badge: {
    width: 40,
    height: 40,
    borderRadius: R.md,
    backgroundColor: C.accentSoft,
    alignItems: 'center',
    justifyContent: 'center',
  },
  rows: { flexDirection: 'row', flexWrap: 'wrap', gap: 6 },
  rowChip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
    paddingVertical: 4,
    paddingLeft: 8,
    paddingRight: 4,
    borderRadius: R.full,
    backgroundColor: C.surface2,
  },
});

