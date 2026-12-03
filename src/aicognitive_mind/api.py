# Copyright (c) 2026 William Enright. All rights reserved.
# Use, reproduction, modification, distribution, or commercial exploitation
# of this file is prohibited without prior written permission from the
# copyright holder.

import asyncio
import base64
import binascii
import hashlib
import hmac
import logging
import math
import os
import secrets
import json
import re
import urllib.request
import urllib.error
import time as time_module
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, cast

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from aicognitive_mind.accounts import AccountService
from aicognitive_mind.admin_configuration import create_admin_configuration_router
from aicognitive_mind.body_host_events import create_host_events_router
from aicognitive_mind.commit import CommitConflict
from aicognitive_mind.backup import (
    backup_filename,
    build_backup_archive,
    evidence_references_from_journal,
)
from aicognitive_mind.body import (
    BodyRuntime,
    BrowserAudioIngress,
    BrowserAvatarOutput,
    BrowserVisionIngress,
    BrowserVoiceOutput,
    DeviceStatus,
    ExpressionIntent,
    ExpressionModality,
    Percept,
)
from aicognitive_mind.body.runtime import configured_voice_intent
from aicognitive_mind.body.genesis_avatar import build_genesis_vrm
from aicognitive_mind.body_sessions import (
    ACTIVE_BODY_FRESH_SECONDS,
    BodySessionHeartbeat,
    BodyQueue,
    body_session,
    subscribe_body_output,
    unsubscribe_body_output,
)
from aicognitive_mind.config import (
    body_allow_standalone_fallback_enabled,
    body_allow_standalone_fallback_override,
    get_settings,
    set_body_allow_standalone_fallback_override,
)
from aicognitive_mind.cognitive_configuration import CognitiveConfigurationRegistry
from aicognitive_mind.camera_runtime import CameraRequestRuntime
from aicognitive_mind.core import CognitiveCore, MindNotInitializedError
from aicognitive_mind.effective_skills import EffectiveSkillRegistry, SkillConfiguration, SkillRevisionConflict
from aicognitive_mind.domain import (
    CognitiveActor,
    CognitiveMind,
    DiagnosticObservation,
    DurableMemory,
    InteractionResult,
    JournalEntry,
    JournalKind,
    MemoryClass,
    SensoryEvidenceReference,
)
from aicognitive_mind.embodiment import (
    EmbodiedInteractionResult,
    MindBodyBridge,
)
from aicognitive_mind.evidence_review import SensoryEvidenceReviewTool
from aicognitive_mind.fish_audio import FishAudioError, FishAudioRenderer
from aicognitive_mind.host_behaviors import BehaviorRevisionConflict, HostBehavior, HostBehaviorRegistry
from aicognitive_mind.task_behaviors import (
    TASK_FOUNDATIONS,
    TaskBehavior,
    TaskBehaviorRegistry,
    TaskExecutionContext,
)
from aicognitive_mind.provider_endpoints import (
    ProviderEndpoint, ProviderEndpointRegistry, ProviderEndpointRevisionConflict,
    discover_endpoint_model_details, enrich_endpoint_capabilities,
)
from aicognitive_mind.provider_probe import probe_endpoint_tools
from aicognitive_mind.task_model_assignments import (
    TaskModelAssignment,
    TaskModelAssignmentRegistry,
)
from aicognitive_mind.task_dispatcher import TaskDispatchError, TaskModelDispatcher
from aicognitive_mind.host_runtime import (
    HostAwareCore,
    HostAwareInterpreter,
    HostRuntime,
    RuntimeRecords,
)
from aicognitive_mind.mcp_service import CognitiveMcpService
from aicognitive_mind.mcp_registry import MCPServerRecord, MCPServerRegistry
from aicognitive_mind.naming import (
    NamingChoiceRequired,
    ensure_naming_ready,
    naming_required_result,
)
from aicognitive_mind.persistence import create_storage, scope_storage
from aicognitive_mind.presence_resolver import PresenceResolver
from aicognitive_mind.standalone import ProviderUnavailable, StandaloneRuntime
from aicognitive_mind.storage import (
    DiagnosticStore,
    EvidenceStore,
    JournalStore,
    MemoryStore,
    MindAlreadyInitializedError,
    MindStore,
)

STATIC_DIR = Path(__file__).with_name("static")
logger = logging.getLogger("aicognitive_mind.reasoning")


class InitializeMindRequest(BaseModel):
    self_name: str = Field(min_length=1, max_length=120)
    foundational_values: tuple[str, ...] = ()


class PortalLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=512)


class InteractionRequest(BaseModel):
    message: str = Field(min_length=1)


class BodyReadyRequest(BaseModel):
    mind_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    lease_token: str = Field(min_length=20, max_length=256, repr=False)
    after_request_ids: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=512,
    )


class HostBehaviorListRequest(BaseModel):
    items: list[HostBehavior]
    expected_revision: int = Field(ge=0, strict=True)


class TaskModelAssignmentListRequest(BaseModel):
    items: list[TaskModelAssignment]


class TaskBehaviorListRequest(BaseModel):
    items: list[TaskBehavior]


class ProviderEndpointListRequest(BaseModel):
    items: list[ProviderEndpoint]
    expected_revision: int | None = Field(default=None, ge=0, strict=True)


class MCPServerListRequest(BaseModel):
    items: list[MCPServerRecord]


class MCPToolCallRequest(BaseModel):
    server_id: str = Field(min_length=1, max_length=80)
    tool_name: str = Field(min_length=1, max_length=160)
    arguments: dict[str, Any] = Field(default_factory=dict)


class BodyFallbackSettingsRequest(BaseModel):
    enabled: bool | None = None


class BodyVoiceSettingsUpdateRequest(BaseModel):
    expected_revision: int = Field(ge=0)
    voice_name: str | None = Field(default=None, max_length=120)
    rate: float | None = None
    pitch: float | None = None
    volume: float | None = None
    fish_audio_api_key: str | None = Field(default=None, max_length=4096)
    fish_audio_model: str | None = Field(default=None, max_length=120)
    fish_audio_reference_id: str | None = Field(default=None, max_length=200)


class AdminMemoryRevisionRequest(BaseModel):
    original: DurableMemory
    replacement: DurableMemory


class DesktopAdminMemoryRevisionRequest(BaseModel):
    original_memory_class: MemoryClass
    original_formed_at: datetime
    original_content: str = Field(min_length=1)
    original_associations: tuple[str, ...] = ()
    original_grounding: tuple[str, ...] = ()
    replacement_memory_class: MemoryClass
    replacement_content: str = Field(min_length=1)
    replacement_associations: tuple[str, ...] = ()
    replacement_grounding: tuple[str, ...] = ()


class JournalDetailRequest(BaseModel):
    kind: JournalKind
    occurred_at: datetime


class BrowserVisionObservationRequest(BaseModel):
    image_data_url: str = Field(min_length=32, max_length=8_000_000)
    width: int = Field(gt=0, le=10_000)
    height: int = Field(gt=0, le=10_000)
    source: str = Field(default="browser-camera", min_length=1, max_length=120)


class BrowserAudioObservationRequest(BaseModel):
    audio_data_url: str = Field(min_length=32, max_length=12_000_000)
    duration_ms: int = Field(gt=0, le=30_000)
    source: str = Field(default="browser-microphone", min_length=1, max_length=120)
    conversation: bool = False


class FaceExpressionRequest(BaseModel):
    expression: str = Field(default="neutral", min_length=1, max_length=80)
    weight: float = Field(default=1.0, ge=0.0, le=1.0)
    text: str | None = Field(default=None, max_length=500)


class FishSpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    rate: float = Field(default=1.0, ge=0.1, le=10.0)
    volume: float = Field(default=1.0, ge=0.0, le=1.0)


class MouthSpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    rate: float | None = Field(default=None, ge=0.1, le=10.0)
    pitch: float | None = Field(default=None, ge=0.0, le=2.0)
    volume: float | None = Field(default=None, ge=0.0, le=1.0)
    voice_name: str | None = Field(default=None, max_length=200)


