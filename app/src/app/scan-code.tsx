// Scan the admin's QR code (shown on another screen) to connect the app.

import { CameraView, useCameraPermissions } from 'expo-camera';
import { router } from 'expo-router';
import { useRef, useState } from 'react';
import { StyleSheet, View } from 'react-native';

import { Button, ErrorBox, Loading, Txt } from '@/components/ui';
import { ApiError, parseConnectionCode } from '@/lib/api';
import { serveQrDecoderLocally } from '@/lib/qr-decoder';
import { useSession } from '@/lib/session';
import { C, R } from '@/lib/theme';

serveQrDecoderLocally();

export default function ScanCodeScreen() {
  const { connect } = useSession();
  const [permission, requestPermission] = useCameraPermissions();
  const [error, setError] = useState<string | null>(null);
  const busy = useRef(false);

  if (!permission) return <Loading />;
  if (!permission.granted) {
    return (
      <View style={styles.page}>
        <Txt variant="body">CardBrain a besoin de la caméra pour lire le QR code de connexion.</Txt>
        <Button label="Autoriser la caméra" onPress={requestPermission} />
      </View>
    );
  }

  return (
    <View style={{ flex: 1, backgroundColor: '#060509' }}>
      <CameraView
        style={StyleSheet.absoluteFill}
        facing="back"
        barcodeScannerSettings={{ barcodeTypes: ['qr'] }}
        onBarcodeScanned={async ({ data }) => {
          if (busy.current) return;
          const conn = parseConnectionCode(data);
          if (!conn) {
            setError('Ce QR code n’est pas un code de connexion CardBrain.');
            return;
          }
          busy.current = true;
          try {
            await connect(conn);
            if (router.canGoBack()) router.back();
          } catch (e) {
            setError(e instanceof ApiError ? e.message : String(e));
            busy.current = false;
          }
        }}
      />
      <View style={styles.frame} pointerEvents="none" />
      <View style={styles.bottom}>
        {error ? <ErrorBox message={error} /> : <Txt variant="body" style={{ textAlign: 'center' }}>Vise le QR code de l’admin</Txt>}
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  page: { flex: 1, padding: 20, gap: 16, justifyContent: 'center' },
  frame: {
    position: 'absolute',
    alignSelf: 'center',
    top: '25%',
    width: 240,
    height: 240,
    borderRadius: R.xl,
    borderWidth: 3,
    borderColor: C.accent,
  },
  bottom: { position: 'absolute', left: 20, right: 20, bottom: 48 },
});
