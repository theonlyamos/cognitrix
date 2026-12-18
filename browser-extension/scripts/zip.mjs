// Packs the extension for the Chrome Web Store / Edge Add-ons: `npm run zip`.
// Needs the `zip` command; on Windows, zip the listed files by hand instead.
import { execFileSync } from 'node:child_process';
import { readFileSync, rmSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const { version } = JSON.parse(readFileSync(join(root, 'manifest.json'), 'utf8'));
const out = `cognitrix-extension-${version}.zip`;
rmSync(join(root, out), { force: true });
execFileSync('zip', ['-r', '-q', out, 'manifest.json', 'sidepanel.html', 'options.html', 'offscreen.html', 'style.css', 'icons', 'src'], { cwd: root });
console.log(out);