def _journal_summary(entry: JournalEntry) -> dict[str, Any]:
    experience = entry.experience
    summary: dict[str, Any] = {
        "kind": entry.kind,
        "occurred_at": entry.occurred_at,
        "title": entry.kind.value.replace("_", " ").title(),
        "search_text": "",
        "preview": "",
    }

    if entry.kind == JournalKind.INTERACTION:
        input_text = str(experience.get("input", {}).get("content", ""))
        response_text = str(experience.get("expression", {}).get("content", ""))
        summary["title"] = "Interaction"
        summary["preview"] = input_text or response_text
        summary["search_text"] = f"{input_text} {response_text}".strip()
    elif entry.kind == JournalKind.IDENTITY_REVISION:
        before = experience.get("before", {})
        after = experience.get("after", {})
        before_name = str(before.get("self_name", ""))
        after_name = str(after.get("self_name", ""))
        rationale = str(experience.get("rationale", ""))
        summary["title"] = "Identity Revision"
        summary["preview"] = f"{before_name} → {after_name}".strip(" →")
        summary["search_text"] = f"{before_name} {after_name} {rationale}".strip()
    elif entry.kind == JournalKind.MEMORY_REVISION:
        before = experience.get("before", {})
        after = experience.get("after", {})
        before_content = str(before.get("content", ""))
        after_content = str(after.get("content", ""))
        summary["title"] = "Memory Revision"
        summary["preview"] = after_content or before_content
        summary["search_text"] = f"{before_content} {after_content}".strip()
    elif entry.kind == JournalKind.BELIEF_REFRAME:
        subject = str(experience.get("subject", ""))
        attribute = str(experience.get("attribute", ""))
        existing_value = str(experience.get("existing_value", ""))
        proposed_value = str(experience.get("proposed_value", ""))
        existing_scope = str(experience.get("existing_scope", ""))
        proposed_scope = str(experience.get("proposed_scope", ""))
        relationship = str(experience.get("relationship", ""))
        summary["title"] = "Belief Reframe"
        summary["preview"] = (
            f"{subject} · {attribute}: {existing_value} [{existing_scope}] ; "
            f"{proposed_value} [{proposed_scope}]"
        ).strip()
        summary["search_text"] = " ".join(
            str(value)
            for value in (
                subject,
                attribute,
                relationship,
                existing_value,
                existing_scope,
                proposed_value,
                proposed_scope,
                experience.get("status", ""),
                experience.get("deliberation_revision", ""),
                experience.get("basis", []),
                experience.get("existing_evidence", []),
                experience.get("proposed_evidence", []),
            )
            if value
        )
    elif entry.kind == JournalKind.BELIEF_TRANSITION:
        subject = str(experience.get("subject", ""))
        attribute = str(experience.get("attribute", ""))
        from_value = str(experience.get("from_value", ""))
        to_value = str(experience.get("to_value", ""))
        scope = experience.get("scope") or {}
        scope_label = str(scope.get("label", "")) if isinstance(scope, dict) else ""
        scope_suffix = f" [{scope_label}]" if scope_label else ""
        summary["title"] = "Belief Transition"
        summary["preview"] = (
            f"{subject} · {attribute}: {from_value} → {to_value}{scope_suffix}".strip()
        )
        summary["search_text"] = " ".join(
            str(value)
            for value in (
                subject,
                attribute,
                from_value,
                to_value,
                scope_label,
                experience.get("status", ""),
                experience.get("deliberation_revision", ""),
                experience.get("readiness_basis", []),
                experience.get("candidate_evidence", []),
                experience.get("superseded_evidence", []),
            )
            if value
        )
    elif entry.kind == JournalKind.TENSION:
        subject = str(experience.get("subject", ""))
        attribute = str(experience.get("attribute", ""))
        values = experience.get("competing_values", {})
        existing_value = str(values.get("existing", ""))
        proposed_value = str(values.get("proposed", ""))
        phase = str(experience.get("phase", "detected"))
        scope = experience.get("scope") or {}
        scope_label = str(scope.get("label", "")) if isinstance(scope, dict) else ""
        scope_suffix = f" [{scope_label}]" if scope_label else ""
        summary["title"] = (
            "Tension Reassessment" if phase == "reassessment" else "Semantic Tension"
        )
        summary["preview"] = (
            f"{subject} · {attribute}: {existing_value} ↔ {proposed_value}{scope_suffix}".strip()
        )
        evidence = experience.get("evidence", {})
        deliberation = experience.get("deliberation") or {}
        current_evidence = experience.get("current_evidence", [])
        readiness = deliberation.get("resolution_readiness") or {}
        guidance = " ".join(
            str(value)
            for value in (
                *deliberation.get("appraisal_gaps", []),
                *deliberation.get("context_observations", []),
                *deliberation.get("investigation_questions", []),
            )
        )
        summary["search_text"] = " ".join(
            value
            for value in (
                subject,
                attribute,
                existing_value,
                proposed_value,
                scope_label,
                str(evidence.get("existing", "")),
                str(evidence.get("proposed", "")),
                str(deliberation.get("provenance_relationship", "")),
                str(deliberation.get("trigger", "")),
                str(readiness.get("status", "")),
                str(readiness.get("candidate_side", "")),
                str(readiness.get("candidate_value", "")),
                str(readiness.get("blockers", "")),
                str(readiness.get("basis", "")),
                str(deliberation.get("tension_finding", "")),
                str(deliberation.get("current_evidence_history", "")),
                guidance,
                str(current_evidence),
            )
            if value
        )
    elif entry.kind == JournalKind.EVIDENCE_REVIEW:
        evidence = experience.get("evidence", {})
        focus = str(experience.get("focus", ""))
        interpretation = str(experience.get("interpretation", ""))
        sha256 = str(evidence.get("sha256", ""))
        summary["title"] = "Evidence Review"
        summary["preview"] = (
            f"{focus} · {sha256[:12]}".strip(" ·")
        )
        summary["search_text"] = " ".join(
            value for value in (focus, interpretation, sha256) if value
        )
    elif entry.kind == JournalKind.SENSORY_EVIDENCE:
        evidence = experience.get("evidence", {})
        modality = str(evidence.get("modality", "sensory"))
        source = str(evidence.get("source", ""))
        sha256 = str(evidence.get("sha256", ""))
        media_type = str(evidence.get("media_type", ""))
        summary["title"] = "Sensory Evidence"
        summary["preview"] = (
            f"{modality} · {source} · {sha256[:12]}".strip(" ·")
        )
        summary["search_text"] = " ".join(
            value for value in (modality, source, sha256, media_type) if value
        )
    elif entry.kind == JournalKind.INITIALIZATION:
        self_name = str(experience.get("self_name", ""))
        values = " ".join(str(value) for value in experience.get("foundational_values", []))
        summary["title"] = "Initialization"
        summary["preview"] = self_name
        summary["search_text"] = f"{self_name} {values}".strip()
    else:
        keys = ", ".join(str(key) for key in experience)
        summary["preview"] = keys
        summary["search_text"] = keys

    return summary


def app_access_authorized(authorization: str | None) -> bool:
    settings = get_settings()
    expected_password = settings.app_access_password
    if not expected_password:
        return True
    if not authorization or not authorization.startswith("Basic "):
        return False

    try:
        decoded = base64.b64decode(
            authorization.removeprefix("Basic ").strip(),
            validate=True,
        ).decode("utf-8")
        username, password = decoded.split(":", 1)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False

    return hmac.compare_digest(username, settings.app_access_username) and hmac.compare_digest(
        password,
        expected_password,
    )


def require_admin(request: Request) -> None:
    configured_pin = get_settings().admin_pin
    if configured_pin and request.headers.get("x-admin-pin") != configured_pin:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Administrator authorization was not accepted",
        )


def _request_runtime(request: Request) -> Any:
    """Bind cognition and its configuration to the verified session's Mind.

    The middleware owns identity resolution. This helper never accepts a Mind
    selector from query parameters, headers or request bodies, and never mutates
    the shared application state while requests run concurrently.
    """
    tenant = getattr(request.state, "tenant_storage", None)
    if tenant is None:
        return request.app.state
    context = getattr(request.state, "tenant_runtime", None)
    if context is not None:
        return context
    # Account cognition uses its saved task endpoints or connected host. Never
    # inherit deployment provider credentials as an unconfigured fallback.
    settings = get_settings().model_copy(update={
        "standalone_reasoning_provider": "disabled", "reasoning_provider": "disabled",
        "openai_api_key": None, "gemini_api_key": None, "fish_audio_api_key": None,
        "fish_audio_model": "s2.1-pro-free", "fish_audio_reference_id": None,
    })
    records = RuntimeRecords(tenant.mind)
    service = CognitiveMcpService(mind=tenant.mind, journal=tenant.journal, memory=tenant.memory)
    fallback = StandaloneRuntime(settings, records)
    hosts = HostRuntime(tenant.mind, service, settings.reasoning_timeout_seconds)
    interpreter = HostAwareInterpreter(fallback, hosts, allow_standalone_fallback=True)
    evidence_review = SensoryEvidenceReviewTool(
        evidence=tenant.evidence, journal=tenant.journal, interpreter=interpreter,
    )
    core = HostAwareCore(CognitiveCore(
        mind=tenant.mind, journal=tenant.journal, memory=tenant.memory,
        diagnostics=tenant.diagnostics, engine=fallback, reasoning_tools=(evidence_review,),
    ), hosts, allow_standalone_fallback=True)
    from aicognitive_mind.voice_settings import VoiceSettings

    eyes = BodyQueue(records, "eyes", BrowserVisionIngress())
    ears = BodyQueue(records, "ears", BrowserAudioIngress())
    face = BodyQueue(records, "face", BrowserAvatarOutput())
    mouth = BodyQueue(records, "mouth", BrowserVoiceOutput())
    body = BodyRuntime(vision=eyes, audio=ears, voice=mouth, avatar=face)
    bridge = MindBodyBridge(
        core=core, body=body, interpreter=interpreter,
        evidence=tenant.evidence, journal=tenant.journal,
        presence=request.app.state.presence,
    )
    context = SimpleNamespace(
        core=core, mcp_service=service, hosts=hosts, standalone=fallback,
        body=body, mind_body=bridge, voice_settings=VoiceSettings(tenant.mind),
        browser_eyes=eyes, browser_ears=ears, browser_face=face, browser_mouth=mouth,
        runtime_settings=settings,
        standalone_reasoning_provider=settings.effective_standalone_reasoning_provider,
        runtime_records=records, diagnostics=tenant.diagnostics,
        mind_store=tenant.mind, journal_store=tenant.journal,
        memory_store=tenant.memory, evidence_store=tenant.evidence,
        host_behaviors=HostBehaviorRegistry(records),
        provider_endpoints=ProviderEndpointRegistry(records),
        task_behaviors=TaskBehaviorRegistry(records),
        task_model_assignments=TaskModelAssignmentRegistry(records),
        mcp_servers=MCPServerRegistry(records),
    )
    request.state.tenant_runtime = context
    return context


def get_core(request: Request) -> CognitiveCore:
    return cast(CognitiveCore, _request_runtime(request).core)


def _effective_standalone_reasoning_provider(settings: Any) -> str:
    explicit = getattr(settings, "standalone_reasoning_provider", None)
    legacy = getattr(settings, "reasoning_provider", "echo")
    return str(explicit or legacy or "echo").strip().lower()


def _reasoning_backend_error_detail(exc: Exception) -> str:
    if isinstance(exc, ProviderUnavailable):
        return str(exc)
    settings = get_settings()
    provider = _effective_standalone_reasoning_provider(settings)
    provider_label = (
        "Gemini"
        if provider == "gemini"
        else "OpenAI"
        if provider == "openai"
        else provider.title()
    )
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    class_name = exc.__class__.__name__

    if status_code in {401, 403} or class_name == "AuthenticationError":
        return (
            f"{provider_label} authentication or project permission failed. "
            f"Verify the configured API key for the {provider_label} project."
        )
    if status_code == 429 or class_name == "RateLimitError":
        return (
            f"{provider_label} rejected the request for quota or rate-limit reasons. "
            "Check the project's free-tier usage and limits."
        )
    if status_code == 404 or class_name == "NotFoundError":
        return (
            f"{provider_label} could not access the configured model or API resource. "
            "Check the model name and project permissions."
        )
    if status_code == 400 or class_name in {"BadRequestError", "ClientError"}:
        return (
            f"{provider_label} rejected the reasoning request as invalid. "
            "Check the Render logs for the request error."
        )
    if class_name in {"APIConnectionError", "ServerError"}:
        return f"The Mind could not connect to the {provider_label} API."
    if class_name == "ValidationError":
        return (
            "The reasoning model produced a cognitive tool call that did not match "
            "the tool's governed schema."
        )
    if isinstance(exc, RuntimeError) and "maximum number of tool rounds" in str(exc):
        return (
            "The reasoning process exhausted its cognitive tool rounds before "
            "reaching a final response."
        )

    return (
        "The reasoning backend failed unexpectedly. "
        "Check the Render logs for the exception."
    )


