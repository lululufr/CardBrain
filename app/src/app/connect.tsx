// Connect the app to the user's CardBrain server with the code the admin shows (Claude → App iPhone).

import * as Clipboard from 'expo-clipboard';
import { router } from 'expo-router';
import { useState } from 'react';
import { KeyboardAvoidingView, Platform, ScrollView, StyleSheet, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { Button, Card, ErrorBox, Txt, styles as ui } from '@/components/ui';
import { ApiError, parseConnectionCode } from '@/lib/api';
import { useSession } from '@/lib/session';
import { C, F } from '@/lib/theme';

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

        <Card style={{ gap: 10 }}>
          <Txt variant="overline">Connexion</Txt>
          <Txt variant="body">1. Dans l’admin CardBrain : Réglages › Claude › <Txt variant="strong">Connecter l’app iPhone</Txt>.</Txt>
          <Txt variant="body">2. Copie le code, puis reviens ici.</Txt>
        </Card>

        <Button label="Coller le code" icon="paste" onPress={paste} loading={busy} />
        <Button label="Scanner le QR code" icon="scan" variant="secondary" onPress={() => router.push('/scan-code')} disabled={busy} />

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
