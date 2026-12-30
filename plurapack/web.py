"""FastAPI dashboard server sharing Plurapack's existing SQLite Store."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import uvicorn
from fastapi import Depends, FastAPI, File, Form as FormField, HTTPException, Request, Response, UploadFile, status
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

from .storage import ApiToken, Form, Front, Group, Member, ProxyTag, Store, System, proxy_tag_arguments
from .login import LOGIN_START_WINDOW, LoginError, LoginService, LoginStartLimiter
from .web_auth import (COOKIE_NAME, SESSION_LIFETIME, WebUser, cookie_secure,
                       create_session_cookie, require_authenticated_user)
from .web_models import (ActiveGroupUpdate, ApiTokenCreate, FormCreate, FormPatch, FrontUpdate,
                         GroupCreate, GroupMemberUpdate, GroupPatch, MemberCreate,
                         MemberPatch, ProxyTagUpdate, ProxyTagsUpdate, SystemPatch)
from .web_models import VoicePatch, VoiceShortcutUpdate
from .imagehost import ImageHost, ImageHostError
from .voice_service import VoiceService, selected_voice_type, voice_json
from .voice_storage import ForgejoVoiceStorage, VoiceStorageError
from .browser_audio import BrowserAudioStore
from .config import resolve_database_path, resolve_voice_max_reference_seconds
from .public_api import API_PREFIX, CORS_HEADERS, add_cors, api_rate_limiter, create_public_api
from .transfer import MAX_FILE_SIZE, TransferError, export_system, import_system

ROOT = Path(__file__).resolve().parent.parent


def asset_version(path: Path) -> str:
    """Return a short, stable version identifier derived from an asset's contents."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def render_dashboard_index(static_root: Path) -> str:
    """Render the dashboard page with deployment-specific content hashes."""
    versions = {
        "{{STYLES_VERSION}}": asset_version(static_root / "styles.css"),
        "{{HELPERS_VERSION}}": asset_version(static_root / "dashboard_helpers.js"),
        "{{APP_VERSION}}": asset_version(static_root / "app.js"),
        "{{VOICE_VERSION}}": asset_version(static_root / "voice_playback.js"),
    }
    page = (static_root / "index.html").read_text(encoding="utf-8")
    for placeholder, version in versions.items():
        page = page.replace(placeholder, version)
    return page


class LoginCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    browser_secret: str


def form_json(form: Form, store: Store | None = None) -> dict[str, Any]:
    return {"id": form.id, "memberId": form.member_id, "displayName": form.display_name,
            "picture": form.avatar, "soma": form.soma, "pronouns": form.pronouns,
            "prefix": form.prefix, "suffix": form.suffix, "banner": form.banner,
            "nickname": form.nickname,
            "proxyTags": ([tag.__dict__ for tag in store.proxy_tags(form_id=form.id)]
                          if store else [{"prefix": form.prefix, "suffix": form.suffix}]
                          if form.prefix or form.suffix else [])}


def voice_shortcuts_json(store: Store, member: Member, forms: list[Form]) -> list[dict[str, Any]]:
    """Every member and form proxy tag with the custom voice it speaks in, if any."""
    owners = [(None, None, store.tag_voices(member_id=member.id))]
    owners += [(form.id, form.display_name, store.tag_voices(form_id=form.id)) for form in forms]
    return [{"formId": form_id, "formName": form_name, "prefix": tag.prefix, "suffix": tag.suffix,
             "voiceId": voice.id if voice else None}
            for form_id, form_name, tags in owners for tag, voice in tags]


def member_json(store: Store, member: Member,
                front: Front | list[Front] | None = None) -> dict[str, Any]:
    forms = store.forms_for_member(member.id)
    return {"id": member.id, "systemId": member.system_id, "name": member.name,
            "alias": member.alias, "pronouns": member.pronouns, "color": member.color or "#7765A8",
            "avatar": member.avatar, "description": member.description,
            "prefix": member.prefix, "suffix": member.suffix, "proxy": f"{member.prefix}{member.suffix}",
            "proxyTags": [tag.__dict__ for tag in store.proxy_tags(member_id=member.id)],
            "banner": member.banner,
            "defaultFormId": member.default_form_id,
            "fronting": any(item.member.id == member.id for item in _front_list(front)),
            "forms": [form_json(form, store) for form in forms],
            "voice": {"configured": member.voice_reference is not None,
                      "selectedType": selected_voice_type(store, member),
                      "selectedReference": member.voice_reference,
                      "settings": json.loads(member.voice_settings), "playback": member.playback,
                      "customVoices": [voice_json(voice) for voice in store.member_voices(member.id)],
                      "shortcuts": voice_shortcuts_json(store, member, forms),
                      "supportedPlayback": ["off", "local", "send", "both"],
                      "speechFormatting": bool(member.speech_formatting),
                      "strikethroughSpeech": member.strikethrough_speech}}


def group_json(store: Store, account_id: str, group: Group) -> dict[str, Any]:
    members = store.group_members(account_id, group.id)
    return {"id": group.id, "systemId": group.system_id, "name": group.name,
            "alias": group.alias, "avatar": group.avatar, "banner": group.banner,
            "memberIds": [member.id for member in members]}


