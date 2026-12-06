// The web app (added to the iPhone's home screen): the tabs at the bottom, as in an iPhone app.

import { Tabs } from 'expo-router/tabs';

import { Icon, type IconName } from '@/components/ui';
import { C, F } from '@/lib/theme';

const TABS: { name: string; title: string; icon: IconName }[] = [
  { name: 'index', title: 'Plan', icon: 'plan' },
  { name: 'search', title: 'Où est', icon: 'search' },
  { name: 'settings', title: 'Réglages', icon: 'settings' },
];

export default function TabsLayout() {
  return (
    <Tabs
      screenOptions={{
        headerShown: false,
        tabBarActiveTintColor: C.accent,
        tabBarInactiveTintColor: C.muted,
        tabBarStyle: { backgroundColor: C.surface, borderTopColor: C.border },
        tabBarLabelStyle: { fontFamily: F.medium, fontSize: 11 },
        sceneStyle: { backgroundColor: C.bg },
      }}>
      {TABS.map((t) => (
        <Tabs.Screen key={t.name} name={t.name}
          options={{ title: t.title, tabBarIcon: ({ color }) => <Icon name={t.icon} size={24} color={String(color)} /> }} />
      ))}
    </Tabs>
  );
}
