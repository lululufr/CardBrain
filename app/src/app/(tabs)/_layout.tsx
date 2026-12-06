import { NativeTabs } from 'expo-router/native-tabs';

import { C, F } from '@/lib/theme';

export default function TabsLayout() {
  return (
    <NativeTabs
      backgroundColor={C.bg}
      tintColor={C.accent}
      iconColor={{ default: C.muted, selected: C.accent }}
      labelStyle={{ default: { color: C.muted, fontFamily: F.medium }, selected: { color: C.accent, fontFamily: F.medium } }}>
      <NativeTabs.Trigger name="index">
        <NativeTabs.Trigger.Label>Plan</NativeTabs.Trigger.Label>
        <NativeTabs.Trigger.Icon sf={{ default: 'square.grid.2x2', selected: 'square.grid.2x2.fill' }} md="grid_view" />
      </NativeTabs.Trigger>
      <NativeTabs.Trigger name="search">
        <NativeTabs.Trigger.Label>Où est</NativeTabs.Trigger.Label>
        <NativeTabs.Trigger.Icon sf="magnifyingglass" md="search" />
      </NativeTabs.Trigger>
      <NativeTabs.Trigger name="settings">
        <NativeTabs.Trigger.Label>Réglages</NativeTabs.Trigger.Label>
        <NativeTabs.Trigger.Icon sf={{ default: 'gearshape', selected: 'gearshape.fill' }} md="settings" />
      </NativeTabs.Trigger>
    </NativeTabs>
  );
}
