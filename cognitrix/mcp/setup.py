"""Guided setup for the OAuth apps behind Google, GitHub, Slack and Microsoft connections.

Those four don't let Cognitrix register itself, so an admin creates an OAuth
app with each provider once. This module is what Settings > Connected apps >
Set up shows: the steps for each provider with everything to paste already
filled in (redirect address, scopes, a Slack app manifest), a place to save
the client ID and secret without touching the server's environment, and
checks that say what is still wrong.

``check_provider`` proves the client ID and secret without a person signing
in: it trades a made-up code at the provider's token address and reads the
error. A wrong client is refused as such; a right one is told the code is bad.
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

import httpx

from cognitrix.mcp import catalog, native, oauth

HTTP_TIMEOUT = 15
_PROBE_CODE = 'cognitrix-setup-check'

GOOGLE_APIS = (
    'gmail.googleapis.com', 'calendar-json.googleapis.com', 'drive.googleapis.com',
    'docs.googleapis.com', 'sheets.googleapis.com', 'slides.googleapis.com',
    'chat.googleapis.com', 'people.googleapis.com',
    'gmailmcp.googleapis.com', 'calendarmcp.googleapis.com', 'drivemcp.googleapis.com',
    'docsmcp.googleapis.com', 'sheetsmcp.googleapis.com', 'slidesmcp.googleapis.com',
    'chatmcp.googleapis.com', 'workspacemcp.googleapis.com',
)
# Only asked for when an admin offers Google Classroom.
CLASSROOM_APIS = ('classroom.googleapis.com', 'classroommcp.googleapis.com')


def google_apis() -> tuple[str, ...]:
    """The APIs to turn on for the Google apps this server offers."""
    classroom = catalog.get('google-classroom')
    return GOOGLE_APIS + (CLASSROOM_APIS if classroom and catalog.offered(classroom) else ())

# What each provider answers for a wrong client, and for a right client with a bad code.
_BAD_CLIENT = {
    'google': {'invalid_client', 'unauthorized_client', 'deleted_client'},
    'github': {'incorrect_client_credentials', 'not_found'},
    'slack': {'invalid_client_id', 'bad_client_secret', 'invalid_client'},
    # AADSTS700016 (no such app) and AADSTS7000215 (wrong secret).
    'microsoft': {'unauthorized_client', 'invalid_client'},
}
_GOOD_CLIENT = {
    'google': {'invalid_grant'},
    'github': {'bad_verification_code'},
    'slack': {'invalid_code', 'code_already_used'},
    'microsoft': {'invalid_grant'},
}
_BAD_REDIRECT = {'redirect_uri_mismatch', 'bad_redirect_uri'}


def _apps(provider: str) -> list[catalog.CatalogApp]:
    return [a for a in catalog.listed() if a.provider == provider]


def all_scopes(provider: str) -> list[str]:
    """Every scope the provider's apps can ask for, options included."""
    scopes: list[str] = []
    for app in _apps(provider):
        for scope in (*app.scopes, *(s for o in app.options for s in o.scopes)):
            if scope not in scopes:
                scopes.append(scope)
    return scopes


def slack_manifest(redirect_uri: str) -> str:
    return json.dumps({
        'display_information': {
            'name': 'Cognitrix',
            'description': 'Lets my Cognitrix agents search, read and send in Slack as me.',
        },
        'oauth_config': {
            'redirect_urls': [redirect_uri],
            'scopes': {'user': list(catalog.SLACK_SCOPES)},
        },
        'settings': {
            'org_deploy_enabled': False,
            'socket_mode_enabled': False,
            'token_rotation_enabled': False,
        },
    }, indent=2)


def _step(title: str, body: str, *, link: tuple[str, str] | None = None,
          copy: tuple[str, str] | None = None) -> dict[str, Any]:
    step: dict[str, Any] = {'title': title, 'body': body}
    if link:
        step['link'] = {'label': link[0], 'url': link[1]}
    if copy:
        step['copy'] = {'label': copy[0], 'text': copy[1]}
    return step