def system_json(store: Store, account_id: str, system: System) -> dict[str, Any]:
    front, autoproxy = store.current_fronts(account_id), store.autoproxy(account_id)
    active_group = store.active_group(account_id)
    return {"id": system.id, "displayName": system.display_name, "name": system.display_name,
            "description": system.description, "logo": system.logo, "banner": system.banner, "tag": system.system_tag,
            "showSystemTag": bool(system.show_system_tag),
            "members": [member_json(store, member, front) for member in store.members_for_system(system.id)],
            "groups": [group_json(store, account_id, group)
                       for group in store.groups_for_system(system.id)],
            "activeGroupId": active_group.id if active_group else None,
            "front": front_json(front),
            "autoproxy": {"memberId": autoproxy.member.id if autoproxy.member else None,
                          "autofront": autoproxy.autofront},
            "voiceMutes": voice_mutes_json(store, account_id)}


def voice_mutes_json(store: Store, account_id: str) -> dict[str, Any]:
    """Where the system's speech is off: servers, single group chats, or every group chat."""
    chats = store.voice_muted_group_chats(account_id)
    return {"servers": store.voice_muted_servers(account_id),
            "groupChats": [chat for chat in chats if chat != "*"],
            "allGroupChats": "*" in chats}


def _front_list(front: Front | list[Front] | None) -> list[Front]:
    if front is None:
        return []
    return [front] if isinstance(front, Front) else list(front)


def front_json(front: Front | list[Front] | None) -> dict[str, Any]:
    """Every fronter in order, plus the first one's IDs for older single-fronter clients."""
    fronts = _front_list(front)
    primary = fronts[0] if fronts else None
    return {"memberId": primary.member.id if primary else None,
            "formId": primary.form.id if primary and primary.form else None,
            "fronters": [{"memberId": item.member.id, "formId": item.form.id if item.form else None}
                         for item in fronts]}


def api_token_json(token: ApiToken) -> dict[str, Any]:
    """Describe a token without its secret, which is never stored."""
    return {"id": token.id, "name": token.name, "scope": token.scope,
            "createdAt": token.created_at, "lastUsedAt": token.last_used_at}


