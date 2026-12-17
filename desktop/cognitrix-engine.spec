# PyInstaller spec for the desktop app's engine (the API server + task worker).
# Build with:  python desktop/scripts/build_engine.py
# Output:      desktop/src-tauri/engine/  (one folder, bundled as a Tauri resource)
#
# --onedir rather than --onefile: a one-file build unpacks itself to a temp
# folder on every start, and the task worker re-runs this same executable, so
# that cost would be paid twice per task run.
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT / 'frontend' / 'dist'), 'frontend/dist'),
    (str(ROOT / 'pyproject.toml'), '.'),
]
# The release signing key's public half, when the build has one
# (build_engine.py): `cognitrix-engine update` checks downloads with it.
_pubkey = ROOT / 'desktop' / 'build' / 'update-pubkey.txt'
if _pubkey.is_file():
    datas.append((str(_pubkey), '.'))
# Built-in skills ship .md files and helper scripts that are read as files.
# cognitrix/webui is the pip package's copy of frontend/dist (added above).
datas += collect_data_files('cognitrix', include_py_files=True, excludes=['**/__pycache__', 'webui/**'])
binaries = []
hiddenimports = collect_submodules('cognitrix')

# Packages that load plugins, drivers or data files by name at runtime.
for package in ('celery', 'kombu', 'billiard', 'uvicorn', 'chromadb', 'onnxruntime',
                'tokenizers', 'odbms', 'mcp', 'sse_starlette', 'tiktoken', 'fitz', 'pymupdf', 'anthropic',
                # odbms' database drivers (compiled modules it imports by name).
                'asyncpg', 'pymongo', 'aiomysql',
                # Run Code's V8 engine (a native library + ICU data) and the ACP SDK.
                'py_mini_racer', 'acp',
                # Terminals on Windows (ConPTY, native module + its DLLs).
                'winpty',
                # Local Whisper dictation (the local-voice extra): imported by name
                # in cognitrix/providers/transcription.py; ships the Silero VAD
                # model as data and native CTranslate2/FFmpeg libraries.
                'faster_whisper', 'ctranslate2', 'av'):
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    except Exception:
        continue
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# Libraries the engine loads on first use, by name (cognitrix.common.lazy and
# cognitrix.common.warmup), so that starting doesn't wait for them. PyInstaller
# follows `import` lines only and would leave these out of the bundle.
# tests/test_fast_start.py checks this list against the code.
LOADED_BY_NAME = [
    'openai', 'PIL', 'PIL.Image', 'PIL.ImageOps', 'bs4', 'httpx2', 'yaml',
    'regex', 'spake2', 'spake2.spake2',
]
hiddenimports += LOADED_BY_NAME

for dist in ('cognitrix', 'celery', 'kombu', 'fastapi', 'uvicorn', 'chromadb', 'openai', 'mcp', 'anthropic'):
    try:
        datas += copy_metadata(dist)
    except Exception:
        pass

a = Analysis(
    [str(ROOT / 'desktop' / 'scripts' / 'engine_entry.py')],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=['tkinter', 'matplotlib', 'IPython', 'pytest'],
    noarchive=False,
    # inflect decorates functions with typeguard's @typechecked at import,
    # which reads their source; ship the .py files next to the bytecode.
    module_collection_mode={'inflect': 'pyz+py', 'typeguard': 'pyz+py'},
)


def _openssl_cryptography_links(found):
    """One OpenSSL in the bundle: the one cryptography was built against.

    Where cryptography has no ready-made wheel (Intel Macs) it is built
    against the machine's OpenSSL, which is newer than the copy Python's own
    ssl module brings. Both are called libssl.3.dylib and only one fits in the
    folder; the older one lacks functions cryptography needs, while Python's
    ssl module runs on either. Which one PyInstaller kept depended on the
    order it met them in.
    """
    if sys.platform != 'darwin':
        return found
    try:
        from PyInstaller.depend import bindepend
        from cryptography.hazmat.bindings import _rust

        linked = {
            Path(path).name: str(path)
            for _, path in bindepend.get_imports(_rust.__file__)
            if path and Path(path).name.startswith(('libssl.', 'libcrypto.'))
        }
    except Exception:
        return found
    return [(dest, linked.get(Path(dest).name, source), kind) for dest, source, kind in found]


a.binaries = _openssl_cryptography_links(a.binaries)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='cognitrix-engine',
    # Console build: the app starts it with CREATE_NO_WINDOW, so no window
    # shows, and stdout/stderr stay real streams that reach the engine log
    # (a windowed build sets them to None, which breaks uvicorn's logging).
    console=True,
    disable_windowed_traceback=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name='engine', upx=False)
