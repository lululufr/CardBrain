// Pictures of the storage: a container seen from above (its rows as coloured bands), a row with its markers.

import { StyleSheet, Text, View } from 'react-native';

import type { Container, Forme } from '@/lib/api';
import { C, F, MANA, R } from '@/lib/theme';

import { Icon, type IconName } from './ui';

export const FORME_ICON: Record<Forme, IconName> = { boite: 'box', classeur: 'binder', vrac: 'drawer', deck: 'deck' };

/** The container from above: one band per row, as wide as its share of the cards. */
export function TopView({ container, height = 34 }: { container: Container; height?: number }) {
  const rows = container.rows.length ? container.rows : [{ id: 0, title: container.name, category: '*', count: container.count }];
  const total = rows.reduce((n, r) => n + r.count, 0);
  return (
    <View style={[styles.top, { height }]}>
      {rows.map((r) => (
        <View
          key={r.id}
          style={{
            flexGrow: total ? Math.max(r.count / total, 0.06) : 1,
            flexBasis: 0,
            backgroundColor: MANA[r.category] ?? C.muted,
            opacity: r.count ? 0.85 : 0.25,
          }}
        />
      ))}
    </View>
  );
}

export function Gauge({ value, max }: { value: number; max: number | null }) {
  if (!max) return null;
  const ratio = Math.min(1, value / max);
  return (
    <View style={styles.gauge}>
      <View style={{ width: `${ratio * 100}%`, height: '100%', borderRadius: R.full, backgroundColor: ratio > 0.95 ? C.warning : C.accent }} />
    </View>
  );
}

/** A row seen from the side, with numbered markers where the cards are to be taken or slipped in. */
export function RowBar({ category, markers, done }: { category?: string; markers: { position: number; label: string; done?: boolean }[]; done?: boolean }) {
  return (
    <View style={styles.rowBar} accessibilityElementsHidden importantForAccessibility="no-hide-descendants">
      <View style={[styles.rowFill, { backgroundColor: MANA[category ?? '*'] ?? C.muted, opacity: done ? 0.15 : 0.3 }]} />
      {markers.map((m, i) => (
        <View key={i} style={[styles.marker, { left: `${Math.min(97, Math.max(3, m.position * 100))}%` }, m.done && styles.markerDone]}>
          {m.done ? <Icon name="check" size={11} color={C.onAccent} /> : <Text style={styles.markerLabel}>{m.label}</Text>}
        </View>
      ))}
    </View>
  );
}

const styles = StyleSheet.create({
  top: {
    flexDirection: 'row',
    gap: 3,
    padding: 4,
    borderRadius: R.md,
    backgroundColor: C.cave,
    overflow: 'hidden',
  },
  gauge: { height: 4, borderRadius: R.full, backgroundColor: C.surface2, overflow: 'hidden' },
  rowBar: { height: 30, justifyContent: 'center', marginHorizontal: 4 },
  rowFill: { height: 10, borderRadius: R.full },
  marker: {
    position: 'absolute',
    marginLeft: -12,
    width: 24,
    height: 24,
    borderRadius: R.full,
    backgroundColor: C.accent,
    alignItems: 'center',
    justifyContent: 'center',
    borderWidth: 3,
    borderColor: C.surface,
  },
  markerDone: { backgroundColor: C.success },
  markerLabel: { fontFamily: F.bold, fontSize: 11, color: C.onAccent },
});
