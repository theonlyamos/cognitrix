import asyncio
import hashlib
import logging
import secrets
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from cognitrix.app_settings import get as app_setting
from cognitrix.common.security import (
    AuthContext,
    Token,
    authenticate,
    get_auth_context,
    get_current_user,
    jwt_only,
    verify_password,
)
from cognitrix.common.utils import Utils
from cognitrix.models import User

logger = logging.getLogger('cognitrix.log')

RESET_TOKEN_MINUTES = 60


def _hash_token(token: str) -> str:
    """What is stored for a reset or invitation link, so the link itself never is.

    The links are 256 random bits, so there is nothing to guess; the
    stretching is only so a copied database is no help either. The salt is
    fixed because rows are looked up by this value.
    """
    return hashlib.pbkdf2_hmac('sha256', token.encode('utf-8'), b'cognitrix-link-token', 10_000).hex()


def _reset_by_email_ready() -> bool:
    """Reset links need a mail server and this server's own address."""
    from cognitrix.common import email as mailer

    return mailer.configured() and bool(mailer.public_url())


async def _signup_open() -> bool:
    allow = app_setting('COGNITRIX_ALLOW_SIGNUP', '').strip().lower()
    if allow in ('0', 'false', 'no'):
        return False
    if allow in ('1', 'true', 'yes'):
        return True
    return not await User.find_one({})


auth_api = APIRouter(
    prefix='/auth'
)

# Secret key for JWT encoding/decoding


class LoginForm(BaseModel):
    username: str
    password: str
    device_name: str = ''
    """What the app calls this device (the desktop app and CLI send one; browsers are named from their user agent)."""
    device_kind: str = ''


@auth_api.post("/login", response_model=Token)
async def login(form_data: LoginForm, request: Request):
    user = await authenticate(form_data.username, form_data.password)
    from cognitrix import audit

    if not user:
        known = await User.find_one({'email': form_data.username}) if form_data.username else None
        audit.record('sign_in', 'Failed sign-in', user_id=str(known.id) if known else '',
                     actor=str(form_data.username or '')[:200], outcome='failed')
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    audit.record('sign_in', 'Signed in', user_id=str(user.id), actor=str(user.email), outcome='ok')
    from cognitrix import signins

    access_token = await signins.sign_in(user, request, method='password',
                                         name=form_data.device_name, kind=form_data.device_kind)
    return JSONResponse(await _signed_in_body(user, access_token))


async def _signed_in_body(user, access_token: str) -> dict:
    user_data = user.json()
    # Never return the password hash to the client.
    if isinstance(user_data, dict):
        for secret in ('password', 'reset_token_hash', 'reset_expires'):
            user_data.pop(secret, None)
        from cognitrix.agents.access import is_admin

        user_data['is_admin'] = await is_admin(user)

    return {"user": user_data, "access_token": access_token, "token_type": "bearer"}

@auth_api.post("/signup")
async def signup(new_user: User, request: Request):
    # Registration is closed by default once the first account exists: the
    # first person to sign up (the owner, and the default admin) always can,
    # so a fresh install still works. COGNITRIX_ALLOW_SIGNUP=true opens it to
    # everyone; =false closes it even for the first account.
    invite = await _usable_invite(request.query_params.get('invite'), new_user.email)
    if not await _signup_open() and invite is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Open registration is disabled"
        )
    if not Utils.email_is_valid(new_user.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid email address"
        )
    if not new_user.password or len(new_user.password) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 8 characters"
        )

    existing_user = await User.find_one({'email': new_user.email})

    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already registered"
        )
    hashed_password = Utils.hash_password(new_user.password)
    new_user.password = hashed_password
    # Never from the request body: these are set by the server only.
    new_user.role = invite.role if invite is not None else None
    new_user.disabled = None
    new_user.reset_token_hash = None
    new_user.reset_expires = None
    new_user.tokens_valid_after = None

    if invite is not None and not await _claim_invite(invite, new_user.email):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This invitation was already used"
        )
    try:
        await new_user.save()
    except BaseException:
        if invite is not None:
            from cognitrix.models.invite import Invite

            await Invite.update_one({'id': invite.id}, {'used_at': None, 'used_by': None})
        raise
    from cognitrix.tools.utils import invalidate_host_cli_policy_cache

    invalidate_host_cli_policy_cache()
    return {"message": "User created successfully"}


_INVITE_CLAIMS = asyncio.Lock()


