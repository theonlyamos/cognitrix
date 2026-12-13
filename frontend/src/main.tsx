import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.tsx'
import { LanguageRoot, applyLanguage, loadLanguage } from './lib/i18n'
import { installExternalLinkHandler } from './lib/externalLinks'
import { listenForInstall } from './lib/install'

applyLanguage()
// Desktop app: links to other sites open in the default browser.
installExternalLinkHandler()
// The browser's "install this app" offer can come before React draws.
listenForInstall()

// Draw the first screen in the person's language, not English then a flash.
void loadLanguage().finally(() => createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <LanguageRoot>
      <App />
    </LanguageRoot>
  </StrictMode>,
))

// The service worker shows push alerts, receives "Share to Cognitrix" from
// the phone's share sheet and draws an offline page when the server can't be
// reached. It caches nothing, so registering it is harmless.
if ('serviceWorker' in navigator && /^https?:$/.test(window.location.protocol) && !import.meta.env.DEV) {
  window.addEventListener('load', () => { void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {}); });
}
