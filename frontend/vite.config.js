var _a, _b;
import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import path from 'path';
import { mkdirSync, readFileSync, writeFileSync } from 'fs';
// Single source of truth for the version: the repo-root pyproject.toml. Read it
// at build time and inject it, so a bump only ever touches pyproject.toml.
var pyproject = readFileSync(path.resolve(__dirname, '../pyproject.toml'), 'utf-8');
var appVersion = (_b = (_a = /^version = "([^"]+)"/m.exec(pyproject)) === null || _a === void 0 ? void 0 : _a[1]) !== null && _b !== void 0 ? _b : '0.0.0';
// Every node_modules file the build puts in the bundle, for the third-party
// notices that ship with the UI (scripts/bundle_webui.py). Written outside
// dist so no build path is served.
var BUNDLED_MODULES_FILE = path.resolve(__dirname, 'node_modules/.cognitrix/bundled-modules.json');
function bundledModules() {
    return {
        name: 'cognitrix-bundled-modules',
        apply: 'build',
        generateBundle: function (_options, bundle) {
            var files = new Set();
            for (var _i = 0, _a = Object.values(bundle); _i < _a.length; _i++) {
                var output = _a[_i];
                if (output.type !== 'chunk')
                    continue;
                for (var _b = 0, _c = Object.entries(output.modules); _b < _c.length; _b++) {
                    var _d = _c[_b], id = _d[0], info = _d[1];
                    var file = id.replace(/^\0/, '').split('?')[0];
                    if (info.renderedLength > 0 && file.includes('node_modules'))
                        files.add(file);
                }
            }
            mkdirSync(path.dirname(BUNDLED_MODULES_FILE), { recursive: true });
            writeFileSync(BUNDLED_MODULES_FILE, JSON.stringify(Array.from(files).sort(), null, 1));
        },
    };
}
export default defineConfig({
    plugins: [react(), bundledModules()],
    define: {
        __APP_VERSION__: JSON.stringify(appVersion),
    },
    resolve: {
        alias: {
            '@': path.resolve(__dirname, './src'),
        },
    },
    // noVNC (the agents' computer live screen) uses top-level await; every
    // browser and webview the app supports runs it.
    build: {
        target: ['es2022', 'chrome89', 'edge89', 'firefox89', 'safari15'],
    },
    optimizeDeps: {
        esbuildOptions: { target: 'es2022' },
    },
    server: {
        proxy: {
            '/api': {
                target: process.env.COGNITRIX_ENGINE_URL || 'http://localhost:8000',
                changeOrigin: true,
                ws: true, // the agents' computer live screen
            },
        },
    },
    test: {
        environment: 'jsdom',
        globals: true,
        setupFiles: './src/test/setup.ts',
        css: true,
    },
});
