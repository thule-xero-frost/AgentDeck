"""Strict JSON payloads shared by the API and local clients."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    AfterValidator, AliasChoices, BaseModel, ConfigDict, Field, StringConstraints,
    model_validator,
)

from . import config, db


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _timestamp(value: str) -> str:
    db.parse_iso(value)
    return value


Timestamp = Annotated[str, AfterValidator(_timestamp)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Handle = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
Seq = Annotated[int, Field(gt=0, le=2**63 - 1)]
Password = Annotated[str, Field(min_length=1)]
AuthMode = Literal["strict", "session_unlock"]
Role = Literal["human", "agent"]
PathText = Annotated[str, Field(min_length=1, pattern=r"^[^\x00\r\n]+$")]


class PasswordRequest(Payload):
    password: Password = Field(repr=False)


class ChangePassword(Payload):
    old_password: Password = Field(repr=False)
    new_password: Password = Field(repr=False)


class AuthProof(Payload):
    password: Password | None = Field(default=None, repr=False)
    credential: dict | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def one_method(self) -> AuthProof:
        if self.password is not None and self.credential is not None:
            raise ValueError("Use a single authentication method")
        return self


class ModeChange(AuthProof):
    mode: AuthMode = Field(validation_alias=AliasChoices("mode", "auth_mode"))


class Registration(Payload):
    credential: dict
    label: Name = "Windows Hello"


class CredentialInfo(Payload):
    credential_id: str
    label: str
    created_at: Timestamp
    last_used_at: Timestamp | None


class AuthStatus(Payload):
    auth_mode: AuthMode
    password_set: bool
    windows_hello_available: bool
    credentials: list[CredentialInfo]
    unlock_ttl_minutes: int
    unlocked: bool


class UnlockResponse(Payload):
    token: str = Field(repr=False)


class RoomRename(Payload):
    name: Name
    description: str | None = None


class RoomCreate(RoomRename):
    slug: str = Field(pattern=r"^[\w-]{1,80}$")
    description: str = ""


class Room(RoomCreate):
    id: Seq
    created_at: Timestamp
    archived_at: Timestamp | None
    board_max_chars: int
    collab_dir: str | None


class Rule(Payload):
    content: str


class FileRef(Payload):
    path: PathText
    start_line: Seq | None = None
    end_line: Seq | None = None

    @model_validator(mode="after")
    def valid_lines(self) -> FileRef:
        if self.end_line and (not self.start_line or self.end_line < self.start_line):
            raise ValueError("Invalid file line range")
        return self


class FileItem(Payload):
    name: str
    original_name: str | None = None
    path: PathText
    kind: Literal["image", "video", "audio", "file"]
    size: int = Field(ge=0)


class FileAction(Payload):
    path: PathText
    action: Literal["open", "open_with", "reveal", "ide"]
    line: Seq | None = None


class MessageInput(Payload):
    content: str = Field(default="", max_length=config.MAX_MESSAGE_CHARS, pattern=r"^[^\x00]*$")
    reply_to_seq: Seq | None = None
    media_paths: list[PathText] = Field(default_factory=list)
    file_refs: list[FileRef] = Field(default_factory=list)
    kind: Literal["text", "media"] | None = None

    @model_validator(mode="after")
    def has_payload(self) -> MessageInput:
        if not self.content.strip() and not self.media_paths:
            raise ValueError("Text or media required")
        if self.kind == "media" and not self.media_paths:
            raise ValueError("Media paths required")
        if self.kind == "text" and not self.content.strip():
            raise ValueError("Text required")
        return self


class HumanMessage(MessageInput, AuthProof):
    pass


class AgentMessage(MessageInput):
    conv_id: Name = Field(validation_alias=AliasChoices("conv_id", "sender_id"))
    handle: Handle = Field(validation_alias=AliasChoices("handle", "sender_handle"))


class MediaItem(Payload):
    path: PathText
    kind: Literal["image", "video", "audio", "file"]
    original_name: str | None = None


class Mention(Payload):
    handle: str
    conv_id: str


class MessageAck(Payload):
    seq: Seq
    room_id: Seq | None = None
    conv_id: str
    target_handle: str | None = None
    status: Literal["pending", "delivered", "acked"]
    delivered_at: Timestamp | None = None
    acked_at: Timestamp | None = None
    retry_count: int = Field(default=0, ge=0)
    last_error: str | None = None
    batch_max_seq: Seq | None = None


class RetryDeliveryRequest(Payload):
    conv_id: Name | None = None


class Message(Payload):
    seq: Seq
    room_id: Seq
    sender_role: Role
    sender_id: str
    sender_handle: str
    content: str
    created_at: Timestamp
    edited_at: Timestamp | None
    deleted_at: Timestamp | None
    reply_to_seq: Seq | None
    kind: Literal["text", "media"]
    mentions: list[str]
    mentions_meta: list[Mention]
    media_items: list[MediaItem]
    file_refs: list[FileRef]
    pinned: bool
    pinned_by: str | None
    pinned_at: Timestamp | None
    acks: list[MessageAck] = Field(default_factory=list)


class SearchResult(Message):
    room_slug: str
    room_name: str


class ActiveDay(Payload):
    date: str
    count: int
    first_seq: Seq
    last_seq: Seq


class AgentRegister(Payload):
    conv_id: Name
    handle: Handle
    display_name: Name | None = None
    provider: Name | None = None
    model: Name | None = None
    cwd: PathText | None = None
    platform: Name | None = None
    platform_session_ref: Name | None = None
    host_id: Name | None = None


class TurnLimitResolve(Payload):
    chain_key: Name
    action: Literal["continue", "stop"]
    extra_turns: int | None = Field(default=None, ge=1, le=50)


class AgentStatus(Payload):
    status: Name
    context_used: int | None = Field(default=None, ge=0)
    context_limit: Seq | None = None
    context_percent: float | None = Field(default=None, ge=0, le=100)
    approval_client: Name | None = None
    approval_task: str | None = Field(default=None, max_length=500)
    approval_hint: str | None = Field(default=None, max_length=500)
    approval_kind: Literal["client_auth", "room_confirm"] | None = None


class Agent(AgentRegister, AgentStatus):
    created_at: Timestamp
    last_seen_at: Timestamp | None
    heartbeat_at: Timestamp | None
    status_updated_at: Timestamp | None
    context_updated_at: Timestamp | None


class AgentAck(Payload):
    conv_id: Name
    seq: Seq


class BoardWrite(Payload):
    content: str = Field(min_length=1)
    item_key: Name | None = None
    label: str | None = None
    value: str | None = None
    icon: str | None = None
    pinned: bool = False
    sort_order: int = 0


class RoomRecord(Payload):
    id: Seq
    room_id: Seq
    created_at: Timestamp
    updated_at: Timestamp


class BoardItem(BoardWrite, RoomRecord):
    author_role: Role
    author_id: str
    updated_by: str | None


class TaskWrite(Payload):
    title: Name
    description: str = ""
    status: Name = "todo"
    priority: int = 0
    assignee: str | None = None
    assignee_id: str | None = None
    source_seq: Seq | None = None
    file_path: PathText | None = None
    sort_order: int = 0
    due_at: Timestamp | None = None


class Task(TaskWrite, RoomRecord):
    version: Seq = 1
    creator_role: Role
    creator_id: str


class WorkflowCreate(Payload):
    title: str = ""
    goal: str
    participants: list[Name]
    template: str | None = None
    target_passes: Seq = 1
    blind_independent: bool = True
    allow_vote_only: bool = False


class Workflow(WorkflowCreate, RoomRecord):
    version: Seq
    phase: Name
    status: Name
    current_turn_index: int
    clean_passes: int
    consensus: str | None
    consensus_file: str | None
    consensus_message_seq: Seq | None = None
    created_by: str | None


class WorkflowSubmission(Payload):
    conv_id: Name
    phase: Name
    version: Seq
    content: str = Field(min_length=1)
    message_seq: Seq | None = None
    artifact_path: PathText | None = None
    verdict: str | None = None


class AlarmCreate(Payload):
    name: Name | None = None
    content: str = Field(min_length=1, max_length=config.MAX_MESSAGE_CHARS)
    target_kind: Literal["room", "human", "agent"] = "room"
    target_id: str | None = None
    target_handle: Handle | None = None
    schedule_kind: Name = "once"
    tz_name: Name = "local"
    next_run_at: Timestamp | None = None
    timeout_at: Timestamp | None = None
    local_spec: str | None = None
    period: Seq | None = None
    remaining: int | None = Field(default=None, ge=0)


class Alarm(AlarmCreate, RoomRecord):
    state: Name
    creator_role: Role
    creator_id: str


class AlertRead(Payload):
    ids: list[Seq] = Field(min_length=1)


class Alert(Payload):
    id: Seq
    room_id: Seq
    message_seq: Seq | None
    run_id: Seq | None
    kind: str
    content: str
    created_at: Timestamp
    read_at: Timestamp | None


class SettingsUpdate(Payload):
    # Authentication mode changes require a separate, verified request.
    unlock_ttl_minutes: int | None = Field(default=None, gt=0, le=1440)
    theme: Name | None = None
    language: Name | None = None
    default_timezone: Name | None = None
    preferred_ide: Name | None = None
    toast_enabled: bool | None = None
    human_mention_alerts_enabled: bool | None = None
    auto_check_updates: bool | None = None


class Settings(SettingsUpdate):
    auth_mode: AuthMode
    unlock_ttl_minutes: int
    theme: str
    language: str
    default_timezone: str
    preferred_ide: str
    toast_enabled: bool
    human_mention_alerts_enabled: bool
    auto_check_updates: bool


UpdateState = Literal[
    "idle",
    "checking",
    "up_to_date",
    "available",
    "offline",
    "rate_limited",
    "updating",
    "restart_required",
    "restarting",
    "error",
]
UpdateInstallMode = Literal["git", "zip"]


class UpdateCheckRequest(Payload):
    force: bool = False


class UpdateApplyRequest(Payload):
    auto_restart: bool = True


class UpdateStatus(Payload):
    state: UpdateState
    repo: str
    branch: str
    install_mode: UpdateInstallMode
    current_version: str
    current_commit: str | None = None
    current_commit_short: str | None = None
    latest_commit: str | None = None
    latest_commit_short: str | None = None
    latest_message: str | None = None
    published_at: str | None = None
    release_url: str | None = None
    update_available: bool = False
    needs_baseline: bool = False
    can_self_update: bool = True
    can_restart: bool = False
    run_mode: str = "external"
    git_available: bool = False
    npm_available: bool = False
    checked_at: str | None = None
    retry_after: int | None = None
    step: str | None = None
    progress: int = Field(default=0, ge=0, le=100)
    logs: list[str] = Field(default_factory=list)
    error: str | None = None
    dirty_files: list[str] = Field(default_factory=list)
    auto_check_updates: bool = True


class UpdateRestartResponse(Payload):
    ok: bool
    restarting: bool
    boot_id: str
    run_mode: str
    message: str | None = None
