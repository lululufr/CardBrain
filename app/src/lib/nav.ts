import { router, type Href } from 'expo-router';

/** Close an edit screen: back where the user came from, or to `fallback` when the screen was opened directly (a link, a reload). */
export function leave(fallback: Href) {
  if (router.canGoBack()) router.back();
  else router.replace(fallback);
}
