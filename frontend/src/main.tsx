import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.tsx'
import { LanguageRoot, applyLanguage, loadLanguage } from './lib/i18n'
import { installExternalLinkHandler } from './lib/externalLinks'

applyLanguage()
// Desktop app: links to other sites open in the default browser.
installExternalLinkHandler()

// Draw the first screen in the person's language, not English then a flash.
void loadLanguage().finally(() => createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <LanguageRoot>
      <App />
    </LanguageRoot>
  </StrictMode>,
))

// The service worker shows push alerts and receives "Share to Cognitrix" from
// the phone's share sheet. It caches nothing, so registering it is harmless.
if ('serviceWorker' in navigator && /^https?:$/.test(window.location.protocol) && !import.meta.env.DEV) {
  window.addEventListener('load', () => { void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {}); });
}