def _validate_reasoning_configuration(settings: Any) -> str:
    provider = _effective_standalone_reasoning_provider(settings)
    if provider not in {"gemini", "openai", "echo", "disabled"}:
        raise RuntimeError(
            "STANDALONE_REASONING_PROVIDER must be one of: gemini, openai, echo "
            "(legacy REASONING_PROVIDER is still accepted)"
        )

    if os.getenv("RENDER", "").lower() == "true":
        if provider == "gemini" and not settings.gemini_api_key:
            raise RuntimeError(
                "GEMINI_API_KEY is not configured for Render. "
                "Set it in the Render service Environment."
            )
        if provider == "openai" and not settings.openai_api_key:
            raise RuntimeError(
                "OPENAI_API_KEY is not configured for Render. "
                "Set it in the Render service Environment."
            )
        if provider == "echo":
            raise RuntimeError(
                "REASONING_PROVIDER=echo is not allowed on Render. "
                "This is the standalone fallback provider; configure "
                "STANDALONE_REASONING_PROVIDER=gemini or openai "
                "(legacy REASONING_PROVIDER is still accepted)."
            )
    return provider


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    provider = settings.effective_standalone_reasoning_provider
    app.state.standalone_reasoning_provider = provider
    storage = await create_storage(settings)
    app.state.storage = storage
    app.state.runtime = storage.runtime
    app.state.diagnostics = storage.diagnostics
    app.state.evidence_store = storage.evidence
    app.state.mind_store = storage.mind
    app.state.journal_store = storage.journal
    app.state.memory_store = storage.memory
    app.state.mcp_service = CognitiveMcpService(
        mind=storage.mind,
        journal=storage.journal,
        memory=storage.memory,
    )
    records = RuntimeRecords(storage.mind)
    app.state.runtime_records = records
    app.state.host_behaviors = HostBehaviorRegistry(records)
    app.state.task_model_assignments = TaskModelAssignmentRegistry(records)
    app.state.task_behaviors = TaskBehaviorRegistry(records)
    app.state.provider_endpoints = ProviderEndpointRegistry(records)
    app.state.mcp_servers = MCPServerRegistry(records)
    app.state.accounts = AccountService(settings, records)
    from aicognitive_mind.voice_settings import VoiceSettings

    app.state.voice_settings = VoiceSettings(storage.mind)
    browser_eyes = BodyQueue(records, "eyes", BrowserVisionIngress())
    browser_ears = BodyQueue(records, "ears", BrowserAudioIngress())
    browser_face = BodyQueue(records, "face", BrowserAvatarOutput())
    browser_mouth = BodyQueue(records, "mouth", BrowserVoiceOutput())
    app.state.browser_eyes = browser_eyes
    app.state.browser_ears = browser_ears
    app.state.browser_face = browser_face
    app.state.browser_mouth = browser_mouth
    app.state.body = BodyRuntime(
        vision=browser_eyes,
        audio=browser_ears,
        voice=browser_mouth,
        avatar=browser_face,
    )
    fallback = StandaloneRuntime(settings, records)
    app.state.standalone = fallback
    hosts = HostRuntime(storage.mind, app.state.mcp_service, settings.reasoning_timeout_seconds)
    app.state.hosts = hosts
    engine = fallback
    interpreter = HostAwareInterpreter(fallback, hosts)
    evidence_review = SensoryEvidenceReviewTool(
        evidence=storage.evidence,
        journal=storage.journal,
        interpreter=interpreter,
    )
    core = CognitiveCore(
        mind=storage.mind,
        journal=storage.journal,
        memory=storage.memory,
        diagnostics=storage.diagnostics,
        engine=engine,
        reasoning_tools=(evidence_review,),
    )
    core = HostAwareCore(core, hosts)
    app.state.core = core
    app.state.evidence_review = evidence_review
    app.state.presence = PresenceResolver()
    app.state.mind_body = MindBodyBridge(
        core=core,
        body=app.state.body,
        interpreter=interpreter,
        evidence=storage.evidence,
        journal=storage.journal,
        presence=app.state.presence,
    )
    try:
        if settings.journal_review_interval_seconds:
            from aicognitive_mind.journal_review import JournalReviewRunner

            from aicognitive_mind.persistence import scope_storage

            selected = scope_storage(storage, settings.journal_review_mind_id or storage.mind_id)
            runner = JournalReviewRunner(
                CognitiveMcpService(selected.mind, selected.journal, selected.memory),
                selected.journal, RuntimeRecords(selected.mind),
            )
            async with runner.running(max(60, settings.journal_review_interval_seconds)):
                yield
        else:
            yield
    finally:
        await storage.runtime.close()


settings = get_settings()
app = FastAPI(title=settings.app_name, version="0.5.0", lifespan=lifespan)
app.include_router(create_admin_configuration_router(require_admin, _request_runtime))
app.include_router(create_host_events_router())
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
performance_samples = deque(maxlen=200)


@app.exception_handler(NamingChoiceRequired)
async def naming_choice_required_handler(request: Request, exc: NamingChoiceRequired) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"detail": {
            **naming_required_result(exc),
            "code": "naming_choice_required",
            "recoverable": True,
            "message": str(exc),
        }},
    )

@app.middleware("http")
async def record_request_performance(request: Request, call_next: Any) -> Response:
    started = time_module.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        route = getattr(request.scope.get("route"), "path", None) or request.url.path
        if not route.startswith("/static/") and route != "/v1/admin/diagnostics":
            # Use only static route templates to avoid disclosing path identifiers.
            safe_route = route if "{" not in route and route.count("/") <= 3 else "[parameterized]"
            performance_samples.appendleft({
                "time": datetime.now(UTC).isoformat(),
                "route": safe_route,
                "method": request.method,
                "status": status_code,
                "duration_ms": round((time_module.perf_counter()-started)*1000, 2),
                "source": "Body" if route.startswith("/v1/body/") else "API",
                "destination": safe_route,
                "operation": request.method + " " + safe_route,
                "trace_id": secrets.token_hex(8),
                "outcome": "Error" if status_code >= 400 else "Success",
            })



def _portal_session_record_key(token: str) -> str:
    return "portal_session_" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def realtime_session_scope(token: str) -> str:
    """Opaque browser comparison marker; never usable as a session credential."""
    return hashlib.sha256(("axiom-realtime-scope\0" + token).encode("utf-8")).hexdigest()


async def store_portal_session(app: FastAPI, token: str, mind_id: str, expires_at: float) -> None:
    """Persist portal login state so a Render process restart does not log users out."""
    records = app.state.runtime_records
    await records.create(
        _portal_session_record_key(token),
        {"account_mind_id": mind_id, "expires_at": float(expires_at)},
    )


async def read_portal_session(app: FastAPI, token: str) -> dict[str, Any] | None:
    if not token:
        return None
    records = app.state.runtime_records
    stored = await records.get(_portal_session_record_key(token))
    if not stored:
        return None
    try:
        expires_at = float(stored.get("expires_at", 0))
        mind_id = str(stored.get("account_mind_id", ""))
    except (TypeError, ValueError):
        return None
    if not mind_id or not math.isfinite(expires_at) or expires_at <= time_module.time():
        return None
    return {"mind_id": mind_id, "expires_at": expires_at}


async def revoke_portal_session(app: FastAPI, token: str) -> None:
    if not token:
        return
    records = app.state.runtime_records
    key = _portal_session_record_key(token)
    stored = await records.get(key)
    if not stored:
        return
    before = {
        "account_mind_id": stored.get("account_mind_id"),
        "expires_at": stored.get("expires_at"),
    }
    after = {**before, "expires_at": 0.0}
    await records.replace(key, before, after)


def _body_presence_scope(request: Request) -> tuple[str, str]:
    """Bind volatile person tracks to the authenticated Mind and Body session."""
    tenant_storage = getattr(request.state, "tenant_storage", None)
    mind_store = getattr(tenant_storage, "mind", None) or request.app.state.mind_store
    mind_id = str(getattr(mind_store, "mind_id", "axiom"))
    return mind_id, body_session.get()


@app.middleware("http")
async def select_body_session(request: Request, call_next: Any) -> Response:
    import re
    session = request.headers.get("x-body-session") or request.query_params.get("session_id", "legacy")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session):
        return Response("Invalid Body session", status_code=400)
    token = body_session.set(session)
    try:
        return await call_next(request)
    finally:
        body_session.reset(token)