def create_app(store: Store | None = None, static_root: Path | None = ROOT,
               browser_audio: BrowserAudioStore | None = None,
               voice_service: VoiceService | None = None,
               image_host: ImageHost | None = None) -> FastAPI:
    app = FastAPI(title="Plurapack Web API", version="1")
    if store is None:
        database = resolve_database_path()
        store = Store(database)
    else:
        database = store.path
    app.state.store = store
    app.state.browser_audio = browser_audio or BrowserAudioStore.configured(database)
    if voice_service is None:
        # Parse shared settings outside optional-storage detection so a bad
        # duration fails consistently instead of disabling only the dashboard.
        duration = resolve_voice_max_reference_seconds()
        try:
            maximum = int(os.getenv("VOICE_MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))
            voice_service = VoiceService(store, ForgejoVoiceStorage.configured(), maximum, duration)
        except ValueError:
            voice_service = None
    app.state.voice_service = voice_service
    app.state.image_host = image_host if image_host is not None else ImageHost.from_environment()
    app.state.login_service = LoginService(app.state.store)
    app.state.login_start_limiter = LoginStartLimiter(
        int(os.getenv("PLURAPACK_LOGIN_START_LIMIT", "10"))
    )
    app.state.api_rate_limiter = api_rate_limiter()

    @app.middleware("http")
    async def public_api_cors(request: Request, call_next: Callable[..., Any]) -> Response:
        """Let pages on any origin read the token-authenticated v1 API, and only that API."""
        if not request.url.path.startswith(API_PREFIX):
            return await call_next(request)
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS_HEADERS)
        return add_cors(await call_next(request))

    @app.middleware("http")
    async def prevent_api_caching(request: Request, call_next: Callable[..., Any]) -> Response:
        """Never let a browser or hosting proxy reuse account-specific API state."""
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, private"
        return response

    @app.exception_handler(HTTPException)
    async def api_http_error(request: Request, exc: HTTPException) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"message": str(exc.detail)}, status_code=exc.status_code,
                                headers=exc.headers)
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"] if part != "body")
        message = f"{location}: {first['msg']}" if location else str(first["msg"])
        return JSONResponse({"message": message}, status_code=422)

    def db(request: Request) -> Store:
        return request.app.state.store

    async def run(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    async def authorized(system_id: str, user: WebUser, store: Store) -> System:
        system = await run(store.system_info, system_id)
        if system is None:
            raise HTTPException(404, "Resource not found")
        if not await run(store.account_has_system, user.id, system_id):
            raise HTTPException(403, "You do not have access to this system")
        return system

    async def owned_member(system_id: str, member_id: str, user: WebUser, store: Store) -> Member:
        await authorized(system_id, user, store)
        member = await run(store.member_selected, user.id, member_id)
        if member is None or member.system_id != system_id:
            raise HTTPException(404, "Resource not found")
        return member

    async def owned_form(system_id: str, member_id: str, form_id: str,
                         user: WebUser, store: Store) -> Form:
        await owned_member(system_id, member_id, user, store)
        selected = await run(store.form_selected, user.id, form_id)
        if selected is None or selected[0].member_id != member_id:
            raise HTTPException(404, "Resource not found")
        return selected[0]

    async def owned_group(system_id: str, group_id: str, user: WebUser,
                          store: Store) -> Group:
        await authorized(system_id, user, store)
        group = await run(store.group_selected, user.id, group_id)
        if group is None or group.id != group_id or group.system_id != system_id:
            raise HTTPException(404, "Resource not found")
        return group

    def voices(request: Request) -> VoiceService:
        service = request.app.state.voice_service
        if service is None:
            raise HTTPException(503, "Custom voice storage is not configured")
        return service

    app.include_router(create_public_api())

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/auth/login/start")
    async def start_login(request: Request) -> dict[str, Any]:
        # Deliberately use the directly connected peer. Forwarded headers are
        # attacker-controlled unless proxy trust is configured outside the app.
        client = request.client.host if request.client else "unknown"
        if not request.app.state.login_start_limiter.allow(client):
            raise HTTPException(429, "Too many login attempts; try again shortly",
                                headers={"Retry-After": str(LOGIN_START_WINDOW)})
        attempt = await asyncio.to_thread(request.app.state.login_service.start)
        return {"attemptId": attempt.id, "code": attempt.code,
                "browserSecret": attempt.browser_secret, "expiresIn": attempt.expires_in,
                "commandPrefix": os.getenv("PLURAPACK_PREFIX", "p;")}

    @app.get("/api/auth/login/{attempt_id}")
    async def login_status(attempt_id: str, request: Request) -> dict[str, str]:
        try:
            current = await asyncio.to_thread(request.app.state.login_service.status, attempt_id)
        except LoginError as error:
            raise HTTPException(404, str(error)) from error
        return {"status": current}

    @app.post("/api/auth/login/{attempt_id}/complete")
    async def complete_login(attempt_id: str, body: LoginCompletion, request: Request) -> Response:
        # Check session configuration before atomically consuming the attempt.
        try:
            create_session_cookie(WebUser("configuration-check", "configuration-check"), 1)
        except RuntimeError as error:
            raise HTTPException(503, "Dashboard authentication is not configured") from error
        try:
            user = await asyncio.to_thread(
                request.app.state.login_service.complete, attempt_id, body.browser_secret)
        except LoginError as error:
            raise HTTPException(400, str(error)) from error
        response = JSONResponse({"status": "authenticated"})
        response.set_cookie(COOKIE_NAME, create_session_cookie(user), max_age=SESSION_LIFETIME,
                            httponly=True, secure=cookie_secure(), samesite="lax", path="/")
        return response

    @app.post("/api/auth/logout", status_code=204)
    async def logout() -> Response:
        response = Response(status_code=204)
        response.delete_cookie(COOKIE_NAME, path="/", httponly=True,
                               secure=cookie_secure(), samesite="lax")
        return response

    @app.post("/api/images")
    async def upload_image(request: Request, image: UploadFile = File(...),
                           user: WebUser = Depends(require_authenticated_user)) -> dict[str, str]:
        """Host a picked picture and return its URL; Plurapack still stores only the URL."""
        host = request.app.state.image_host
        if host is None:
            raise HTTPException(503, "Image uploads are not configured on this server.")
        data = await image.read(host.max_bytes + 1)
        try:
            return {"url": await asyncio.to_thread(host.upload, data)}
        except ImageHostError as error:
            raise HTTPException(502 if error.upstream else 422, str(error)) from error

    @app.get("/api/account")
    async def account(request: Request, user: WebUser = Depends(require_authenticated_user),
                      store: Store = Depends(db)) -> dict[str, Any]:
        systems = await run(store.systems_for_account, user.id)
        summaries = [{"id": item.id, "name": item.display_name, "tag": item.system_tag,
                      "memberCount": len(await run(store.members_for_system, item.id))} for item in systems]
        return {"authenticated": True, "id": user.id, "username": user.username,
                "displayName": user.username, "avatar": user.avatar,
                "imageUpload": request.app.state.image_host is not None,
                "imageUploadNotice": (request.app.state.image_host.notice
                                      if request.app.state.image_host is not None else None),
                "systemId": summaries[0]["id"] if summaries else None,
                "user": {"id": user.id, "username": user.username, "avatar": user.avatar},
                "systems": summaries}

    @app.get("/api/voice/events")
    async def voice_events(request: Request,
                           user: WebUser = Depends(require_authenticated_user)) -> Response:
        events = await asyncio.to_thread(request.app.state.browser_audio.events, user.id)
        return JSONResponse(
            [{"id": event.id, "proxyMessageId": event.proxy_message_id,
              "generation": event.generation} for event in events],
            headers={"Cache-Control": "no-store, private"},
        )

    @app.get("/api/voice/audio/{event_id}")
    async def voice_audio(event_id: str, request: Request,
                          user: WebUser = Depends(require_authenticated_user)) -> Response:
        audio = await asyncio.to_thread(request.app.state.browser_audio.take, user.id, event_id)
        if audio is None:
            raise HTTPException(404, "Audio is unavailable or expired")
        return Response(audio, media_type="audio/wav", headers={
            "Cache-Control": "no-store, private", "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        })

    @app.get("/api/systems/{system_id}")
    async def get_system(system_id: str, user: WebUser = Depends(require_authenticated_user),
                         store: Store = Depends(db)) -> dict[str, Any]:
        return await run(system_json, store, user.id, await authorized(system_id, user, store))

    @app.patch("/api/systems/{system_id}")
    async def patch_system(system_id: str, body: SystemPatch,
                           user: WebUser = Depends(require_authenticated_user),
                           store: Store = Depends(db)) -> dict[str, Any]:
        await authorized(system_id, user, store)
        changes = body.model_dump(exclude_unset=True)
        changes = {key: str(value) if key in {"logo", "banner"} and value else int(value) if key == "show_system_tag" else value
                   for key, value in changes.items()}
        updated = await run(store.update_system, user.id, system_id, **changes)
        return await run(system_json, store, user.id, updated)

    @app.get("/api/systems/{system_id}/export")
    async def transfer_export(system_id: str, format: str = "plurapack", group_id: str | None = None,
                              forms: str = "loss",
                              user: WebUser = Depends(require_authenticated_user),
                              store: Store = Depends(db)) -> Response:
        await authorized(system_id, user, store)
        try:
            document, report = await asyncio.to_thread(export_system, store, user.id, format,
                                                       group_id, forms)
        except (TransferError, PermissionError) as error:
            raise HTTPException(422, str(error)) from error
        today = date.today().isoformat()
        filename = f"plurapack-backup-{today}.json" if format == "plurapack" else f"plurapack-{format}-export-{today}.json"
        return Response(document, media_type="application/json", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "X-Plurapack-Warnings": str(len(report.warnings)),
            "X-Plurapack-Warning": " ".join(report.warnings),
            "Cache-Control": "no-store, private"})

    @app.post("/api/systems/{system_id}/import")
    async def transfer_import(system_id: str, request: Request, format: str | None = None,
                              strategy: str = "merge",
                              user: WebUser = Depends(require_authenticated_user),
                              store: Store = Depends(db)) -> dict[str, Any]:
        await authorized(system_id, user, store)
        document = await request.body()
        if len(document) > MAX_FILE_SIZE:
            raise HTTPException(413, "Import exceeds the 5 MiB upload limit")
        try:
            report = await asyncio.to_thread(import_system, store, user.id, document, format, strategy)
        except (TransferError, PermissionError, sqlite3.IntegrityError) as error:
            raise HTTPException(422, str(error)) from error
        return {"format": report.format, "membersImported": report.members_imported,
                "groupsImported": report.groups_imported, "proxyTagsImported": report.proxy_tags_imported,
                "existingMembersSkipped": report.existing_members_skipped,
                "unsupportedFieldsIgnored": report.unsupported_fields_ignored,
                "warnings": list(report.warnings)}

    @app.delete("/api/systems/{system_id}", status_code=204)
    async def delete_system(system_id: str, request: Request,
                            user: WebUser = Depends(require_authenticated_user),
                            store: Store = Depends(db)) -> Response:
        await authorized(system_id, user, store)
        custom = any(store.member_voices(member.id) for member in store.members_for_system(system_id))
        try:
            if custom:
                await run(voices(request).delete_system, user.id, system_id)
            else:
                await run(store.delete_system, user.id, system_id)
        except VoiceStorageError as error:
            raise HTTPException(502, "Custom voices could not be deleted; no system data was removed.") from error
        return Response(status_code=204)

    @app.get("/api/systems/{system_id}/groups")
    async def list_groups(system_id: str,
                          user: WebUser = Depends(require_authenticated_user),
                          store: Store = Depends(db)) -> list[dict[str, Any]]:
        await authorized(system_id, user, store)
        groups = await run(store.groups_for_system, system_id)
        return [await run(group_json, store, user.id, group) for group in groups]

    @app.post("/api/systems/{system_id}/groups", status_code=201)
    async def create_group(system_id: str, body: GroupCreate,
                           user: WebUser = Depends(require_authenticated_user),
                           store: Store = Depends(db)) -> dict[str, Any]:
        await authorized(system_id, user, store)
        group = await run(store.create_group, user.id, body.name, body.alias,
                          str(body.avatar) if body.avatar else None,
                          str(body.banner) if body.banner else None)
        return await run(group_json, store, user.id, group)

    @app.get("/api/systems/{system_id}/groups/{group_id}")
    async def get_group(system_id: str, group_id: str,
                        user: WebUser = Depends(require_authenticated_user),
                        store: Store = Depends(db)) -> dict[str, Any]:
        group = await owned_group(system_id, group_id, user, store)
        return await run(group_json, store, user.id, group)

    @app.patch("/api/systems/{system_id}/groups/{group_id}")
    async def patch_group(system_id: str, group_id: str, body: GroupPatch,
                          user: WebUser = Depends(require_authenticated_user),
                          store: Store = Depends(db)) -> dict[str, Any]:
        await owned_group(system_id, group_id, user, store)
        changes = body.model_dump(exclude_unset=True)
        for image in ("avatar", "banner"):
            if image in changes and changes[image]:
                changes[image] = str(changes[image])
        group = await run(store.update_group, user.id, group_id, **changes)
        return await run(group_json, store, user.id, group)

    @app.delete("/api/systems/{system_id}/groups/{group_id}", status_code=204)
    async def remove_group(system_id: str, group_id: str,
                           user: WebUser = Depends(require_authenticated_user),
                           store: Store = Depends(db)) -> Response:
        await owned_group(system_id, group_id, user, store)
        await run(store.delete_group, user.id, group_id)
        return Response(status_code=204)

    @app.put("/api/systems/{system_id}/groups/{group_id}/members")
    async def replace_group_members(system_id: str, group_id: str,
                                    body: GroupMemberUpdate,
                                    user: WebUser = Depends(require_authenticated_user),
                                    store: Store = Depends(db)) -> dict[str, Any]:
        await owned_group(system_id, group_id, user, store)
        group, _ = await run(store.replace_group_members, user.id, group_id, body.member_ids)
        return await run(group_json, store, user.id, group)

    @app.put("/api/systems/{system_id}/active-group")
    async def put_active_group(system_id: str, body: ActiveGroupUpdate,
                               user: WebUser = Depends(require_authenticated_user),
                               store: Store = Depends(db)) -> dict[str, Any]:
        await owned_group(system_id, body.group_id, user, store)
        group = await run(store.set_active_group, user.id, body.group_id)
        return await run(group_json, store, user.id, group)

    @app.get("/api/systems/{system_id}/members")
    async def list_members(system_id: str, user: WebUser = Depends(require_authenticated_user),
                           store: Store = Depends(db)) -> list[dict[str, Any]]:
        await authorized(system_id, user, store)
        front = await run(store.current_fronts, user.id)
        return [await run(member_json, store, member, front)
                for member in await run(store.members_for_system, system_id)]

    @app.post("/api/systems/{system_id}/members", status_code=201)
    async def create_member(system_id: str, body: MemberCreate,
                            user: WebUser = Depends(require_authenticated_user),
                            store: Store = Depends(db)) -> dict[str, Any]:
        await authorized(system_id, user, store)
        # Like the bot's member command, the API requires the caller to choose
        # the proxy rather than inventing a dashboard-only default. ``proxy`` may
        # be a template such as ``text-a`` for a suffix-only tag.
        if body.prefix is not None or not body.proxy:
            prefix, suffix = body.prefix or "", body.suffix
        else:
            prefix, suffix = proxy_tag_arguments(body.proxy, body.suffix)
        member = await run(store.add_member, user.id, body.name, prefix, suffix,
                           body.description or "", alias=body.alias, pronouns=body.pronouns,
                           color=body.color, avatar=str(body.avatar) if body.avatar else None)
        return await run(member_json, store, member, None)

    @app.get("/api/systems/{system_id}/members/{member_id}")
    async def get_member(system_id: str, member_id: str,
                         user: WebUser = Depends(require_authenticated_user),
                         store: Store = Depends(db)) -> dict[str, Any]:
        member = await owned_member(system_id, member_id, user, store)
        return await run(member_json, store, member, await run(store.current_fronts, user.id))

    @app.patch("/api/systems/{system_id}/members/{member_id}")
    async def patch_member(system_id: str, member_id: str, body: MemberPatch,
                           user: WebUser = Depends(require_authenticated_user),
                           store: Store = Depends(db)) -> dict[str, Any]:
        member = await owned_member(system_id, member_id, user, store)
        changes = body.model_dump(exclude_unset=True)
        if "default_form_id" in changes:
            member = await run(store.configure_default_form, user.id, member.id, changes.pop("default_form_id"))
        playback = changes.pop("playback", None)
        voice_settings = changes.pop("voice_settings", None)
        if playback is not None or voice_settings is not None:
            member = await run(
                store.configure_voice, user.id, member.id, member.voice_reference,
                voice_settings if voice_settings is not None else member.voice_settings,
                playback if playback is not None else member.playback,
            )
        changes = {key: str(value) if key in {"avatar", "banner"} and value else value for key, value in changes.items()}
        if changes:
            member = await run(store.update_member, user.id, member.id, **changes)
        return await run(member_json, store, member, await run(store.current_fronts, user.id))

    @app.delete("/api/systems/{system_id}/members/{member_id}", status_code=204)
    async def remove_member(system_id: str, member_id: str,
                            request: Request,
                            user: WebUser = Depends(require_authenticated_user),
                            store: Store = Depends(db)) -> Response:
        await owned_member(system_id, member_id, user, store)
        try:
            if store.member_voices(member_id):
                await run(voices(request).delete_member, user.id, member_id)
            else:
                await run(store.delete_member, user.id, member_id)
        except VoiceStorageError as error:
            raise HTTPException(502, "Custom voices could not be deleted; no member data was removed.") from error
        return Response(status_code=204)

    @app.get("/api/systems/{system_id}/members/{member_id}/voices")
    async def list_member_voices(system_id: str, member_id: str, request: Request,
                                 user: WebUser = Depends(require_authenticated_user),
                                 store: Store = Depends(db)) -> list[dict[str, Any]]:
        await owned_member(system_id, member_id, user, store)
        return [voice_json(item) for item in await run(voices(request).list_member_voices,
                                                       user.id, member_id)]

    @app.post("/api/systems/{system_id}/members/{member_id}/voices", status_code=201)
    async def upload_member_voice(system_id: str, member_id: str, request: Request,
                                  name: str = FormField(...), audio: UploadFile = File(...),
                                  is_default: bool = FormField(False, alias="isDefault"),
                                  user: WebUser = Depends(require_authenticated_user),
                                  store: Store = Depends(db)) -> dict[str, Any]:
        await owned_member(system_id, member_id, user, store)
        service = voices(request)
        data = await audio.read(service.max_bytes + 1)
        try:
            result = await run(service.upload_member_voice, user.id, member_id, name, data,
                               make_default=is_default)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except VoiceStorageError as error:
            raise HTTPException(502, str(error)) from error
        return voice_json(result)

    @app.patch("/api/systems/{system_id}/members/{member_id}/voices/{voice_id}")
    async def patch_member_voice(system_id: str, member_id: str, voice_id: str,
                                 body: VoicePatch, request: Request,
                                 user: WebUser = Depends(require_authenticated_user),
                                 store: Store = Depends(db)) -> dict[str, Any]:
        await owned_member(system_id, member_id, user, store)
        service = voices(request)
        result = None
        if body.name is not None:
            result = await run(service.rename_member_voice, user.id, member_id, voice_id, body.name)
        if body.is_default:
            result = await run(service.set_default_member_voice, user.id, member_id, voice_id)
        if result is None:
            raise HTTPException(422, "Supply a name or set isDefault to true")
        return voice_json(result)

    @app.delete("/api/systems/{system_id}/members/{member_id}/voices/{voice_id}", status_code=204)
    async def remove_member_voice(system_id: str, member_id: str, voice_id: str, request: Request,
                                  user: WebUser = Depends(require_authenticated_user),
                                  store: Store = Depends(db)) -> Response:
        await owned_member(system_id, member_id, user, store)
        try:
            await run(voices(request).delete_member_voice, user.id, member_id, voice_id)
        except VoiceStorageError as error:
            raise HTTPException(502, str(error)) from error
        return Response(status_code=204)

    @app.put("/api/systems/{system_id}/members/{member_id}/voice-shortcuts")
    async def put_voice_shortcut(system_id: str, member_id: str, body: VoiceShortcutUpdate,
                                 user: WebUser = Depends(require_authenticated_user),
                                 store: Store = Depends(db)) -> list[dict[str, Any]]:
        """Point one member or form proxy tag at a custom voice, or back to the selected one."""
        member = await owned_member(system_id, member_id, user, store)
        if body.form_id is not None:
            await owned_form(system_id, member_id, body.form_id, user, store)
        await run(store.configure_tag_voice, user.id, body.form_id or member_id,
                  body.prefix, body.suffix, body.voice_id, form=body.form_id is not None)
        forms = await run(store.forms_for_member, member_id)
        return await run(voice_shortcuts_json, store, member, forms)

    @app.get("/api/systems/{system_id}/members/{member_id}/forms")
    async def list_forms(system_id: str, member_id: str,
                         user: WebUser = Depends(require_authenticated_user),
                         store: Store = Depends(db)) -> list[dict[str, Any]]:
        await owned_member(system_id, member_id, user, store)
        return [form_json(form, store) for form in await run(store.forms_for_member, member_id)]

    @app.post("/api/systems/{system_id}/members/{member_id}/forms", status_code=201)
    async def create_form(system_id: str, member_id: str, body: FormCreate,
                          user: WebUser = Depends(require_authenticated_user),
                          store: Store = Depends(db)) -> dict[str, Any]:
        await owned_member(system_id, member_id, user, store)
        form = await run(store.create_form, user.id, member_id, body.display_name,
                         str(body.picture) if body.picture else None, body.soma, body.pronouns,
                         body.prefix, body.suffix, str(body.banner) if body.banner else None,
                         body.nickname)
        return form_json(form, store)

    @app.get("/api/systems/{system_id}/members/{member_id}/forms/{form_id}")
    async def get_form(system_id: str, member_id: str, form_id: str,
                       user: WebUser = Depends(require_authenticated_user),
                       store: Store = Depends(db)) -> dict[str, Any]:
        return form_json(await owned_form(system_id, member_id, form_id, user, store), store)

    @app.patch("/api/systems/{system_id}/members/{member_id}/forms/{form_id}")
    async def patch_form(system_id: str, member_id: str, form_id: str, body: FormPatch,
                         user: WebUser = Depends(require_authenticated_user),
                         store: Store = Depends(db)) -> dict[str, Any]:
        form = await owned_form(system_id, member_id, form_id, user, store)
        changes = body.model_dump(exclude_unset=True)
        if "picture" in changes:
            picture = changes.pop("picture")
            changes["avatar"] = str(picture) if picture else None
        if "banner" in changes and changes["banner"]:
            changes["banner"] = str(changes["banner"])
        if not changes:
            return form_json(form, store)
        return form_json(await run(store.update_form, user.id, form_id, **changes), store)

    @app.post("/api/systems/{system_id}/members/{member_id}/proxy-tags", status_code=201)
    async def add_member_proxy_tag(system_id: str, member_id: str, body: ProxyTagUpdate,
                                   user: WebUser = Depends(require_authenticated_user),
                                   store: Store = Depends(db)) -> dict[str, str]:
        await owned_member(system_id, member_id, user, store)
        await run(store.configure_member_proxy, user.id, member_id, body.prefix, body.suffix)
        return body.model_dump()

    @app.delete("/api/systems/{system_id}/members/{member_id}/proxy-tags", status_code=204)
    async def delete_member_proxy_tag(system_id: str, member_id: str, body: ProxyTagUpdate,
                                      user: WebUser = Depends(require_authenticated_user),
                                      store: Store = Depends(db)) -> Response:
        await owned_member(system_id, member_id, user, store)
        await run(store.remove_proxy_tag, user.id, member_id, body.prefix, body.suffix)
        return Response(status_code=204)

    @app.put("/api/systems/{system_id}/members/{member_id}/proxy-tags")
    async def replace_member_proxy_tags(system_id: str, member_id: str, body: ProxyTagsUpdate,
                                        user: WebUser = Depends(require_authenticated_user),
                                        store: Store = Depends(db)) -> dict[str, Any]:
        member = await owned_member(system_id, member_id, user, store)
        tags = [ProxyTag(tag.prefix, tag.suffix) for tag in body.proxy_tags]
        await run(store.replace_proxy_tags, user.id, member_id, tags)
        return await run(member_json, store, member, await run(store.current_fronts, user.id))

    @app.post("/api/systems/{system_id}/members/{member_id}/forms/{form_id}/proxy-tags", status_code=201)
    async def add_form_proxy_tag(system_id: str, member_id: str, form_id: str, body: ProxyTagUpdate,
                                 user: WebUser = Depends(require_authenticated_user),
                                 store: Store = Depends(db)) -> dict[str, str]:
        await owned_form(system_id, member_id, form_id, user, store)
        await run(store.configure_form_proxy, user.id, form_id, body.prefix, body.suffix)
        return body.model_dump()

    @app.delete("/api/systems/{system_id}/members/{member_id}/forms/{form_id}/proxy-tags", status_code=204)
    async def delete_form_proxy_tag(system_id: str, member_id: str, form_id: str, body: ProxyTagUpdate,
                                    user: WebUser = Depends(require_authenticated_user),
                                    store: Store = Depends(db)) -> Response:
        await owned_form(system_id, member_id, form_id, user, store)
        await run(store.remove_proxy_tag, user.id, form_id, body.prefix, body.suffix, form=True)
        return Response(status_code=204)

    @app.put("/api/systems/{system_id}/members/{member_id}/forms/{form_id}/proxy-tags")
    async def replace_form_proxy_tags(system_id: str, member_id: str, form_id: str,
                                      body: ProxyTagsUpdate,
                                      user: WebUser = Depends(require_authenticated_user),
                                      store: Store = Depends(db)) -> dict[str, Any]:
        await owned_form(system_id, member_id, form_id, user, store)
        tags = [ProxyTag(tag.prefix, tag.suffix) for tag in body.proxy_tags]
        await run(store.replace_proxy_tags, user.id, form_id, tags, form=True)
        return form_json(await owned_form(system_id, member_id, form_id, user, store), store)

    @app.delete("/api/systems/{system_id}/members/{member_id}/forms/{form_id}", status_code=204)
    async def remove_form(system_id: str, member_id: str, form_id: str,
                          user: WebUser = Depends(require_authenticated_user),
                          store: Store = Depends(db)) -> Response:
        await owned_form(system_id, member_id, form_id, user, store)
        await run(store.delete_form, user.id, form_id)
        return Response(status_code=204)

    @app.get("/api/systems/{system_id}/front")
    async def get_front(system_id: str, user: WebUser = Depends(require_authenticated_user),
                        store: Store = Depends(db)) -> dict[str, Any]:
        await authorized(system_id, user, store)
        return front_json(await run(store.current_fronts, user.id))

    @app.put("/api/systems/{system_id}/front")
    async def put_front(system_id: str, body: FrontUpdate,
                        user: WebUser = Depends(require_authenticated_user),
                        store: Store = Depends(db)) -> dict[str, Any]:
        await authorized(system_id, user, store)
        if body.fronters is not None:
            # Check every member and form belongs to this system before changing anything.
            selectors = []
            for choice in body.fronters:
                await owned_member(system_id, choice.member_id, user, store)
                if choice.form_id:
                    await owned_form(system_id, choice.member_id, choice.form_id, user, store)
                selectors.append(choice.form_id or choice.member_id)
            if not selectors:
                await run(store.clear_front, user.id)
                return front_json(None)
            try:
                return front_json(await run(store.switch_fronts, user.id, selectors))
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
        if body.member_id is None:
            if body.form_id is not None:
                raise HTTPException(422, "formId requires memberId")
            await run(store.clear_front, user.id)
            return front_json(None)
        await owned_member(system_id, body.member_id, user, store)
        selector = body.member_id
        if body.form_id:
            await owned_form(system_id, body.member_id, body.form_id, user, store)
            selector = body.form_id
        return front_json(await run(store.switch_fronts, user.id, [selector]))

    async def set_voice_mute(system_id: str, kind: str, target_id: str, muted: bool,
                             user: WebUser, store: Store) -> dict[str, Any]:
        await authorized(system_id, user, store)
        if kind == "servers":
            await run(store.set_voice_server_muted, user.id, target_id, muted)
        elif kind == "group-chats":
            # "all" is the switch for every group chat at once.
            await run(store.set_voice_group_chat_muted, user.id,
                      "*" if target_id == "all" else target_id, muted)
        else:
            raise HTTPException(404, "Resource not found")
        return await run(voice_mutes_json, store, user.id)

    @app.put("/api/systems/{system_id}/voice-mutes/{kind}/{target_id}")
    async def mute_voice(system_id: str, kind: str, target_id: str,
                         user: WebUser = Depends(require_authenticated_user),
                         store: Store = Depends(db)) -> dict[str, Any]:
        """Turn the system's voice off in one server or group chat (or every group chat)."""
        return await set_voice_mute(system_id, kind, target_id, True, user, store)

    @app.delete("/api/systems/{system_id}/voice-mutes/{kind}/{target_id}")
    async def unmute_voice(system_id: str, kind: str, target_id: str,
                           user: WebUser = Depends(require_authenticated_user),
                           store: Store = Depends(db)) -> dict[str, Any]:
        """Turn the system's voice back on in one server or group chat (or every group chat)."""
        return await set_voice_mute(system_id, kind, target_id, False, user, store)

    @app.get("/api/systems/{system_id}/api-tokens")
    async def list_api_tokens(system_id: str, user: WebUser = Depends(require_authenticated_user),
                              store: Store = Depends(db)) -> list[dict[str, Any]]:
        await authorized(system_id, user, store)
        return [api_token_json(token) for token in await run(store.api_tokens, user.id)]

    @app.post("/api/systems/{system_id}/api-tokens", status_code=201)
    async def create_api_token(system_id: str, body: ApiTokenCreate,
                               user: WebUser = Depends(require_authenticated_user),
                               store: Store = Depends(db)) -> dict[str, Any]:
        # The secret is returned once, here, and only its hash is kept.
        await authorized(system_id, user, store)
        token, secret = await run(store.create_api_token, user.id, body.scope, body.name)
        return {**api_token_json(token), "secret": secret}

    @app.delete("/api/systems/{system_id}/api-tokens/{token_id}", status_code=204)
    async def revoke_api_token(system_id: str, token_id: str,
                               user: WebUser = Depends(require_authenticated_user),
                               store: Store = Depends(db)) -> Response:
        await authorized(system_id, user, store)
        try:
            await asyncio.to_thread(store.revoke_api_token, user.id, token_id)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
        return Response(status_code=204)

    if static_root:
        dashboard_headers = {"Cache-Control": "no-store"}
        dashboard_index = render_dashboard_index(static_root)

        @app.get("/login", include_in_schema=False)
        async def login_page() -> FileResponse:
            return FileResponse(static_root / "login.html", headers=dashboard_headers)

        @app.get("/viewer", include_in_schema=False)
        async def member_viewer() -> FileResponse:
            # A public, dependency-free example client of the v1 API.
            return FileResponse(static_root / "viewer.html", headers=dashboard_headers)

        @app.get("/", include_in_schema=False)
        async def index() -> HTMLResponse:
            return HTMLResponse(dashboard_index, headers=dashboard_headers)

        @app.get("/app.js", include_in_schema=False)
        async def javascript() -> FileResponse:
            return FileResponse(static_root / "app.js", media_type="text/javascript",
                                headers=dashboard_headers)

        @app.get("/dashboard_helpers.js", include_in_schema=False)
        async def dashboard_helpers() -> FileResponse:
            return FileResponse(static_root / "dashboard_helpers.js", media_type="text/javascript",
                                headers=dashboard_headers)

        @app.get("/voice_playback.js", include_in_schema=False)
        async def voice_playback() -> FileResponse:
            return FileResponse(static_root / "voice_playback.js", media_type="text/javascript",
                                headers=dashboard_headers)

        icon_headers = {"Cache-Control": "public, max-age=86400"}
        icon_files = {
            "/favicon.svg": ("favicon.svg", "image/svg+xml"),
            "/favicon.ico": ("favicon.ico", "image/x-icon"),
            "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
        }

        def icon_route(filename: str, media_type: str):
            async def icon() -> FileResponse:
                return FileResponse(static_root / filename, media_type=media_type, headers=icon_headers)
            return icon

        for path, (filename, media_type) in icon_files.items():
            app.add_api_route(path, icon_route(filename, media_type), methods=["GET"],
                              include_in_schema=False)

        @app.get("/styles.css", include_in_schema=False)
        async def stylesheet() -> FileResponse:
            return FileResponse(static_root / "styles.css", media_type="text/css",
                                headers=dashboard_headers)

    return app


app = create_app()


def main() -> None:
    # Railway and similar platforms provide the public listening port through
    # PORT. Keep the Plurapack-specific setting as an explicit override for
    # self-hosted installations.
    port = os.getenv("PLURAPACK_WEB_PORT", os.getenv("PORT", "8000"))
    uvicorn.run("plurapack.web:app", host=os.getenv("PLURAPACK_WEB_HOST", "0.0.0.0"),
                port=int(port))


if __name__ == "__main__":
    main()
