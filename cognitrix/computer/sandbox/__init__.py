"""A sandboxed computer for agents: a Linux desktop in a container that agents
drive with the same driver as the person's own computer, and that the person
can watch and take over.

Layout:

- ``supervisor.py`` runs inside the container. It starts one desktop (an X
  display with its own window manager, live-screen stream and driver worker)
  per agent, and forwards driver calls to that desktop's worker.
- ``worker.py`` runs inside the container, one per desktop: it hosts
  ``Driver(LinuxBackend(), sandbox=True)`` on that desktop's display.
- ``client.py`` runs in the engine: ``RemoteDriver`` (the driver the computer
  tools use when the sandbox is on) and ``SandboxManager`` (starts and finds
  each user's container through Docker).

This module holds the wire format both sides share. It must import nothing
outside the standard library and ``cognitrix.computer``, because the image
ships only that package.
"""
from __future__ import annotations

import base64
import io
import os
import re
import time
from dataclasses import asdict, fields
from typing import Any

from cognitrix.computer import ActionEvent, ActionResult, Element, Snapshot, WindowInfo

SERVICE_PORT = 8790  # supervisor API inside the container
VIEWER_PORT = 6080  # noVNC / websockify inside the container
TOKEN_ENV = 'COGNITRIX_SANDBOX_TOKEN'

# Desktop names are used in file names, process names and URLs.
_NAME = re.compile(r'^[a-z0-9][a-z0-9_-]{0,47}$')


def desktop_name(raw: Any) -> str:
    """A safe desktop name from an agent id or name ('main' when none)."""
    text = re.sub(r'[^a-z0-9_-]+', '-', str(raw or 'main').lower()).strip('-_')[:48] or 'main'
    if not _NAME.match(text):
        text = 'd-' + text[:46]
    return text


# Ask To Take Over: when an agent asked for a desktop to be taken over, and
# when a person last handed it back (in this process), so the waiting tool
# sees a take over that finished before it started looking.
_takeover_asked: dict[str, float] = {}
_handed_back: dict[str, float] = {}


def note_takeover_asked(desktop: str) -> None:
    _takeover_asked[desktop] = time.monotonic()


def note_handed_back(desktop: str) -> None:
    _handed_back[desktop] = time.monotonic()


def takeover_asked_at(desktop: str) -> float | None:
    return _takeover_asked.get(desktop)


def handed_back_at(desktop: str) -> float | None:
    return _handed_back.get(desktop)


def check_name(name: str) -> str:
    if not _NAME.match(name or ''):
        raise ValueError('bad desktop name')
    return name


def window_to_dict(w: WindowInfo | None) -> dict | None:
    return None if w is None else asdict(w)


def window_from_dict(d: dict | None) -> WindowInfo | None:
    if not d:
        return None
    # Only known fields: the sandbox image and this app can be different versions.
    known = {f.name for f in fields(WindowInfo)}
    d = {k: v for k, v in d.items() if k in known}
    d['rect'] = tuple(d.get('rect') or (0, 0, 0, 0))
    return WindowInfo(**d)


def element_to_dict(e: Element) -> dict:
    return {'role': e.role, 'name': e.name, 'value': e.value, 'enabled': e.enabled, 'actions': list(e.actions),
            'rect': list(e.rect), 'state': dict(e.state), 'accelerator': e.accelerator}


def element_from_dict(d: dict) -> Element:
    return Element(role=d.get('role', ''), name=d.get('name', ''), value=d.get('value'),
                   enabled=bool(d.get('enabled', True)), actions=list(d.get('actions') or []),
                   rect=tuple(d.get('rect') or (0, 0, 0, 0)), state=dict(d.get('state') or {}),
                   accelerator=d.get('accelerator', ''))


def snapshot_to_dict(s: Snapshot) -> dict:
    out: dict[str, Any] = {
        'id': s.id, 'window_id': s.window_id, 'elements': [element_to_dict(e) for e in s.elements],
        'origin': list(s.origin), 'size': list(s.size), 'scale': s.scale,
    }
    if s.window_rect is not None:
        out['window_rect'] = [int(v) for v in s.window_rect]
    return out


