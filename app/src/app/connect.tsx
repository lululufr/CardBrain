// Connect the app to the user's CardBrain server with the code the admin shows (Réglages › Claude › App iPhone).

import * as Clipboard from 'expo-clipboard';
import { router } from 'expo-router';
import { useState } from 'react';
import { KeyboardAvoidingView, Platform, ScrollView, StyleSheet, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { Button, Card, ErrorBox, Icon, Txt, styles as ui } from '@/components/ui';
import { ApiError, parseConnectionCode } from '@/lib/api';
import { useSession } from '@/lib/session';
import { C, F } from '@/lib/theme';

/** Safari on the iPhone, not the app added to the home screen: that one keeps its own storage, so connect there. */
function openedInSafari() {
  if (Platform.OS !== 'web' || typeof navigator === 'undefined') return false;
  const standalone = (navigator as Navigator & { standalone?: boolean }).standalone === true
    || globalThis.matchMedia?.('(display-mode: standalone)').matches;
  return /iPhone|iPad|iPod/.test(navigator.userAgent) && !standalone;
}

export default function ConnectScreen() {
  const insets = useSafeAreaInsets();
  const { connect } = useSession();
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const tryCode = async (text: string) => {
    const conn = parseConnectionCode(text);
    if (!conn) {
      setError('Ce n’est pas un code de connexion CardBrain. Il commence par cardbrain://connect');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await connect(conn);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const paste = async () => {
    const text = await Clipboard.getStringAsync();
    setCode(text);
    await tryCode(text);
  };

  return (
    <KeyboardAvoidingView style={{ flex: 1 }} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
      <ScrollView keyboardShouldPersistTaps="handled" contentContainerStyle={[styles.page, { paddingTop: insets.top + 48 }]}>
        <View style={{ gap: 6 }}>
          <Txt style={styles.brand}>CardBrain</Txt>
          <Txt variant="title">Ton rangement, dans la poche</Txt>
          <Txt variant="small">Le plan de tes boîtes et classeurs, la route pour monter un deck, et où est chaque carte.</Txt>
        </View>

        {openedInSafari() ? (
          <Card style={{ gap: 10, borderWidth: 1, borderColor: C.accent }}>
            <View style={{ flexDirection: 'row', gap: 8, alignItems: 'center' }}>
              <Icon name="plus" size={18} color={C.accent} />
              <Txt variant="strong">D’abord, ajoute CardBrain à l’écran d’accueil</Txt>
            </View>
            <Txt variant="body">Dans Safari : Partager › <Txt variant="strong">Sur l’écran d’accueil</Txt>. Puis ouvre CardBrain depuis son icône et connecte-toi là : la connexion faite ici, dans Safari, n’y passe pas.</Txt>
          </Card>
        ) : null}

        <Card style={{ gap: 10 }}>
          <Txt variant="overline">Connexion</Txt>
          <Txt variant="body">1. Dans l’admin CardBrain : Réglages › Claude › <Txt variant="strong">Connecter l’app iPhone</Txt>.</Txt>
          <Txt variant="body">2. Scanne le QR code qui s’affiche, ou copie le code et colle-le ici.</Txt>
        </Card>

        <Button label="Scanner le QR code" icon="scan" onPress={() => router.push('/scan-code')} disabled={busy} />
        <Button label="Coller le code" icon="paste" variant="secondary" onPress={paste} loading={busy} />

        <View style={{ gap: 8 }}>
          <Txt variant="overline">Ou saisis-le</Txt>
          <TextInput value={code} onChangeText={setCode} placeholder="cardbrain://connect?server=…" placeholderTextColor={C.muted}
            autoCapitalize="none" autoCorrect={false} style={[ui.input, { height: 72, paddingTop: 12 }]} multiline />
          <Button label="Se connecter" variant="secondary" onPress={() => tryCode(code)} disabled={!code.trim() || busy} />
        </View>

        {error ? <ErrorBox message={error} /> : null}
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

const styles = StyleSheet.create({
  page: { padding: 20, paddingBottom: 48, gap: 16 },
  brand: { fontFamily: F.displayBold, fontSize: 15, color: C.accent, letterSpacing: 1, textTransform: 'uppercase' },
});