def _steps(provider: str, redirect_uri: str, base: str) -> list[dict[str, Any]]:
    if provider == 'google':
        return [
            _step('Pick a Google Cloud project',
                  'Use an existing project or create one. Google\'s Workspace MCP servers (Gmail, Calendar, '
                  'Drive, Docs, Sheets, Slides, Chat, Contacts and Search all of Google) are in Google\'s '
                  'Workspace Developer Preview, so the account that owns the project has to join that program '
                  'first.',
                  link=('Open Google Cloud console', 'https://console.cloud.google.com/projectcreate')),
            _step('Turn on the APIs',
                  'Each app needs its normal API and its MCP API. Run this in Cloud Shell, or turn each one on '
                  'under APIs & Services › Library.',
                  copy=('Command', 'gcloud services enable ' + ' '.join(google_apis()))),
            _step('Set up the consent screen',
                  'Under Google Auth Platform, fill in Branding. For Audience pick Internal, or External and '
                  'add every person who will connect as a test user.',
                  link=('Open Google Auth Platform', 'https://console.cloud.google.com/auth/overview')),
            _step('Add the scopes',
                  'Under Data Access › Add or remove scopes, paste these into "Manually add scopes".',
                  copy=('Scopes', '\n'.join(all_scopes('google')))),
            _step('Create the client',
                  'Under Clients › Create client choose "Web application", add the redirect address below as '
                  'an authorized redirect URI, and tick "Use this client for an AI-powered agent". Google refuses '
                  'MCP calls from a client without that tick, so if you made the client earlier, open it and '
                  'tick it now.',
                  copy=('Redirect address', redirect_uri)),
            _step('Let agents send in Chat (optional)',
                  'Only needed for "Send messages" on Google Chat. Open Google Chat API › Configuration, give '
                  'the Chat app a name, avatar address and description, turn "Enable interactive features" off '
                  'and save. Reading Chat works without it.',
                  link=('Open Google Chat API settings',
                        'https://console.cloud.google.com/apis/api/chat.googleapis.com/hangouts-chat')),
            _step('Save the client ID and secret', 'Paste them below, then press Check.'),
        ]
    if provider == 'github':
        return [
            _step('Create an OAuth app',
                  'On GitHub open Settings › Developer settings › OAuth Apps › New OAuth App. Any name works. '
                  'Use the homepage and callback addresses below.',
                  link=('Open GitHub OAuth apps', 'https://github.com/settings/developers'),
                  copy=('Authorization callback URL', redirect_uri)),
            _step('Homepage URL', 'GitHub asks for one; use the address of this server.',
                  copy=('Homepage URL', base)),
            _step('Save the client ID and secret',
                  'Press "Generate a new client secret" on the app\'s page, paste both below, then press Check. '
                  'People can also connect GitHub with a personal access token, which needs none of this.'),
        ]
    if provider == 'microsoft':
        return [
            _step('Open Microsoft Entra',
                  'Sign in to the Entra admin center with an account that has an Entra tenant (a free Azure '
                  'account or a Microsoft 365 work account has one). A plain Outlook.com account on its own '
                  "lands in a directory where apps can't be registered.",
                  link=('Open App registrations',
                        'https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade')),
            _step('Register the app',
                  'Choose New registration. Any name works. Under Supported account types pick "Accounts in any '
                  'organizational directory and personal Microsoft accounts" so both Outlook.com and work '
                  'accounts can connect. Under Redirect URI pick "Web" and paste the address below.'
                  + (' If the portal refuses an http://127.0.0.1 address, save the app without it, then add it '
                     'under Manifest › replyUrlsWithType.' if '//127.0.0.1' in redirect_uri else ''),
                  copy=('Redirect URI', redirect_uri)),
            _step('Add the permissions',
                  'Under API permissions › Add a permission › Microsoft Graph › Delegated permissions, add '
                  'these. None needs admin consent, so people approve them when they connect.',
                  copy=('Delegated permissions', '\n'.join(
                      s for s in all_scopes('microsoft') if s not in ('openid', 'email', 'offline_access'))
                      + '\noffline_access')),
            _step('Create a client secret',
                  'Under Certificates & secrets › New client secret, pick an expiry (at most 24 months) and copy '
                  'its Value, not its Secret ID. When it expires, make a new one and save it here again.'),
            _step('Save the client ID and secret',
                  'The client ID is the "Application (client) ID" on the app\'s Overview page. Paste both below, '
                  'then press Check. If a work tenant blocks people from approving apps themselves, a tenant '
                  'admin can approve it once under Enterprise applications › Permissions.'),
        ]
    return [
        _step('Create a Slack app from this manifest',
              'On api.slack.com/apps choose Create New App › From a manifest, pick your workspace and paste '
              'this. It sets the redirect address and the permissions. Keep the app internal to your '
              'workspace: Slack only lets internal apps (or ones in its Marketplace) use its MCP server.',
              link=('Open Slack apps', 'https://api.slack.com/apps?new_app=1'),
              copy=('App manifest', slack_manifest(redirect_uri))),
        _step('Save the client ID and secret',
              'They are on the app\'s Basic Information page under App Credentials. Paste both below, then '
              'press Check. If your workspace needs admin approval for apps, ask an admin to approve it.'),
    ]


