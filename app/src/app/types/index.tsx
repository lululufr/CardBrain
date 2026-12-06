import { router } from 'expo-router';
import { ScrollView, StyleSheet, View } from 'react-native';

import { FORME_ICON } from '@/components/storage';
import { Button, Card, ErrorBox, Icon, Loading, Tag, Txt } from '@/components/ui';
import type { StorageType } from '@/lib/api';
import { typeSummary } from '@/lib/labels';
import { useApi } from '@/lib/session';
import { C, R } from '@/lib/theme';

export default function TypesScreen() {
  const { data, error, reload } = useApi<{ types: StorageType[] }>('/types');
  return (
    <ScrollView contentInsetAdjustmentBehavior="automatic" contentContainerStyle={styles.page}>
      <Txt variant="small">Chaque contenant suit un type. Le type conseille un scan, tu choisis.</Txt>
      {error ? <ErrorBox message={error.message} onRetry={reload} /> : null}
      {!data && !error ? <Loading /> : null}
      {data?.types.map((t) => (
        <Card key={t.id} style={styles.line} onPress={() => router.push({ pathname: '/types/[id]', params: { id: String(t.id) } })}>
          <View style={styles.badge}><Icon name={FORME_ICON[t.forme]} size={18} color={C.accent} /></View>
          <View style={{ flex: 1, gap: 4 }}>
            <Txt variant="strong">{t.name}</Txt>
            <Txt variant="small">{typeSummary(t)}</Txt>
            {t.forme === 'deck' ? (
              <Tag label="Tous tes decks" />
            ) : t.used ? (
              <Tag label={`${t.used} contenant${t.used > 1 ? 's' : ''}`} />
            ) : null}
          </View>
          <Icon name="chevR" size={16} color={C.muted} />
        </Card>
      ))}
      <Button label="Créer un type" icon="plus" variant="secondary" onPress={() => router.push({ pathname: '/types/[id]', params: { id: 'new' } })} />
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  page: { padding: 16, paddingBottom: 40, gap: 12 },
  line: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  badge: { width: 36, height: 36, borderRadius: R.md, backgroundColor: C.accentSoft, alignItems: 'center', justifyContent: 'center' },
});
