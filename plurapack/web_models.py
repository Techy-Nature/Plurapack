"""Validated public representations for the dashboard API."""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator


class APIModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ProxyTagUpdate(APIModel):
    """One proxy tag: a prefix, a suffix, or both (``text-a`` has only a suffix)."""
    prefix: str = Field("", max_length=32)
    suffix: str = Field("", max_length=32)

    @model_validator(mode="after")
    def prefix_or_suffix_required(self) -> "ProxyTagUpdate":
        if not self.prefix.strip() and not self.suffix.strip():
            raise ValueError("a proxy tag needs a prefix, a suffix, or both")
        return self


class ProxyTagsUpdate(APIModel):
    proxy_tags: list[ProxyTagUpdate] = Field(alias="proxyTags", max_length=100)


class ApiTokenCreate(APIModel):
    name: str = Field("", max_length=80)
    scope: Literal["read:public", "read:private", "write"] = "read:public"


class SystemPatch(APIModel):
    display_name: str | None = Field(None, alias="displayName", min_length=1, max_length=80)
    description: str | None = Field(None, max_length=1000)
    logo: HttpUrl | None = None
    system_tag: str | None = Field(None, alias="tag", max_length=32)
    show_system_tag: bool | None = Field(None, alias="showSystemTag")
    banner: HttpUrl | None = None

    @field_validator("description", mode="before")
    @classmethod
    def null_description_clears_text(cls, value: Any) -> Any:
        # The dashboard sends null for an emptied field, but the storage
        # column is non-nullable, so an explicit null clears the text.
        return "" if value is None else value

    @field_validator("display_name", mode="before")
    @classmethod
    def display_name_not_blank(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ValueError("system name cannot be blank")
        return value.strip() if isinstance(value, str) else value

    @field_validator("show_system_tag", mode="before")
    @classmethod
    def show_system_tag_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("showSystemTag must be true or false")
        return value


class MemberCreate(APIModel):
    name: str = Field(min_length=1, max_length=80)
    proxy: str | None = Field(None, max_length=64)
    prefix: str | None = Field(None, max_length=32)
    suffix: str = Field("", max_length=32)
    alias: str | None = Field(None, max_length=24, pattern=r"^[^\s:]+$")
    pronouns: str | None = Field(None, max_length=64)
    color: str | None = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    avatar: HttpUrl | None = None
    description: str | None = Field("", max_length=1000)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name cannot be blank")
        return value

    @model_validator(mode="after")
    def explicit_proxy_required(self) -> "MemberCreate":
        if not self.prefix and not self.proxy and not self.suffix:
            raise ValueError("proxy, prefix, or suffix is required")
        return self


class MemberPatch(APIModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    prefix: str | None = Field(None, max_length=32)
    suffix: str | None = Field(None, max_length=32)
    alias: str | None = Field(None, max_length=24, pattern=r"^[^\s:]+$")
    pronouns: str | None = Field(None, max_length=64)
    color: str | None = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    avatar: HttpUrl | None = None
    description: str | None = Field(None, max_length=1000)
    banner: HttpUrl | None = None
    default_form_id: str | None = Field(None, alias="defaultFormId", pattern=r"^[0-9a-f]{5}$")
    playback: Literal["off", "local", "send", "both"] | None = None
    voice_settings: dict[str, Any] | None = Field(None, alias="voiceSettings")

    @field_validator("name")
    @classmethod
    def name_trimmed(cls, value: str | None) -> str | None:
        # A phone keyboard often leaves a trailing space; "Alice " must still be
        # found as "Alice" by p;view and every other selector.
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("name cannot be blank")
        return value

    @field_validator("description", mode="before")
    @classmethod
    def null_description_clears_text(cls, value: Any) -> Any:
        # Dashboard form fields use null for an empty input. The storage column
        # is non-nullable, so treat an explicit null as clearing the text.
        return "" if value is None else value


class VoiceShortcutUpdate(APIModel):
    prefix: str = Field("", max_length=32)
    suffix: str = Field("", max_length=32)
    form_id: str | None = Field(None, alias="formId")
    voice_id: str | None = Field(None, alias="voiceId")

    @model_validator(mode="after")
    def prefix_or_suffix_required(self) -> "VoiceShortcutUpdate":
        if not self.prefix.strip() and not self.suffix.strip():
            raise ValueError("a proxy tag needs a prefix, a suffix, or both")
        return self


class VoicePatch(APIModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    is_default: bool | None = Field(None, alias="isDefault")


class FormCreate(APIModel):
    display_name: str = Field(alias="displayName", min_length=1, max_length=80)
    picture: HttpUrl | None = None
    soma: str = Field("", max_length=1000)
    pronouns: str | None = Field(None, max_length=64)
    prefix: str = Field("", max_length=32)
    suffix: str = Field("", max_length=32)
    banner: HttpUrl | None = None
    # A short selector, unique within the system (checked by the store).
    nickname: str | None = Field(None, max_length=24, pattern=r"^[^\s:]+$")


class FormPatch(APIModel):
    display_name: str | None = Field(None, alias="displayName", min_length=1, max_length=80)
    picture: HttpUrl | None = None
    soma: str | None = Field(None, max_length=1000)
    pronouns: str | None = Field(None, max_length=64)
    prefix: str | None = Field(None, max_length=32)
    suffix: str | None = Field(None, max_length=32)
    banner: HttpUrl | None = None
    nickname: str | None = Field(None, max_length=24, pattern=r"^[^\s:]+$")

    @field_validator("nickname", mode="before")
    @classmethod
    def blank_nickname_clears_it(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("soma", "prefix", "suffix", mode="before")
    @classmethod
    def null_text_clears_text(cls, value: Any) -> Any:
        # Dashboard blank inputs are serialized as null, but these storage
        # columns are non-nullable.
        return "" if value is None else value

    @field_validator("display_name", mode="before")
    @classmethod
    def display_name_not_blank(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ValueError("display name cannot be blank")
        return value


class FronterChoice(APIModel):
    """One co-fronter: a member, optionally as one of their forms."""
    member_id: str = Field(alias="memberId", pattern=r"^[0-9a-f]{5}$")
    form_id: str | None = Field(None, alias="formId", pattern=r"^[0-9a-f]{5}$")


class FrontUpdate(APIModel):
    """Either one member (the older single-fronter shape) or a whole ``fronters`` list.

    An empty ``fronters`` list, like ``memberId: null``, clears the front.
    """
    member_id: str | None = Field(None, alias="memberId", pattern=r"^[0-9a-f]{5}$")
    form_id: str | None = Field(None, alias="formId", pattern=r"^[0-9a-f]{5}$")
    fronters: list[FronterChoice] | None = Field(None, max_length=100)

    @model_validator(mode="after")
    def one_shape(self) -> "FrontUpdate":
        if self.fronters is not None and (self.member_id is not None or self.form_id is not None):
            raise ValueError("send either fronters or memberId/formId, not both")
        return self


class GroupCreate(APIModel):
    name: str = Field(min_length=1, max_length=80)
    alias: str = Field(min_length=1, max_length=24, pattern=r"^[^\s:]+$")
    avatar: HttpUrl | None = None
    banner: HttpUrl | None = None

    @field_validator("name", "alias")
    @classmethod
    def group_text_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value cannot be blank")
        return value


class GroupPatch(APIModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    alias: str | None = Field(None, min_length=1, max_length=24, pattern=r"^[^\s:]+$")
    avatar: HttpUrl | None = None
    banner: HttpUrl | None = None

    @field_validator("name", "alias", mode="before")
    @classmethod
    def group_text_not_blank(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("value cannot be null")
        if not isinstance(value, str):
            return value
        value = value.strip()
        if not value:
            raise ValueError("value cannot be blank")
        return value


class GroupMemberUpdate(APIModel):
    member_ids: list[str] = Field(alias="memberIds")

    @field_validator("member_ids")
    @classmethod
    def valid_member_ids(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("memberIds must not contain duplicates")
        if any(not re.fullmatch(r"[0-9a-f]{5}", value) for value in values):
            raise ValueError("memberIds must contain five-character member IDs")
        return values


class ActiveGroupUpdate(APIModel):
    group_id: str = Field(alias="groupId", pattern=r"^[0-9a-f]{8}$")
