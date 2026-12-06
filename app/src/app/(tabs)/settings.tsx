import { router } from 'expo-router';
import { ScrollView, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { Button, Card, Icon, Txt, TAB_TOP } from '@/components/ui';
import { confirm } from '@/lib/confirm';
import { useSession } from '@/lib/session';
import { C } from '@/lib/theme';

export default function SettingsScreen() {
  const insets = useSafeAreaInsets();
  const { connection, me, disconnect } = useSession();
  const host = connection?.server.replace(/^https?:\/\//, '');
  const lastSync = me?.last_sync
    ? new Date(me.last_sync).toLocaleString('fr-FR', { dateStyle: 'medium', timeStyle: 'short' })
    : null;

  return (
    <ScrollView contentInsetAdjustmentBehavior="automatic" contentContainerStyle={[styles.page, { paddingTop: insets.top + TAB_TOP }]}>
      <Txt variant="title">Réglages</Txt>

      <Card style={{ gap: 10 }}>
        <Txt variant="overline">Serveur CardBrain</Txt>
        <Txt variant="strong">{host}</Txt>
        {lastSync ? <Txt variant="small">Dernière synchro Mythic : {lastSync}</Txt> : null}
        {me && !me.can_edit ? (
          <Txt variant="small" style={{ color: C.warning }}>
            Ce jeton lit seulement : reconnecte l’app avec « Connecter l’app iPhone » pour décrire ton rangement.
          </Txt>
        ) : null}
      </Card>

      <Card onPress={() => router.push('/types')} style={styles.line}>
        <Icon name="sliders" size={20} color={C.accent} />
        <View style={{ flex: 1 }}>
          <Txt variant="strong">Types de rangement</Txt>
          <Txt variant="small">Forme, ordre et scan de chaque type</Txt>
        </View>
        <Icon name="chevR" size={16} color={C.muted} />
      </Card>

      <Card style={{ gap: 6 }}>
        <Txt variant="overline">D’où viennent les cartes</Txt>
        <Txt variant="small">
          Mythic Tools dit ce que tu possèdes et dans quelle liste. Le rangement physique (contenants, rangées, ordre) est décrit
          ici et reste dans CardBrain : rien n’est écrit dans Mythic.
        </Txt>
      </Card>

      <Button
        label="Déconnecter l'app"
        icon="logout"
        variant="danger"
        onPress={async () => {
          if (await confirm('Déconnecter l’app ?', 'Il faudra un nouveau code de connexion depuis l’admin.', 'Déconnecter')) {
            await disconnect();
          }
        }}
      />
      {me?.version ? <Txt variant="small" style={{ textAlign: 'center' }}>Serveur {me.version.slice(0, 7)}</Txt> : null}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  page: { padding: 16, paddingBottom: 40, gap: 16 },
  line: { flexDirection: 'row', alignItems: 'center', gap: 12 },
});