async def _claim_invite(invite, email: str) -> bool:
    """Mark the invitation used, once. Two sign-ups racing on one link: one wins."""
    from cognitrix.models.invite import Invite

    async with _INVITE_CLAIMS:
        fresh = await Invite.get(invite.id)
        if fresh is None or fresh.used_at:
            return False
        await Invite.update_one({'id': invite.id}, {'used_at': int(time.time()), 'used_by': email})
        return True


async def _usable_invite(token: str | None, email: str):
    """The invite this token names, if it is unused, unexpired and meant for this email."""
    if not token:
        return None
    from cognitrix.models.invite import Invite

    invite = await Invite.find_one({'token_hash': _hash_token(token)})
    if invite is None or invite.used_at or int(invite.expires_at or 0) < int(time.time()):
        return None
    if invite.email and invite.email.strip().lower() != str(email or '').strip().lower():
        return None
    return invite


@auth_api.get("/options")
async def auth_options(invite: str | None = None, request: Request = None):  # type: ignore[assignment]
    """What the sign-in pages can offer. Public."""

    valid_invite = False
    if invite:
        from cognitrix.models.invite import Invite

        row = await Invite.find_one({'token_hash': _hash_token(invite)})
        valid_invite = bool(row and not row.used_at and int(row.expires_at or 0) >= int(time.time()))
    return {
        'signup_open': await _signup_open() or valid_invite,
        'password_reset_by_email': _reset_by_email_ready(),
        'code_sign_in': signins_on(),
        'passkeys': _passkeys_on(),
        # The desktop app's window can't use passkeys; it does the step in the browser.
        'passkey_handoff': _passkeys_on() and _desktop_engine(),
        # Where passkeys work, for a page opened somewhere they can't (an IP address, plain http).
        'passkey_address': _passkey_address(),
        # A visitor from the tailnet whose Tailscale login is linked to an account: "Continue as ...".
        'tailscale_login': await _tailscale_login(request),
        'server_setup': await _server_setup_pending(),
        # Nobody has an account here yet: the welcome (start fresh, pair, join a team) instead of sign-in.
        'first_run': not await User.find_one({}),
        # The desktop app's own window opens straight in for the one person who uses this device.
        'open_here': _desktop_engine() and open_here_on() and await _only_person() is not None,
        **await _this_device(),
    }


def open_here_on() -> bool:
    return app_setting('COGNITRIX_OPEN_THIS_DEVICE', '').strip().lower() not in ('0', 'false', 'no', 'off')


async def _only_person():
    """The one enabled account on this device, or None when there are none or several."""
    people = [u for u in await User.all() if not getattr(u, 'disabled', None)]
    return people[0] if len(people) == 1 else None


async def _this_device() -> dict:
    """This device's name and how many devices its group has (a count, no names)."""
    try:
        from cognitrix.devices.service import service

        sync = service()
        name = sync.home.identity().name
        group = sync.home.group()
        count = 1
        if group and not group.get('removed') and sync.engine is not None:
            rows = await asyncio.to_thread(sync.engine.devices)
            count = max(1, sum(1 for r in rows if not r.get('removed_at')))
        return {'this_device': str(name or ''), 'devices': count}
    except Exception:  # noqa: BLE001 - the sign-in page works without it
        return {'this_device': '', 'devices': 1}


def _from_app_window(request) -> bool:
    """The desktop app's own window on this PC (a browser on the same PC can't prove that)."""
    from cognitrix.terminals.places import at_this_pc, native_app

    return bool(_desktop_engine() and request is not None and at_this_pc(request) and native_app(request))


class StartHere(BaseModel):
    name: str = Field(max_length=80)
    email: str = Field(default='', max_length=200)
    password: str = Field(default='', max_length=200)


_FIRST_RUN = asyncio.Lock()
LOCAL_EMAIL = 'me@this-device.local'


