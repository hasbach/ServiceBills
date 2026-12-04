import { createContext, useContext, useEffect, useState } from 'react';

const UiPrefsContext = createContext();
const getMedia = () => window.matchMedia?.('(prefers-color-scheme: dark)');

function readPreference(key) {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function savePreference(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Preferences still apply for this session.
  }
}

export function UiPrefsProvider({ children }) {
  const [themePref, setThemePref] = useState(() => {
    const saved = readPreference('sb.themePref');
    return ['light', 'dark', 'system'].includes(saved) ? saved : 'system';
  });
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => readPreference('sb.sidebarCollapsed') === 'true');
  const [systemDark, setSystemDark] = useState(() => Boolean(getMedia()?.matches));

  useEffect(() => {
    const media = getMedia();
    if (!media) return undefined;
    const onChange = (event) => setSystemDark(event.matches);
    onChange(media);
    if (media.addEventListener) {
      media.addEventListener('change', onChange);
      return () => media.removeEventListener('change', onChange);
    }
    media.addListener?.(onChange);
    return () => media.removeListener?.(onChange);
  }, []);

  useEffect(() => savePreference('sb.themePref', themePref), [themePref]);
  useEffect(() => savePreference('sb.sidebarCollapsed', String(sidebarCollapsed)), [sidebarCollapsed]);

  const resolvedMode = themePref === 'system' ? (systemDark ? 'dark' : 'light') : themePref;
  return (
    <UiPrefsContext.Provider value={{ themePref, setThemePref, resolvedMode, sidebarCollapsed, setSidebarCollapsed }}>
      {children}
    </UiPrefsContext.Provider>
  );
}

export const useUiPrefs = () => useContext(UiPrefsContext);