@app.middleware("http")
async def protect_remote_runtime(request: Request, call_next: Any) -> Response:
    authorization = request.headers.get("authorization")
    public_path = (
        request.url.path in {"/health", "/ping"}
        or request.url.path == "/v1/portal/login"
        or request.url.path.startswith("/static/")
        # This endpoint authenticates its private, Mind-scoped host capability
        # in the handler. It exposes readiness metadata, never media or records.
        or request.url.path in {
            "/v1/host-events/ready", "/v1/host-events/fail",
            "/v1/host-events/input", "/v1/host-events/transcript",
        }
    )
    if public_path:
        return await call_next(request)

    session_token = request.cookies.get("axiom_portal_session", "")
    if session_token:
        session = await read_portal_session(request.app, session_token)
        if session is None:
            return Response(status_code=status.HTTP_401_UNAUTHORIZED)
        try:
            account = await request.app.state.accounts.resolve_subject(session["mind_id"])
        except (ValueError, CommitConflict):
            return Response(status_code=status.HTTP_401_UNAUTHORIZED)
        if account is None:
            return Response(status_code=status.HTTP_401_UNAUTHORIZED)
        # Explicit historical accounts retain the canonical storage, but an
        # unknown, expired or ambiguous cookie never falls back to that Mind.
        if account.mind_id == "__legacy__":
            return await call_next(request)
        # Backup and the deployment fallback switch remain root administration.
        # Body pages, queues, cognition and voice settings use the verified Mind.
        if request.url.path == "/v1/admin/backup" or (
            request.url.path.startswith("/v1/admin/body/")
            and request.url.path != "/v1/admin/body/voice/settings"
        ):
            return JSONResponse(
                {"detail": "This endpoint is not available for account-scoped sessions."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        request.state.tenant_storage = scope_storage(request.app.state.storage, account.mind_id)
        return await call_next(request)

    if app_access_authorized(authorization):
        return await call_next(request)

    return Response(status_code=status.HTTP_401_UNAUTHORIZED)


@app.post("/v1/portal/login")
async def portal_login(body: PortalLoginRequest, request: Request) -> Response:
    account = await request.app.state.accounts.authenticate(body.username, body.password)
    if account is None:
        return JSONResponse(
            {"detail": "Username or password was not accepted."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    token = secrets.token_urlsafe(32)
    await store_portal_session(
        request.app,
        token,
        account.mind_id,
        time_module.time() + 7 * 24 * 3600,
    )
    response = JSONResponse({"ok": True})
    response.set_cookie(
        "axiom_portal_session",
        token,
        max_age=7 * 24 * 3600,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
    )
    return response


@app.get("/", include_in_schema=False)
async def portal() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/body/live", include_in_schema=False)
async def live_body_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "live_body.html")


def _body_voice_settings_response(
    request: Request, values: dict[str, Any], *, include_secret: bool,
) -> dict[str, Any]:
    if getattr(request.state, "tenant_storage", None) is None:
        settings = get_settings()
        if include_secret and not values.get("fishAudioApiKey"):
            values["fishAudioApiKey"] = settings.fish_audio_api_key
        if values.get("fishAudioModel") is None:
            values["fishAudioModel"] = settings.fish_audio_model
        if values.get("fishAudioReferenceId") is None:
            values["fishAudioReferenceId"] = settings.fish_audio_reference_id
    if not include_secret:
        values.pop("fishAudioApiKey", None)
    return values


@app.get("/v1/body/voice/settings")
async def body_voice_settings(request: Request) -> dict[str, Any]:
    """Read non-secret voice preferences shared with Body clients."""
    values = await _request_runtime(request).voice_settings.read()
    return _body_voice_settings_response(request, values, include_secret=False)


@app.get("/v1/admin/body/voice/settings")
async def admin_body_voice_settings(request: Request) -> dict[str, Any]:
    """Read voice settings, including the API key, for authenticated administrators only."""
    require_admin(request)
    values = await _request_runtime(request).voice_settings.read()
    return _body_voice_settings_response(request, values, include_secret=True)


@app.post("/v1/admin/body/voice/settings")
async def update_admin_body_voice_settings(
    payload: BodyVoiceSettingsUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    """Persist voice and Fish Audio parameters for an authenticated administrator."""
    require_admin(request)
    try:
        values = await _request_runtime(request).voice_settings.update(
            expected_revision=payload.expected_revision,
            voice_name=payload.voice_name,
            fish_audio_api_key=payload.fish_audio_api_key,
            rate=payload.rate,
            pitch=payload.pitch,
            volume=payload.volume,
            fish_audio_model=payload.fish_audio_model,
            fish_audio_reference_id=payload.fish_audio_reference_id,
        )
    except CommitConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _body_voice_settings_response(request, values, include_secret=True)


@app.post("/v1/mind/body/see", response_model=EmbodiedInteractionResult)
async def mind_see(
    request: Request,
    express: bool = True,
) -> EmbodiedInteractionResult:
    bridge = cast(MindBodyBridge, _request_runtime(request).mind_body)
    try:
        return await bridge.see(
            express=express, presence_scope=_body_presence_scope(request)
        )
    except NamingChoiceRequired:
        raise
    except (MindNotInitializedError, RuntimeError, ValueError) as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if isinstance(exc, MindNotInitializedError)
            else status.HTTP_409_CONFLICT
        )
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception(
            "REASONING_DIAG interaction failed exception=%s status=%s detail=%s",
            exc.__class__.__name__,
            getattr(exc, "status_code", None) or getattr(exc, "code", None),
            str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=_reasoning_backend_error_detail(exc),
        ) from exc


@app.post("/v1/mind/body/hear", response_model=EmbodiedInteractionResult)
async def mind_hear(
    request: Request,
    express: bool = True,
) -> EmbodiedInteractionResult:
    bridge = cast(MindBodyBridge, _request_runtime(request).mind_body)
    try:
        return await bridge.hear(
            express=express, presence_scope=_body_presence_scope(request)
        )
    except NamingChoiceRequired:
        raise
    except (MindNotInitializedError, RuntimeError, ValueError) as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if isinstance(exc, MindNotInitializedError)
            else status.HTTP_409_CONFLICT
        )
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception(
            "REASONING_DIAG interaction failed exception=%s status=%s detail=%s",
            exc.__class__.__name__,
            getattr(exc, "status_code", None) or getattr(exc, "code", None),
            str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=_reasoning_backend_error_detail(exc),
        ) from exc


@app.get("/v1/portal/evidence")
async def portal_sensory_evidence(request: Request) -> dict[str, Any]:
    require_admin(request)
    tenant = getattr(request.state, "tenant_storage", None)
    evidence_store = cast(
        EvidenceStore,
        tenant.evidence if tenant is not None else request.app.state.evidence_store,
    )
    artifacts = await evidence_store.read()
    items = [artifact.reference().model_dump(mode="json") for artifact in artifacts]
    items.sort(key=lambda item: item["captured_at"], reverse=True)
    return {"items": items, "total": len(items)}


@app.delete("/v1/portal/evidence/{sha256}")
async def delete_portal_sensory_evidence(
    sha256: str,
    captured_at: datetime,
    request: Request,
) -> dict[str, bool]:
    require_admin(request)
    tenant = getattr(request.state, "tenant_storage", None)
    evidence_store = cast(
        EvidenceStore,
        tenant.evidence if tenant is not None else request.app.state.evidence_store,
    )
    deleted = await evidence_store.delete_exact(sha256=sha256, captured_at=captured_at)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sensory evidence artifact was not found",
        )
    return {"deleted": True}


@app.get(
    "/v1/evidence/{sha256}/metadata",
    response_model=SensoryEvidenceReference,
)
async def sensory_evidence_metadata(
    sha256: str,
    captured_at: datetime,
    request: Request,
) -> SensoryEvidenceReference:
    evidence_store = cast(EvidenceStore, _request_runtime(request).evidence_store)
    artifact = await evidence_store.find_exact(
        sha256=sha256,
        captured_at=captured_at,
    )
    if artifact is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sensory evidence artifact was not found",
        )
    return artifact.reference()


@app.get("/v1/evidence/{sha256}", include_in_schema=False)
async def sensory_evidence_media(
    sha256: str,
    captured_at: datetime,
    request: Request,
) -> Response:
    evidence_store = cast(EvidenceStore, _request_runtime(request).evidence_store)
    artifact = await evidence_store.find_exact(
        sha256=sha256,
        captured_at=captured_at,
    )
    if artifact is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sensory evidence artifact was not found",
        )
    try:
        payload = base64.b64decode(artifact.payload_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored sensory evidence is corrupted",
        ) from exc

    return Response(
        content=payload,
        media_type=artifact.media_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Evidence-SHA256": artifact.sha256,
            "X-Evidence-Captured-At": artifact.captured_at.isoformat(),
        },
    )


@app.get("/body/eyes", include_in_schema=False)
async def eyes_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "eyes.html")


@app.post("/v1/body/eyes/observe", response_model=EmbodiedInteractionResult)
async def receive_browser_observation(
    body: BrowserVisionObservationRequest,
    request: Request,
) -> EmbodiedInteractionResult:
    eyes = cast(BodyQueue, _request_runtime(request).browser_eyes)
    try:
        percept = type(eyes.adapter)().accept(
            image_data_url=body.image_data_url,
            width=body.width,
            height=body.height,
            source=body.source,
        )
        bridge = cast(MindBodyBridge, _request_runtime(request).mind_body)
        return await bridge.perceive(
            percept,
            express=False,
            automatic=True,
            presence_scope=_body_presence_scope(request),
        )
    except NamingChoiceRequired:
        raise
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE if isinstance(exc, RuntimeError)
            else status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@app.get("/v1/body/eyes/status")
async def eyes_status(request: Request) -> DeviceStatus:
    eyes = cast(BrowserVisionIngress, _request_runtime(request).browser_eyes)
    return await eyes.status()


@app.get("/v1/body/eyes/see", response_model=Percept)
async def body_see(request: Request) -> Percept:
    runtime = cast(BodyRuntime, _request_runtime(request).body)
    try:
        return await runtime.see()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc


@app.get("/body/ears", include_in_schema=False)
async def ears_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "ears.html")


@app.post("/v1/body/ears/observe", response_model=EmbodiedInteractionResult)
async def receive_browser_audio_observation(
    body: BrowserAudioObservationRequest,
    request: Request,
) -> EmbodiedInteractionResult:
    if body.conversation:
        await require_active_body_owner(request)
    ears = cast(BodyQueue, _request_runtime(request).browser_ears)
    try:
        percept = type(ears.adapter)().accept(
            audio_data_url=body.audio_data_url,
            duration_ms=body.duration_ms,
            source=body.source,
        )
        bridge = cast(MindBodyBridge, _request_runtime(request).mind_body)
        perception = bridge.perceive(
            percept,
            express=False,
            automatic=True,
            conversation=body.conversation,
            presence_scope=_body_presence_scope(request),
        )
        if not body.conversation:
            return await perception
        task = asyncio.create_task(perception)
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.1)
                if not task.done() and await request.is_disconnected():
                    raise HTTPException(status_code=499, detail="Spoken conversation was cancelled")
            return await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    except NamingChoiceRequired:
        raise
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE if isinstance(exc, RuntimeError)
            else status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@app.get("/v1/body/ears/status")