@auth_api.post('/start-here')
async def start_here(body: StartHere, request: Request):
    """First run: make the person who owns this device and sign them in.

    In the desktop app's own window a name is enough: the device is theirs and
    it opens straight in. Anywhere else (a browser reaching a VM or a team
    install) they also choose an email and password, since others can reach it."""
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail='Type your name.')
    email = body.email.strip().lower()
    app_window = _from_app_window(request)
    if not app_window or email or body.password:
        if not Utils.email_is_valid(email):
            raise HTTPException(status_code=400, detail='Invalid email address')
        if len(body.password) < 8:
            raise HTTPException(status_code=400, detail='Password must be at least 8 characters')
    if app_setting('COGNITRIX_ALLOW_SIGNUP', '').strip().lower() in ('0', 'false', 'no'):
        raise HTTPException(status_code=403, detail='Open registration is disabled')
    if await _server_setup_pending():
        raise HTTPException(status_code=409, detail='Finish setting up this server first.')
    async with _FIRST_RUN:
        if await User.find_one({}):
            raise HTTPException(status_code=409, detail='This device already has its owner. Sign in instead.')
        email = email or LOCAL_EMAIL
        await User(name=name, email=email, role='admin',
                   password=Utils.hash_password(body.password or secrets.token_urlsafe(32))).save()
        from cognitrix.tools.utils import invalidate_host_cli_policy_cache

        invalidate_host_cli_policy_cache()
        user = await User.find_one({'email': email})
    if user is None:
        raise HTTPException(status_code=500, detail='Could not make your account.')
    from cognitrix import audit, signins

    audit.record('sign_in', 'Made the first account on this device', user_id=str(user.id), actor=email, outcome='ok')
    token = await signins.sign_in(
        user, request, method='this_device' if app_window and not body.password else 'password',
        name='Cognitrix desktop app' if app_window else '', kind='desktop' if app_window else '')
    return JSONResponse(await _signed_in_body(user, token))


@auth_api.post('/this-device')
async def open_this_device(request: Request):
    """The desktop app opens straight in for the one person who uses this device
    (Settings › People › "Open the desktop app without signing in" turns it off)."""
    if not (_from_app_window(request) and open_here_on()):
        raise HTTPException(status_code=403, detail='Sign in on this device.')
    user = await _only_person()
    if user is None:
        raise HTTPException(status_code=409, detail='Pick who you are and sign in.')
    from cognitrix import audit, signins

    audit.record('sign_in', 'Opened the desktop app', user_id=str(user.id), actor=str(user.email), outcome='ok')
    token = await signins.sign_in(user, request, method='this_device', name='Cognitrix desktop app', kind='desktop')
    return JSONResponse(await _signed_in_body(user, token))


@auth_api.post('/nearby')
async def nearby_devices():
    """First run only: Cognitrix devices on this network or tailnet, to pair with."""
    if await User.find_one({}):
        raise HTTPException(status_code=403, detail='Sign in first.')
    from cognitrix.devices.service import service

    try:
        found = await asyncio.wait_for(service().find(), timeout=8)
    except Exception:  # noqa: BLE001 - nothing found is fine here
        found = []
    return {'found': [{k: d.get(k) for k in ('device', 'name', 'address', 'via', 'pairing')} for d in found]}


async def _tailscale_login(request) -> str:
    try:
        from cognitrix.tailscale import identity

        seen = await identity.view(request) if request is not None else None
        return seen['login'] if seen and seen['can_sign_in'] else ''
    except Exception:  # noqa: BLE001 - the sign-in page works without it
        return ''


async def _server_setup_pending() -> bool:
    from cognitrix.api.routes.server_setup import setup_pending

    return await setup_pending()


def _passkey_address() -> str:
    from cognitrix.passkeys import passkeys_on, secure_address
    return secure_address() if passkeys_on() else ''


def _passkeys_on() -> bool:
    from cognitrix.passkeys import passkeys_on
    return passkeys_on()


def _desktop_engine() -> bool:
    from cognitrix.passkeys import on_desktop_engine
    return on_desktop_engine()


def signins_on() -> bool:
    from cognitrix.signins import code_signin_on
    return code_signin_on()


class ForgotPassword(BaseModel):
    email: str


class ResetPassword(BaseModel):
    token: str
    new_password: str


@auth_api.post("/forgot")
async def forgot_password(body: ForgotPassword, request: Request):
    """Email a reset link. Always answers the same, so it never reveals
    whether an address has an account."""
    from cognitrix.common import email as mailer

    answer = {"message": "If that address has an account, a reset link is on its way."}
    if not _reset_by_email_ready():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Email is not set up on this server")
    user = await User.find_one({'email': body.email.strip()})
    if user is None or getattr(user, 'disabled', None):
        return answer
    # One link every two minutes per account is plenty.
    expires = int(getattr(user, 'reset_expires', None) or 0)
    if expires - RESET_TOKEN_MINUTES * 60 > time.time() - 120:
        return answer
    token = secrets.token_urlsafe(32)
    await User.update_one({'id': user.id}, {
        'reset_token_hash': _hash_token(token),
        'reset_expires': int(time.time()) + RESET_TOKEN_MINUTES * 60,
    })
    # Never from the request: its Host header is whatever the caller sent.
    base = mailer.public_url()
    try:
        await mailer.send(
            user.email,
            'Reset your Cognitrix password',
            f"Hello {user.name},\n\nOpen this link to choose a new password. It works once and "
            f"expires in {RESET_TOKEN_MINUTES} minutes.\n\n{base}/reset-password?token={token}\n\n"
            "If you did not ask for this, you can ignore this email.\n",
        )
    except mailer.EmailError as exc:
        logger.warning('Could not send a password reset email: %s', exc)
    return answer


