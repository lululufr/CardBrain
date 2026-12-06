// One import per weight: the packages' index would put every weight (18 files of Inter) into the web build.
import { Inter_400Regular } from '@expo-google-fonts/inter/400Regular';
import { Inter_500Medium } from '@expo-google-fonts/inter/500Medium';
import { Inter_600SemiBold } from '@expo-google-fonts/inter/600SemiBold';
import { Inter_700Bold } from '@expo-google-fonts/inter/700Bold';
import { SpaceGrotesk_500Medium } from '@expo-google-fonts/space-grotesk/500Medium';
import { SpaceGrotesk_700Bold } from '@expo-google-fonts/space-grotesk/700Bold';
import { useFonts } from 'expo-font';
import { DarkTheme, Stack, ThemeProvider } from 'expo-router';
import * as SplashScreen from 'expo-splash-screen';
import { StatusBar } from 'expo-status-bar';
import { useEffect } from 'react';

import { SessionProvider, useSession } from '@/lib/session';
import { C, F } from '@/lib/theme';

SplashScreen.preventAutoHideAsync();

// A screen opened directly (the web app reloaded on a deck) keeps the tabs underneath: its back arrow leads there.
export const unstable_settings = { anchor: '(tabs)' };

const theme = {
  ...DarkTheme,
  colors: { ...DarkTheme.colors, background: C.bg, card: C.bg, text: C.text, primary: C.accent, border: C.border },
};

export default function RootLayout() {
  const [fontsLoaded] = useFonts({
    Inter_400Regular,
    Inter_500Medium,
    Inter_600SemiBold,
    Inter_700Bold,
    SpaceGrotesk_500Medium,
    SpaceGrotesk_700Bold,
  });
  return (
    <ThemeProvider value={theme}>
      <SessionProvider>
        <StatusBar style="light" />
        {fontsLoaded ? <Screens /> : null}
      </SessionProvider>
    </ThemeProvider>
  );
}

function Screens() {
  const { ready, connection } = useSession();
  useEffect(() => {
    if (ready) SplashScreen.hideAsync();
  }, [ready]);
  if (!ready) return null;
  const connected = !!connection;
  return (
    <Stack
      screenOptions={{
        headerStyle: { backgroundColor: C.bg },
        headerTintColor: C.accent,
        headerTitleStyle: { fontFamily: F.semibold, color: C.text },
        headerShadowVisible: false,
        headerBackButtonDisplayMode: 'minimal',
        contentStyle: { backgroundColor: C.bg },
      }}>
      <Stack.Protected guard={connected}>
        <Stack.Screen name="(tabs)" options={{ headerShown: false }} />
        <Stack.Screen name="deck/[id]" options={{ title: '' }} />
        <Stack.Screen name="container/[id]" options={{ title: 'Contenant' }} />
        <Stack.Screen name="types/index" options={{ title: 'Types de rangement' }} />
        <Stack.Screen name="types/[id]" options={{ title: 'Type de rangement' }} />
      </Stack.Protected>
      <Stack.Protected guard={!connected}>
        <Stack.Screen name="connect" options={{ headerShown: false }} />
        <Stack.Screen name="scan-code" options={{ presentation: 'modal', title: 'Scanner le QR code' }} />
      </Stack.Protected>
    </Stack>
  );
}