def _redirect_problem(provider: str, redirect_uri: str) -> str | None:
    parsed = urlparse(redirect_uri)
    host = (parsed.hostname or '').lower()
    local = host in ('localhost', '127.0.0.1', '::1')
    if parsed.scheme == 'https':
        return None
    if provider == 'slack':
        return 'Slack only accepts https redirect addresses. Put this server behind https and set its public address in Settings, Advanced.'
    if provider in ('google', 'microsoft') and not local:
        label = catalog.PROVIDER_LABEL[provider]
        return f'{label} only accepts http for localhost. Put this server behind https and set its public address in Settings, Advanced.'
    return None


def describe(provider: str, base: str) -> dict[str, Any]:
    """What the setup page shows for one provider. Never the secret."""
    redirect_uri = oauth.provider_callback_url(base, provider)
    source = catalog.credentials_source(provider)
    creds = catalog.provider_credentials(provider)
    prefix = provider.upper()
    return {
        'id': provider,
        'label': catalog.PROVIDER_LABEL[provider],
        'source': source,
        'can_edit': True,
        'client_id': creds[0] if creds else '',
        'env_vars': [f'{prefix}_CLIENT_ID', f'{prefix}_CLIENT_SECRET'],
        'redirect_uri': redirect_uri,
        'redirect_problem': _redirect_problem(provider, redirect_uri),
        'apps': [a.name for a in _apps(provider)],
        'steps': _steps(provider, redirect_uri, base),
    }


def _check(label: str, ok: bool | None, detail: str = '') -> dict[str, Any]:
    """ok None means "couldn't tell"."""
    return {'label': label, 'ok': ok, 'detail': detail}