async def ears_status(request: Request) -> DeviceStatus:
    ears = cast(BrowserAudioIngress, _request_runtime(request).browser_ears)
    return await ears.status()


@app.get("/v1/body/ears/hear", response_model=Percept)
async def body_hear(request: Request) -> Percept:
    runtime = cast(BodyRuntime, _request_runtime(request).body)
    try:
        return await runtime.hear()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc


@app.get("/body/face", include_in_schema=False)
async def face_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "face.html")


@app.post("/v1/body/face/expression", response_model=ExpressionIntent)
async def set_face_expression(
    body: FaceExpressionRequest,
    request: Request,
) -> ExpressionIntent:
    runtime = cast(BodyRuntime, _request_runtime(request).body)
    intent = ExpressionIntent(
        modality=ExpressionModality.AVATAR,
        text=body.text,
        metadata={
            "expression": body.expression,
            "weight": body.weight,
        },
    )
    try:
        await runtime.present_intent(intent)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    return intent


@app.get("/v1/body/face/avatar", include_in_schema=False)
async def default_face_avatar() -> Response:
    return Response(
        content=build_genesis_vrm(),
        media_type="model/gltf-binary",
        headers={"Content-Disposition": 'inline; filename="genesis.vrm"'},
    )


@app.get("/v1/body/face/status")
async def face_status(request: Request) -> DeviceStatus:
    face = cast(BrowserAvatarOutput, _request_runtime(request).browser_face)
    return await face.status()


@app.get("/v1/body/face/next", response_model=ExpressionIntent | None)
async def next_face_intent(request: Request, response: Response) -> ExpressionIntent | None:
    face = cast(BrowserAvatarOutput, _request_runtime(request).browser_face)
    if body_session.get() == "legacy":
        return await face.consume()
    intent, receipt = await face.deliver()
    if receipt:
        response.headers["X-Body-Delivery"] = receipt
    return intent


@app.get("/body/mouth", include_in_schema=False)
async def mouth_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "mouth.html")


@app.post("/v1/body/session/active")
async def register_active_body_session(
    request: Request, body: BodySessionHeartbeat | None = None,
) -> dict[str, bool]:
    """Acquire, renew, transfer, or release this Mind's single live Body owner."""
    session_id = body_session.get()
    if session_id == "legacy":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A named live Body session is required",
        )
    records = cast(RuntimeRecords, _request_runtime(request).runtime_records)
    heartbeat = body or BodySessionHeartbeat()
    for _ in range(10):
        now = time_module.time()
        before = await records.get("active_body_session")
        if heartbeat.release:
            if not isinstance(before, dict) or before.get("session_id") != session_id:
                return {"registered": False, "active": False, "replaced": False}
            released = {"session_id": "legacy", "updated_at": now}
            if await records.replace("active_body_session", before, released):
                return {"registered": False, "active": False, "replaced": False}
            continue

        existing_session = before.get("session_id") if isinstance(before, dict) else None
        existing_updated_at = before.get("updated_at") if isinstance(before, dict) else None
        existing_fresh = (
            isinstance(existing_session, str)
            and bool(existing_session)
            and existing_session != "legacy"
            and not isinstance(existing_updated_at, bool)
            and isinstance(existing_updated_at, (int, float))
            and math.isfinite(existing_updated_at)
            and max(0.0, now - existing_updated_at) <= ACTIVE_BODY_FRESH_SECONDS
        )
        client_state = heartbeat.client_state
        explicitly_inactive = client_state is not None and (
            client_state.page_visible is False or client_state.page_focused is False
        )
        if existing_session == session_id and explicitly_inactive:
            released = {"session_id": "legacy", "updated_at": now}
            if await records.replace("active_body_session", before, released):
                return {"registered": False, "active": False, "replaced": False}
            continue
        focused_claim = (
            client_state is not None
            and client_state.page_visible is True
            and client_state.page_focused is True
        )
        if existing_session != session_id and not focused_claim:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A focused, visible Body window is required to acquire ownership",
            )
        replacing_other = existing_fresh and existing_session != session_id
        if replacing_other and not heartbeat.takeover:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Another live Body window currently owns this Mind",
            )

        value = {"session_id": session_id, "updated_at": now}
        if heartbeat.client_state is not None:
            value["client_state"] = heartbeat.client_state.model_dump(exclude_none=True)
        if before is None:
            try:
                await records.create("active_body_session", value)
                return {"registered": True, "active": True, "replaced": False}
            except CommitConflict:
                continue
        if await records.replace("active_body_session", before, value):
            return {"registered": True, "active": True, "replaced": replacing_other}
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Could not register the active Body session; retry",
    )


async def require_active_body_owner(request: Request) -> None:
    """Reject speech-producing work from stale, hidden, or superseded Body windows."""
    session_id = body_session.get()
    records = cast(RuntimeRecords, _request_runtime(request).runtime_records)
    active = await records.get("active_body_session")
    updated_at = active.get("updated_at") if isinstance(active, dict) else None
    if (
        not isinstance(active, dict)
        or active.get("session_id") != session_id
        or session_id == "legacy"
        or isinstance(updated_at, bool)
        or not isinstance(updated_at, (int, float))
        or not math.isfinite(updated_at)
        or max(0.0, time_module.time() - updated_at) > ACTIVE_BODY_FRESH_SECONDS
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Body window is not the active owner",
        )


async def _ensure_direct_speech_ready(request: Request) -> Any:
    context = _request_runtime(request)
    mind_store = cast(MindStore, context.mind_store)
    mind = await mind_store.load()
    if mind is not None:
        await ensure_naming_ready(mind, cast(JournalStore, context.journal_store))
    return context


@app.post("/v1/body/mouth/speak", response_model=ExpressionIntent)
async def speak_through_mouth(
    body: MouthSpeechRequest,
    request: Request,
) -> ExpressionIntent:
    context = await _ensure_direct_speech_ready(request)
    runtime = cast(BodyRuntime, context.body)
    voice_settings = await context.voice_settings.read()
    intent = configured_voice_intent(
        body.text,
        voice_settings,
        rate=body.rate,
        pitch=body.pitch,
        volume=body.volume,
        voice_name=body.voice_name,
    )
    try:
        await runtime.speak_intent(intent)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    return intent