@auth_api.post("/reset")
async def reset_password(body: ResetPassword):
    if len(body.new_password) < 8:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password must be at least 8 characters")
    user = await User.find_one({'reset_token_hash': _hash_token(body.token)}) if body.token else None
    if user is None or int(getattr(user, 'reset_expires', None) or 0) < int(time.time()):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This reset link has expired or was already used")
    await User.update_one({'id': user.id}, {
        'password': Utils.hash_password(body.new_password),
        'tokens_valid_after': int(time.time()),
        'reset_token_hash': None,
        'reset_expires': None,
    })
    from cognitrix import signins

    await signins.end_all(str(user.id))
    return {"message": "Password changed. Sign in with the new one."}

class PasswordChange(BaseModel):
    current_password: str
    new_password: str


@auth_api.post("/password")
async def change_password(body: PasswordChange, ctx: Annotated[AuthContext, Depends(jwt_only)]):
    """Change the signed-in person's password. Every other device is signed
    out; this one gets a fresh token back so it stays signed in."""
    # The signed-in user object carries no password hash; read the stored row.
    user = await User.find_one({'email': ctx.user.email})
    if user is None or not verify_password(body.current_password, getattr(user, 'password', '') or ''):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect")
    if len(body.new_password) < 8:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password must be at least 8 characters")
    if body.new_password == body.current_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose a password you are not already using")
    await User.update_one({'id': user.id}, {
        'password': Utils.hash_password(body.new_password),
        'tokens_valid_after': int(time.time()),
    })
    from cognitrix import signins

    await signins.end_all(str(user.id), keep_sid=ctx.sid)
    from cognitrix import audit

    audit.record('settings', 'Changed their password', user_id=str(user.id), actor=str(user.email), outcome='ok')
    access_token = signins.make_token(user, ctx.sid or None)
    return {"access_token": access_token, "token_type": "bearer"}


@auth_api.get("/user")
async def get_user(user: Annotated[User, Depends(get_current_user)]):
    from cognitrix.agents.access import is_admin

    data = user.json()
    for secret in ('password', 'reset_token_hash', 'reset_expires'):
        data.pop(secret, None)
    data['is_admin'] = await is_admin(user)
    return data

@auth_api.post("/refresh")
async def refresh(ctx: Annotated[AuthContext, Depends(get_auth_context)], request: Request):
    """Swap a valid session token for a fresh one, so an app that's in use
    keeps its sign-in instead of hitting the expiry. API keys can't be
    swapped for a session. Tokens revoked by "Sign out of all devices"
    fail here like anywhere else."""
    if ctx.api_key is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API keys can't be exchanged for a session token",
        )
    from cognitrix import signins

    sid = ctx.sid
    if not sid:
        # A token from before per-device sign-ins: give this device its row now,
        # so it shows in Settings, Sign-ins and can be signed out on its own.
        sid = await signins.start(ctx.user, method='earlier', user_agent=request.headers.get('user-agent', ''),
                                  address=signins.client_address(request))
    access_token = signins.make_token(ctx.user, sid)
    return {"access_token": access_token, "token_type": "bearer"}

@auth_api.post("/logout")
async def logout(ctx: Annotated[AuthContext, Depends(get_auth_context)]):
    """End every session token issued so far for this user (all devices).
    API keys are separate and stay valid until revoked."""
    from cognitrix import signins

    await User.update_one({'id': ctx.user.id}, {'tokens_valid_after': int(time.time())})
    await signins.end_all(str(ctx.user.id))
    # Signed out everywhere: no browser keeps getting this person's pushes.
    try:
        from cognitrix.agents.access import owner_key
        from cognitrix.common import webpush
        from cognitrix.models.push_subscription import PushSubscription

        user_key = owner_key(ctx.user)
        await PushSubscription.delete_many({'user_id': user_key})
        webpush.clear_presence(user_key)
    except Exception:
        logger.exception('Could not remove push subscriptions on sign-out')
    return {"message": "Logged out successfully"}