async def check_provider(provider: str, base: str) -> dict[str, Any]:
    """Check a provider's saved OAuth app. ``ok`` is true when nothing is known to be wrong."""
    label = catalog.PROVIDER_LABEL[provider]
    redirect_uri = oauth.provider_callback_url(base, provider)
    checks: list[dict[str, Any]] = []
    creds = catalog.provider_credentials(provider)
    checks.append(_check('Client ID and secret are saved', creds is not None,
                         '' if creds else 'Paste both and press Save first.'))
    problem = _redirect_problem(provider, redirect_uri)
    checks.append(_check('The redirect address can be used', problem is None, problem or redirect_uri))
    if creds is not None:
        form = {
            'grant_type': 'authorization_code', 'code': _PROBE_CODE, 'redirect_uri': redirect_uri,
            'client_id': creds[0], 'client_secret': creds[1],
        }
        error = ''
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                response = await client.post(oauth.PROVIDER_ENDPOINTS[provider]['token'], data=form,
                                             headers={'Accept': 'application/json'})
            data = response.json() if response.content else {}
            error = str(data.get('error') or '') if isinstance(data, dict) else ''
        except (httpx.HTTPError, ValueError):
            checks.append(_check(f'{label} accepts the client', None, f"Couldn't reach {label}. Try again in a moment."))
        else:
            if error in _BAD_CLIENT[provider]:
                checks.append(_check(f'{label} accepts the client', False,
                                     f"{label} doesn't recognise this client ID and secret. Copy them again."))
            elif error in _BAD_REDIRECT:
                checks.append(_check(f'{label} accepts the client', True))
                checks.append(_check('The redirect address is registered', False,
                                     f'Add {redirect_uri} to the app\'s redirect addresses.'))
            elif error in _GOOD_CLIENT[provider]:
                checks.append(_check(f'{label} accepts the client', True))
            else:
                checks.append(_check(f'{label} accepts the client', None,
                                     f'{label} gave an answer this check doesn\'t know ({error or response.status_code}).'))
    return {'ok': all(c['ok'] is not False for c in checks) and creds is not None, 'checks': checks}


async def check_connection(row: Any) -> dict[str, Any]:
    """Try a person's own connection: sign-in, the app's server, and its options."""
    from cognitrix.mcp import apps, composio, registry
    from cognitrix.mcp.client import get_dynamic_client

    name = str(row.description or row.name) if composio.is_app(row) else oauth.app_name(row)
    app = catalog.get(getattr(row, 'catalog_id', None))
    config = registry.config_from_row(row)
    client = await get_dynamic_client()
    checks: list[dict[str, Any]] = []

    if client.is_connected(config.key):
        await client.disconnect_from_server(config.key)
    problem = await registry.prepare(client, config)
    if problem and problem.startswith(registry.SIGN_IN_NEEDED):
        checks.append(_check('Signed in', False, f'Press Connect next to {name} to sign in again.'))
        return {'ok': False, 'checks': checks, 'tools': 0}
    checks.append(_check('Signed in', True, str(row.account or '')))
    if problem:
        hint = problem
        if app and app.provider == 'google':
            hint = (f"Couldn't open {name}'s server. Usually the {name} MCP API isn't turned on in the Google "
                    'Cloud project yet, or the account is not in the Workspace Developer Preview.')
        elif app and app.provider == 'slack':
            hint = ("Couldn't open Slack's server. Check that the Slack app is internal to your workspace "
                    'and approved by a workspace admin.')
        checks.append(_check(f"{name}'s server answers", False, hint))
        return {'ok': False, 'checks': checks, 'tools': 0}
    if native.is_native_app(row):
        from cognitrix.mcp import outlook

        try:
            who = await outlook.check(await oauth.access_token(row))
            checks.append(_check(f'{name} answers', True, who))
        except native.NativeToolError as exc:
            checks.append(_check(f'{name} answers', False, str(exc)))
        except (oauth.ReconnectNeeded, httpx.HTTPError):
            checks.append(_check(f'{name} answers', False, f'Press Connect next to {name} to sign in again.'))
    tools = await apps.list_tools(client, config)
    if not native.is_native_app(row):
        checks.append(_check(f"{name}'s server answers", bool(tools),
                             f'{len(tools)} tools' if tools else 'It connected but offers no tools.'))
    for chosen in catalog.chosen_options(app, row):
        granted = native.option_granted(row, chosen)
        checks.append(_check(chosen.label, granted,
                             '' if granted else f'Press Reconnect so {name} can grant this permission.'))
    return {'ok': all(c['ok'] is not False for c in checks), 'checks': checks, 'tools': len(tools)}