@app.post("/v1/body/speech/fish-audio")
async def fish_audio_speech(
    body: FishSpeechRequest,
    request: Request,
) -> Response:
    """Render Axiom's spoken output through Fish Audio without exposing its API key."""
    context = await _ensure_direct_speech_ready(request)
    settings = getattr(context, "runtime_settings", None) or get_settings()
    voice_settings = await context.voice_settings.read()
    # Browser voice settings use a 0-1 volume scale; Fish uses dB.
    fish_volume = (body.volume - 1.0) * 20.0
    dispatcher = TaskModelDispatcher(context.runtime_records)
    try:
        if await dispatcher.is_configured("audio_voice"):
            audio = await dispatcher.execute(
                TaskExecutionContext(task="audio_voice"),
                {
                    "operation": "synthesize_voice",
                    "text": body.text,
                    "speed": body.rate,
                    "volume": fish_volume,
                },
            )
        else:
            # Keep deployment-provided/previously saved settings usable until an
            # administrator configures the new Audio/Voice task profile.
            fish_api_key = voice_settings.get("fishAudioApiKey") or settings.fish_audio_api_key
            if not fish_api_key:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Audio/Voice task is not configured for this account."
                    if getattr(request.state, "tenant_storage", None) is not None
                    else "Audio/Voice task is not configured and FISH_AUDIO_API_KEY is absent.",
                )
            renderer = FishAudioRenderer(
                api_key=fish_api_key,
                model=voice_settings.get("fishAudioModel") or settings.fish_audio_model,
                reference_id=(
                    voice_settings.get("fishAudioReferenceId")
                    if voice_settings.get("fishAudioReferenceId") is not None
                    else settings.fish_audio_reference_id
                ),
            )
            audio = await renderer.synthesize(
                body.text, speed=body.rate, volume=fish_volume
            )
    except (FishAudioError, TaskDispatchError) as exc:
        logger.warning("Audio/Voice task synthesis failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    await _ensure_direct_speech_ready(request)
    return Response(
        content=audio,
        media_type=getattr(audio, "media_type", "audio/mpeg"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/v1/body/mouth/status")
async def mouth_status(request: Request) -> DeviceStatus:
    mouth = cast(BrowserVoiceOutput, _request_runtime(request).browser_mouth)
    return await mouth.status()


@app.get("/v1/body/mouth/next", response_model=ExpressionIntent | None)
async def next_mouth_intent(request: Request, response: Response) -> ExpressionIntent | None:
    context = await _ensure_direct_speech_ready(request)
    mouth = cast(BrowserVoiceOutput, context.browser_mouth)
    if body_session.get() == "legacy":
        return await mouth.consume()
    await require_active_body_owner(request)
    intent, receipt = await mouth.deliver()
    if receipt:
        response.headers["X-Body-Delivery"] = receipt
    return intent


@app.get("/v1/body/mouth/events")
async def mouth_output_events(request: Request) -> StreamingResponse:
    """Push a readiness event when queued voice is available to the active Live Body."""
    session_id = body_session.get()
    if session_id == "legacy":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A named live Body session is required",
        )
    await require_active_body_owner(request)

    mouth = cast(BodyQueue, _request_runtime(request).browser_mouth)
    subscriber = subscribe_body_output(session_id, "mouth", mind_scope=mouth.output_scope)

    async def stream() -> AsyncIterator[str]:
        token = body_session.set(session_id)
        try:
            # Subscribe before checking the durable queue to close the enqueue/connect race.
            intent, _ = await mouth.deliver()
            if intent is not None:
                while not subscriber.empty():
                    subscriber.get_nowait()
                yield "event: voice-ready\ndata: {}\n\n"
            while not await request.is_disconnected():
                try:
                    await asyncio.wait_for(subscriber.get(), timeout=15)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                intent, _ = await mouth.deliver()
                if intent is not None:
                    # One wake-up is enough: the browser drains the durable queue.
                    while not subscriber.empty():
                        subscriber.get_nowait()
                    yield "event: voice-ready\ndata: {}\n\n"
        finally:
            unsubscribe_body_output(session_id, "mouth", subscriber, mind_scope=mouth.output_scope)
            body_session.reset(token)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@app.post("/v1/body/{modality}/ack")
async def acknowledge_body_output(modality: str, request: Request, delivery_id: str = Query(min_length=1, max_length=64)) -> dict[str, bool]:
    if modality not in {"face", "mouth"}:
        raise HTTPException(404, "Unknown output modality")
    queue = getattr(_request_runtime(request), "browser_" + modality)
    await queue.acknowledge(delivery_id)
    return {"acknowledged": True}


@app.post("/v1/host-events/ready")
async def body_ready_events(payload: BodyReadyRequest, request: Request) -> dict[str, Any]:
    """Wake an already authorized host without exporting portal credentials."""
    storage = scope_storage(request.app.state.storage, payload.mind_id)
    hosts = HostRuntime(storage.mind, None, get_settings().reasoning_timeout_seconds)
    try:
        return await hosts.ready_events(payload.lease_token, tuple(payload.after_request_ids))
    except PermissionError as exc:
        # A selector alone grants no access. The capability must match the host
        # record in precisely this Mind; unknown selectors and bad tokens agree.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid host capability") from exc
    except CommitConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Host connection changed; retry") from exc


@app.get("/v1/body/hosts/status")
async def body_hosts_status(request: Request) -> dict[str, Any]:
    """Return safe, read-only connection and Body request diagnostics."""
    # The authenticated deployment broker supplies Realtime's server credential;
    # each connection receives an MCP token scoped to its own account Mind.
    session_token = request.cookies.get("axiom_portal_session", "")
    realtime_available = bool(session_token and get_settings().openai_api_key)
    realtime = {
        "available": realtime_available,
        "reason": "" if realtime_available else (
            "Sign in to Axiom before starting voice." if not session_token
            else "Realtime voice is not configured."
        ),
        "scope": realtime_session_scope(session_token) if session_token else None,
    }
    hosts = getattr(_request_runtime(request), "hosts", None)
    if hosts is None:
        return {
            "realtime": realtime,
            "connected": False,
            "host": None,
            "lease_remaining_seconds": 0,
            "last_heartbeat_age_seconds": None,
            "requests": {"pending": 0, "in_progress": 0, "items": []},
        }
    return {**await hosts.status(), "realtime": realtime}


@app.get("/v1/body/camera/request")
async def next_camera_request(request: Request) -> dict[str, Any] | None:
    """Let the active browser Body poll for a host-requested bounded camera capture."""
    return await CameraRequestRuntime(_request_runtime(request).mind_store).next()


@app.post("/v1/body/camera/complete")
async def complete_camera_request(request: Request) -> dict[str, Any]:
    """Return a browser-owned camera capture to the waiting MCP host."""
    payload = await request.json()
    try:
        return await CameraRequestRuntime(_request_runtime(request).mind_store).complete(
            request_id=str(payload["request_id"]),
            image_data_url=str(payload["image_data_url"]),
            width=int(payload["width"]),
            height=int(payload["height"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/ping", include_in_schema=False)
async def ping() -> Response:
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.get("/health")
async def health(request: Request) -> dict[str, str]:
    await request.app.state.runtime.ping()
    return {"status": "healthy"}


@app.get("/v1/portal/status")
async def portal_status(request: Request) -> dict[str, Any]:
    context = _request_runtime(request)
    service = cast(CognitiveMcpService, context.mcp_service)
    try:
        result = await service.status()
        runtime_settings = get_settings()
        provider = str(
            getattr(
                context,
                "standalone_reasoning_provider",
                runtime_settings.effective_standalone_reasoning_provider,
            )
        ).strip().lower()
        model = getattr(
            context,
            "reasoning_model",
            getattr(getattr(context, "standalone", None), "model", "not started"),
        )
        requested_model = (
            runtime_settings.gemini_model
            if provider == "gemini"
            else runtime_settings.openai_model
            if provider == "openai"
            else "deterministic-echo"
        )

        # Axiom's canonical reasoning owner is the external AI host using MCP.
        # The embedded provider exists only so the standalone Body/API can
        # reason when no external host is driving the interaction.
        result["reasoning"] = {
            "primary_mode": "external_host",
            "active_host": await context.hosts.active() if hasattr(context, "hosts") else None,
            "fallback_enabled": provider != "disabled",
            "external_host_protocol": "MCP",
            "external_host_reasoning_owner": "connected MCP host",
            "standalone_fallback": {
                "provider": provider,
                "model": model,
                "requested_model": requested_model,
            },
            "standalone_fallback_provider": provider,
            "standalone_fallback_model": model,
            "standalone_fallback_requested_model": requested_model,
            # Backwards-compatible fields for older Body clients.
            "backend": provider,
            "model": model,
            "requested_model": requested_model,
        }
        result["administration"] = {
            "pin_required": bool(runtime_settings.admin_pin),
            "memory_editing": True,
            "body_settings_available": True,
            "body_fallback_settings_available": getattr(request.state, "tenant_storage", None) is None,
        }
        return result
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


@app.get("/v1/portal/memory")
async def portal_memory(
    request: Request,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    order: str = Query("newest", pattern="^(newest|oldest)$"),
    memory_class: MemoryClass | None = None,
    search: str | None = Query(None, max_length=200),
    association: str | None = Query(None, max_length=200),
    grounding: str | None = Query(None, max_length=200),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
) -> dict[str, Any]:
    tenant = getattr(request.state, "tenant_storage", None)
    memory_store = cast(MemoryStore, tenant.memory if tenant is not None else request.app.state.memory_store)
    formed_from = (
        datetime.combine(from_date, time.min, tzinfo=UTC)
        if from_date
        else None
    )
    formed_to = (
        datetime.combine(to_date, time.max, tzinfo=UTC)
        if to_date
        else None
    )
    memories, total = await memory_store.query_page(
        offset=offset,
        limit=limit,
        newest_first=order == "newest",
        memory_class=memory_class.value if memory_class else None,
        search=search.strip() if search else None,
        association=association.strip() if association else None,
        grounding=grounding.strip() if grounding else None,
        formed_from=formed_from,
        formed_to=formed_to,
    )
    next_offset = offset + len(memories)
    return {
        "items": memories,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": next_offset < total,
        "next_offset": next_offset if next_offset < total else None,
    }


@app.get("/v1/portal/journal")
async def portal_journal(
    request: Request,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    order: str = Query("newest", pattern="^(newest|oldest)$"),
    kind: JournalKind | None = None,
    search: str | None = Query(None, max_length=200),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
) -> dict[str, Any]:
    tenant = getattr(request.state, "tenant_storage", None)
    journal_store = cast(JournalStore, tenant.journal if tenant is not None else request.app.state.journal_store)
    occurred_from = (
        datetime.combine(from_date, time.min, tzinfo=UTC)
        if from_date
        else None
    )
    occurred_to = (
        datetime.combine(to_date, time.max, tzinfo=UTC)
        if to_date
        else None
    )
    entries, total = await journal_store.query_page(
        offset=offset,
        limit=limit,
        newest_first=order == "newest",
        kind=kind.value if kind else None,
        search=search.strip() if search else None,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
    )
    next_offset = offset + len(entries)
    return {
        "items": [_journal_summary(entry) for entry in entries],
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": next_offset < total,
        "next_offset": next_offset if next_offset < total else None,
    }


@app.post("/v1/portal/journal/detail", response_model=JournalEntry)
async def portal_journal_detail(
    body: JournalDetailRequest,
    request: Request,
) -> JournalEntry:
    tenant = getattr(request.state, "tenant_storage", None)
    journal_store = cast(JournalStore, tenant.journal if tenant is not None else request.app.state.journal_store)
    entry = await journal_store.find_exact(
        kind=body.kind.value,
        occurred_at=body.occurred_at,
    )
    if entry is not None:
        return entry
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Journal experience was not found",
    )


@app.post("/v1/portal/admin/journal/steward")
async def portal_journal_steward(body: JournalDetailRequest, request: Request) -> dict[str, Any]:
    """Read the recorded exchange for one journal entry in the active Mind."""
    from aicognitive_mind.steward_inspector import steward_inspection

    require_admin(request)
    tenant = getattr(request.state, "tenant_storage", None)
    storage = tenant if tenant is not None else request.app.state.storage
    if body.kind != JournalKind.INTERACTION:
        raise HTTPException(status_code=404, detail="Interaction was not found")
    entry = await storage.journal.find_exact(kind=body.kind.value, occurred_at=body.occurred_at)
    if entry is None:
        raise HTTPException(status_code=404, detail="Interaction was not found")
    trace_id = entry.experience.get("interaction_trace_id")
    events = await storage.diagnostics.interaction_events(trace_id) if trace_id else []
    return steward_inspection(entry, events)


async def _apply_admin_memory_revision(
    *,
    original: DurableMemory,
    replacement: DurableMemory,
    memory_store: MemoryStore,
    journal_store: JournalStore,
    channel: str,
) -> DurableMemory:
    from aicognitive_mind.commit import atomic
    class Revision:
        def __init__(self):
            self._memory, self._journal = memory_store, journal_store

        @atomic
        async def apply(self):
            governed_replacement = replacement.model_copy(
                update={
                    "formed_at": original.formed_at,
                    "artifacts": original.artifacts,
                }
            )
            revised = await self._memory.replace_exact(
                original,
                governed_replacement,
                recorded_by=CognitiveActor.CONSCIOUS_MEMORY_STEWARD,
            )
            if revised is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="The durable memory changed before this revision could be applied",
                )

            await self._journal.append(
                JournalEntry(
                    kind=JournalKind.MEMORY_REVISION,
                    experience={
                        "source": "human_administrator",
                        "channel": channel,
                        "before": original.model_dump(mode="python"),
                        "after": revised.model_dump(mode="python"),
                    },
                ),
                recorded_by=CognitiveActor.CONSCIOUS_MEMORY_STEWARD,
            )
            return revised
    return await Revision().apply()


@app.get("/v1/admin/backup", include_in_schema=False)
async def admin_backup(request: Request) -> Response:
    require_admin(request)

    mind_store = cast(MindStore, request.app.state.mind_store)
    journal_store = cast(JournalStore, request.app.state.journal_store)
    memory_store = cast(MemoryStore, request.app.state.memory_store)
    diagnostics_store = cast(DiagnosticStore, request.app.state.diagnostics)
    created_at = datetime.now(UTC)
    try:
        from aicognitive_mind.snapshot import cognitive_snapshot
        snapshot = await cognitive_snapshot(mind_store, journal_store, memory_store, diagnostics_store)
        mind, journal, memory, diagnostics = (snapshot[key] for key in ("mind", "journal", "memory", "diagnostics"))
        evidence = evidence_references_from_journal(journal)
        archive = build_backup_archive(
            mind=mind,
            journal=journal,
            memory=memory,
            diagnostics=diagnostics,
            evidence=evidence,
            storage_provider=get_settings().storage_provider.lower(),
            created_at=created_at,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Backup snapshot failed while reading or serializing cognitive state: "
                f"{exc.__class__.__name__}"
            ),
        ) from exc
    filename = backup_filename(created_at)
    return Response(
        content=archive,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )



class SkillDraftPayload(BaseModel):
    slug: str = Field(min_length=1, max_length=64)
    content: str = Field(max_length=200000)
    sha: str | None = None
    revision: int | None = Field(default=None, ge=0, strict=True)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    enabled: bool | None = None
    required: bool | None = None
    protected: bool | None = None


class SkillConfigurationPayload(SkillConfiguration):
    revision: int = Field(ge=0, strict=True)


def _skill_registry(request: Request) -> EffectiveSkillRegistry:
    return EffectiveSkillRegistry(_request_runtime(request).runtime_records)


def _require_root_skill_drafts(request: Request) -> None:
    # GitHub credentials and drafts are deployment-wide; local Mind settings
    # never grant an account access to those shared resources.
    if getattr(request.state, "tenant_storage", None) is not None:
        raise HTTPException(status_code=403, detail="Custom GitHub drafts are not available for account-scoped sessions.")


def _validate_skill_slug(slug: str) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug):
        raise HTTPException(status_code=400, detail="Invalid skill slug")


@app.get("/v1/admin/skill-configurations")
async def list_skill_configurations(request: Request) -> dict[str, Any]:
    require_admin(request)
    return {"items": await _skill_registry(request).list()}


@app.get("/v1/admin/skill-configurations/{slug}")
async def get_skill_configuration(slug: str, request: Request) -> dict[str, Any]:
    require_admin(request)
    _validate_skill_slug(slug)
    item = await _skill_registry(request).get(slug)
    if item is None:
        raise HTTPException(status_code=404, detail="Skill configuration not found")
    return item


@app.put("/v1/admin/skill-configurations/{slug}")
async def save_skill_configuration(
    slug: str, payload: SkillConfigurationPayload, request: Request,
) -> dict[str, Any]:
    require_admin(request)
    if slug != payload.slug:
        raise HTTPException(status_code=400, detail="Invalid skill slug")
    try:
        return await _skill_registry(request).save(
            slug, payload.model_dump(exclude={"revision"}), expected_revision=payload.revision,
        )
    except SkillRevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _skill_github_call(path: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any] | list[Any]:
    token = os.environ.get("AXIOM_GITHUB_TOKEN")
    repository = os.environ.get("AXIOM_GITHUB_REPOSITORY", "Moto1231/AICognitiveMind")
    if not token or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise HTTPException(status_code=503, detail="GitHub Skills integration requires AXIOM_GITHUB_TOKEN and a valid repository")
    url = "https://api.github.com/repos/" + repository + "/" + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "User-Agent": "Axiom-Skills-Admin",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(status_code=404, detail="Skill not found") from exc
        if exc.code in (409, 422):
            raise HTTPException(status_code=409, detail="GitHub revision conflict or invalid update") from exc
        raise HTTPException(status_code=502, detail="GitHub Skills request failed") from exc
    except (TimeoutError, urllib.error.URLError) as exc:
        raise HTTPException(status_code=502, detail="GitHub Skills connection failed") from exc


def _validate_skill_content(content: str) -> list[str]:
    errors = []
    if not content.startswith("---\n"):
        errors.append("SKILL.md must begin with YAML frontmatter (---)")
    else:
        parts = content.split("---", 2)
        header = parts[1] if len(parts) > 2 else ""
        if not re.search(r"(?m)^name:\s*\S+", header):
            errors.append("Frontmatter requires name")
        if not re.search(r"(?m)^description:\s*\S+", header):
            errors.append("Frontmatter requires description")
    if len(content.encode("utf-8")) > 200000:
        errors.append("Skill exceeds 200 KB")
    return errors


@app.get("/v1/admin/skills")
async def list_admin_skills(request: Request) -> dict[str, Any]:
    require_admin(request)
    core = [
        {key: value for key, value in item.items() if key != "content"}
        for item in await _skill_registry(request).list()
    ]
    if getattr(request.state, "tenant_storage", None) is not None:
        return {
            "items": core, "drafts_available": False,
            "drafts_error": "Custom GitHub drafts are not available for account-scoped sessions.",
        }
    try:
        result = await asyncio.to_thread(_skill_github_call, "contents/skills/drafts")
    except HTTPException as exc:
        if exc.status_code == 404:
            result = []
        else:
            return {"items": core, "drafts_available": False, "drafts_error": str(exc.detail)}
    drafts = [
        {"slug": item["name"], "path": item["path"], "required": False, "read_only": False,
         "source": "github_draft"}
        for item in result if isinstance(item, dict) and item.get("type") == "dir"
    ]
    return {"items": [*core, *drafts], "drafts_available": True, "drafts_error": None}


@app.get("/v1/admin/skills/{slug}")
async def get_admin_skill(slug: str, request: Request) -> dict[str, Any]:
    require_admin(request)
    _validate_skill_slug(slug)
    item = await _skill_registry(request).get(slug)
    if item is not None and request.query_params.get("source") != "github_draft":
        return {**item, "sha": None}
    _require_root_skill_drafts(request)
    result = await asyncio.to_thread(_skill_github_call, f"contents/skills/drafts/{slug}/SKILL.md")
    return {"slug": slug, "sha": result["sha"], "content": base64.b64decode(result["content"]).decode("utf-8"),
            "source": "github_draft"}


@app.post("/v1/admin/skills/validate")
async def validate_admin_skill(payload: SkillDraftPayload, request: Request) -> dict[str, Any]:
    require_admin(request)
    errors = _validate_skill_content(payload.content)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", payload.slug):
        errors.insert(0, "Skill ID must start with a lowercase letter or digit and contain only lowercase letters, digits, or hyphens (maximum 64 characters)")
    return {"valid": not errors, "errors": errors}


@app.put("/v1/admin/skills/{slug}")
async def save_admin_skill(slug: str, payload: SkillDraftPayload, request: Request) -> dict[str, Any]:
    require_admin(request)
    if slug != payload.slug or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug):
        raise HTTPException(status_code=400, detail="Invalid skill slug")
    item = await _skill_registry(request).get(slug)
    if item is not None and request.query_params.get("source") != "github_draft":
        if payload.revision is None:
            raise HTTPException(status_code=409, detail="Refresh the skill configuration and supply its revision before saving.")
        try:
            return await _skill_registry(request).save(
                slug, payload.model_dump(exclude_unset=True, exclude={"sha", "revision"}),
                expected_revision=payload.revision,
            )
        except SkillRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    _require_root_skill_drafts(request)
    errors = _validate_skill_content(payload.content)
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    body: dict[str, Any] = {
        "message": "Update Axiom skill draft: " + slug,
        "content": base64.b64encode(payload.content.encode("utf-8")).decode("ascii"),
    }
    if payload.sha:
        body["sha"] = payload.sha
    result = await asyncio.to_thread(_skill_github_call, f"contents/skills/drafts/{slug}/SKILL.md", "PUT", body)
    return {"slug": slug, "sha": result["content"]["sha"], "commit": result["commit"]["sha"], "status": "draft"}