def snapshot_from_dict(d: dict) -> Snapshot:
    raw_wr = d.get('window_rect')
    window_rect = (
        (int(raw_wr[0]), int(raw_wr[1]), int(raw_wr[2]), int(raw_wr[3]))
        if isinstance(raw_wr, (list, tuple)) and len(raw_wr) == 4
        else None
    )
    return Snapshot(d['id'], int(d['window_id']), [element_from_dict(e) for e in d.get('elements', [])],
                    tuple(d['origin']), tuple(d['size']), float(d['scale']),
                    window_rect=window_rect)


def result_to_dict(r: ActionResult) -> dict:
    out: dict[str, Any] = {'status': r.status, 'message': r.message, 'focus_changed': r.focus_changed}
    if r.diff_text:
        out['diff_text'] = r.diff_text
    if r.image_b64 is not None:
        out['image_b64'] = r.image_b64
        out['image_mime'] = r.image_mime or 'image/jpeg'
    elif r.image_mime and r.image_mime != 'image/jpeg':
        out['image_mime'] = r.image_mime
    if r.settled_ms is not None:
        out['settled_ms'] = r.settled_ms
    if r.snapshot_id is not None:
        out['snapshot_id'] = r.snapshot_id
    if r.elements_after is not None:
        out['elements_after'] = [element_to_dict(e) for e in r.elements_after]
    if r.snapshot_origin is not None:
        out['snapshot_origin'] = [int(r.snapshot_origin[0]), int(r.snapshot_origin[1])]
    if r.snapshot_size is not None:
        out['snapshot_size'] = [int(r.snapshot_size[0]), int(r.snapshot_size[1])]
    if r.snapshot_scale is not None:
        out['snapshot_scale'] = float(r.snapshot_scale)
    return out


def result_from_dict(d: dict) -> ActionResult:
    raw_elements = d.get('elements_after')
    elements_after = (
        [element_from_dict(e) for e in raw_elements]
        if isinstance(raw_elements, list)
        else None
    )
    settled_raw = d.get('settled_ms')
    settled_ms = float(settled_raw) if settled_raw is not None else None
    raw_origin = d.get('snapshot_origin')
    snapshot_origin = (
        (int(raw_origin[0]), int(raw_origin[1]))
        if isinstance(raw_origin, (list, tuple)) and len(raw_origin) == 2
        else None
    )
    raw_size = d.get('snapshot_size')
    snapshot_size = (
        (int(raw_size[0]), int(raw_size[1]))
        if isinstance(raw_size, (list, tuple)) and len(raw_size) == 2
        else None
    )
    raw_scale = d.get('snapshot_scale')
    snapshot_scale = float(raw_scale) if raw_scale is not None else None
    return ActionResult(
        d['status'],
        d['message'],
        bool(d.get('focus_changed')),
        diff_text=str(d.get('diff_text') or ''),
        image_b64=d.get('image_b64') if isinstance(d.get('image_b64'), str) else None,
        image_mime=str(d.get('image_mime') or 'image/jpeg'),
        settled_ms=settled_ms,
        snapshot_id=str(d['snapshot_id']) if d.get('snapshot_id') is not None else None,
        elements_after=elements_after,
        snapshot_origin=snapshot_origin,
        snapshot_size=snapshot_size,
        snapshot_scale=snapshot_scale,
    )


def event_to_dict(e: ActionEvent) -> dict:
    return asdict(e)


def event_from_dict(d: dict) -> ActionEvent:
    return ActionEvent(**d)


def image_to_b64(image: Any) -> str | None:
    if image is None:
        return None
    buf = io.BytesIO()
    image.convert('RGB').save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode()


def image_from_b64(data: str | None) -> Any:
    if not data:
        return None
    from PIL import Image

    return Image.open(io.BytesIO(base64.b64decode(data)))


def token() -> str:
    return os.environ.get(TOKEN_ENV, '')