@app.post("/v1/admin/skills/{slug}/prepare")
async def prepare_admin_skill(slug: str, request: Request) -> Response:
    require_admin(request)
    _validate_skill_slug(slug)
    item = await _skill_registry(request).get(slug)
    if item is not None and request.query_params.get("source") != "github_draft":
        return Response(content=item["content"], media_type="text/markdown", headers={
            "Content-Disposition": f'attachment; filename="{slug}-SKILL.md"', "Cache-Control": "no-store",
        })
    _require_root_skill_drafts(request)
    result = await asyncio.to_thread(_skill_github_call, f"contents/skills/drafts/{slug}/SKILL.md")
    content = base64.b64decode(result["content"])
    errors = _validate_skill_content(content.decode("utf-8"))
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    return Response(content=content, media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{slug}-SKILL.md"', "Cache-Control": "no-store"})


@app.get("/v1/admin/status")
async def admin_status(request: Request) -> dict[str, bool]:
    require_admin(request)
    return {"authorized": True, "memory_editing": True}


@app.get("/v1/admin/diagnostics")
async def admin_diagnostics(request: Request) -> dict[str, Any]:
    require_admin(request)
    service = cast(CognitiveMcpService, _request_runtime(request).mcp_service)
    return {
        "current_state": await service.read_current_state(),
        "performance": {
            "scope": "Current process, last 200 HTTP requests, not persisted",
            "samples": list(performance_samples),
        },
    }

@app.get("/v1/admin/body/fallback")
async def admin_body_fallback_settings(request: Request) -> dict[str, Any]:
    """Read Body fallback state for authenticated administrators."""
    require_admin(request)
    return {
        "enabled": body_allow_standalone_fallback_enabled(),
        "deployment_default": get_settings().body_allow_standalone_fallback,
        "runtime_override": body_allow_standalone_fallback_override(),
    }


@app.put("/v1/admin/body/fallback")
async def update_admin_body_fallback_settings(
    payload: BodyFallbackSettingsRequest,
    request: Request,
) -> dict[str, Any]:
    """Change the effective Body fallback setting until the service restarts."""
    require_admin(request)
    set_body_allow_standalone_fallback_override(payload.enabled)
    return {
        "enabled": body_allow_standalone_fallback_enabled(),
        "deployment_default": get_settings().body_allow_standalone_fallback,
        "runtime_override": body_allow_standalone_fallback_override(),
    }


@app.get("/v1/admin/host-behaviors")
async def admin_host_behaviors(request: Request) -> dict[str, Any]:
    require_admin(request)
    items, revision = await _request_runtime(request).host_behaviors.snapshot()
    return {"items": [item.model_dump(mode="json") for item in items], "revision": revision}


@app.get("/v1/admin/provider-endpoints")
async def admin_provider_endpoints(request: Request) -> dict[str, Any]:
    require_admin(request)
    items, revision = await _request_runtime(request).provider_endpoints.snapshot()
    return {"items": [enrich_endpoint_capabilities(item).model_dump(mode="json") for item in items], "revision": revision}


@app.put("/v1/admin/provider-endpoints")
async def replace_admin_provider_endpoints(
    payload: ProviderEndpointListRequest,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    try:
        registry = _request_runtime(request).provider_endpoints
        await registry.replace(payload.items, expected_revision=payload.expected_revision)
        items, revision = await registry.snapshot()
    except ProviderEndpointRevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"items": [enrich_endpoint_capabilities(item).model_dump(mode="json") for item in items], "revision": revision}


@app.post("/v1/admin/provider-endpoints/discover")
async def discover_admin_provider_endpoint_models(
    payload: ProviderEndpoint,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    try:
        details = await discover_endpoint_model_details(payload)
    except Exception as exc:
        logger.info("Provider model discovery failed for %s: %s", payload.name, exc)
        raise HTTPException(status_code=502, detail=f"Model discovery failed: {exc}") from exc
    return details


@app.post("/v1/admin/provider-endpoints/probe")
async def probe_admin_provider_endpoint_tools(
    payload: ProviderEndpoint,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    try:
        return await probe_endpoint_tools(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/v1/admin/mcp/servers")
async def admin_mcp_servers(request: Request) -> dict[str, Any]:
    require_admin(request)
    items = await _request_runtime(request).mcp_servers.list()
    return {"items": [item.model_dump(mode="json", by_alias=True) for item in items]}


@app.put("/v1/admin/mcp/servers")
async def replace_admin_mcp_servers(
    payload: MCPServerListRequest,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    try:
        items = await _request_runtime(request).mcp_servers.replace(payload.items)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"items": [item.model_dump(mode="json", by_alias=True) for item in items]}


@app.post("/v1/admin/mcp/servers/discover")
async def discover_admin_mcp_server(
    payload: MCPServerRecord,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    try:
        tools = await _request_runtime(request).mcp_servers.discover(payload)
    except Exception as exc:
        logger.info("MCP tool discovery failed for %s: %s", payload.name, exc)
        raise HTTPException(status_code=502, detail=f"MCP tool discovery failed: {exc}") from exc
    return {
        "items": [item.model_dump(mode="json", by_alias=True) for item in tools],
        "server_id": payload.id,
    }


@app.post("/v1/admin/mcp/tools/call")
async def call_admin_mcp_tool(
    payload: MCPToolCallRequest,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    servers = await _request_runtime(request).mcp_servers.list()
    server = next((item for item in servers if item.id == payload.server_id), None)
    if server is None:
        raise HTTPException(status_code=404, detail="MCP server not found")
    try:
        result = await _request_runtime(request).mcp_servers.call_tool(
            server,
            payload.tool_name,
            payload.arguments,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.info("MCP tool call failed for %s/%s: %s", server.name, payload.tool_name, exc)
        raise HTTPException(status_code=502, detail=f"MCP tool call failed: {exc}") from exc
    return result


@app.get("/v1/admin/task-behaviors")
async def admin_task_behaviors(request: Request) -> dict[str, Any]:
    require_admin(request)
    runtime = _request_runtime(request)
    items = await runtime.task_behaviors.list()
    configuration = await CognitiveConfigurationRegistry(runtime.runtime_records).effective()
    return {
        "items": [item.model_dump(mode="json") for item in items],
        "foundations": configuration["task_foundations"],
        "foundation_defaults": TASK_FOUNDATIONS,
    }


@app.put("/v1/admin/task-behaviors")
async def replace_admin_task_behaviors(
    payload: TaskBehaviorListRequest,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    try:
        items = await _request_runtime(request).task_behaviors.replace(payload.items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"items": [item.model_dump(mode="json") for item in items]}


@app.get("/v1/admin/task-model-assignments")
async def admin_task_model_assignments(request: Request) -> dict[str, Any]:
    require_admin(request)
    items = await _request_runtime(request).task_model_assignments.list()
    return {"items": [item.model_dump(mode="json") for item in items]}


@app.put("/v1/admin/task-model-assignments")
async def replace_admin_task_model_assignments(
    payload: TaskModelAssignmentListRequest,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    try:
        items = await _request_runtime(request).task_model_assignments.replace(payload.items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"items": [item.model_dump(mode="json") for item in items]}


@app.put("/v1/admin/host-behaviors")
async def replace_admin_host_behaviors(
    payload: HostBehaviorListRequest,
    request: Request,
) -> dict[str, Any]:
    require_admin(request)
    try:
        registry = _request_runtime(request).host_behaviors
        await registry.replace(payload.items, expected_revision=payload.expected_revision)
        items, revision = await registry.snapshot()
    except BehaviorRevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"items": [item.model_dump(mode="json") for item in items], "revision": revision}


@app.put("/v1/admin/memory", response_model=DurableMemory)
async def revise_memory(
    body: AdminMemoryRevisionRequest,
    request: Request,
) -> DurableMemory:
    require_admin(request)
    return await _apply_admin_memory_revision(
        original=body.original,
        replacement=body.replacement,
        memory_store=cast(MemoryStore, _request_runtime(request).memory_store),
        journal_store=cast(JournalStore, _request_runtime(request).journal_store),
        channel="portal",
    )


@app.put("/v1/admin/desktop/memory", response_model=DurableMemory)
async def revise_desktop_memory(
    body: DesktopAdminMemoryRevisionRequest,
    request: Request,
) -> DurableMemory:
    require_admin(request)
    memory_store = cast(MemoryStore, _request_runtime(request).memory_store)
    journal_store = cast(JournalStore, _request_runtime(request).journal_store)

    candidates = [
        memory
        for memory in await memory_store.read()
        if (
            memory.memory_class == body.original_memory_class
            and memory.formed_at == body.original_formed_at
            and memory.content == body.original_content
            and memory.associations == body.original_associations
            and memory.grounding == body.original_grounding
        )
    ]
    if len(candidates) != 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The durable memory could not be resolved uniquely; "
                "refresh memory before editing"
            ),
        )

    original = candidates[0]
    replacement = DurableMemory(
        memory_class=body.replacement_memory_class,
        formed_at=original.formed_at,
        content=body.replacement_content,
        associations=body.replacement_associations,
        grounding=body.replacement_grounding,
        artifacts=original.artifacts,
    )
    return await _apply_admin_memory_revision(
        original=original,
        replacement=replacement,
        memory_store=memory_store,
        journal_store=journal_store,
        channel="desktop",
    )


@app.post(
    "/v1/mind/initialize",
    response_model=CognitiveMind,
    status_code=status.HTTP_201_CREATED,
)
async def initialize_mind(body: InitializeMindRequest, request: Request) -> CognitiveMind:
    try:
        return await get_core(request).initialize(body.self_name, body.foundational_values)
    except MindAlreadyInitializedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This instance already contains its mind",
        ) from exc


@app.get("/v1/mind", response_model=CognitiveMind)
async def load_mind(request: Request) -> CognitiveMind:
    try:
        return await get_core(request).load_mind()
    except MindNotInitializedError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The mind has not been initialized",
        ) from exc


@app.post("/v1/mind/interactions", response_model=InteractionResult)
async def interact(body: InteractionRequest, request: Request) -> InteractionResult:
    try:
        return await get_core(request).interact(body.message)
    except NamingChoiceRequired:
        raise
    except MindNotInitializedError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The mind has not been initialized",
        ) from exc
    except Exception as exc:
        logger.exception(
            "REASONING_DIAG interaction failed exception=%s status=%s detail=%s",
            exc.__class__.__name__,
            getattr(exc, "status_code", None) or getattr(exc, "code", None),
            str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=_reasoning_backend_error_detail(exc),
        ) from exc


@app.post("/v1/mind/body/interact", response_model=InteractionResult)
async def embodied_text_interaction(
    body: InteractionRequest,
    request: Request,
    express: bool = True,
) -> InteractionResult:
    if express:
        await require_active_body_owner(request)
    try:
        bridge = cast(MindBodyBridge, _request_runtime(request).mind_body)
        return await bridge.interact(
            body.message,
            express=express,
            presence_scope=_body_presence_scope(request),
        )
    except NamingChoiceRequired:
        raise
    except MindNotInitializedError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The mind has not been initialized",
        ) from exc
    except Exception as exc:
        logger.exception(
            "REASONING_DIAG interaction failed exception=%s status=%s detail=%s",
            exc.__class__.__name__,
            getattr(exc, "status_code", None) or getattr(exc, "code", None),
            str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=_reasoning_backend_error_detail(exc),
        ) from exc


@app.get("/v1/mind/journal", response_model=list[JournalEntry])
async def read_journal(request: Request) -> list[JournalEntry]:
    try:
        return await get_core(request).read_journal()
    except MindNotInitializedError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The mind has not been initialized",
        ) from exc


@app.get("/v1/mind/memory", response_model=list[DurableMemory])
async def read_memory(request: Request) -> list[DurableMemory]:
    try:
        return await get_core(request).read_memory()
    except MindNotInitializedError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The mind has not been initialized",
        ) from exc


@app.get("/debug/diagnostics", response_model=list[DiagnosticObservation])
async def read_diagnostics(request: Request) -> list[DiagnosticObservation]:
    diagnostics = cast(DiagnosticStore, _request_runtime(request).diagnostics)
    return await diagnostics.read()
