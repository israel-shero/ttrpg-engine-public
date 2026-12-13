"""Server-side authentication and campaign authorization for trusted adapters."""

from __future__ import annotations

import hmac
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol
from uuid import uuid4

from ttrpg_engine.commands import ActorAccess
from ttrpg_engine.contracts import Command, IDENTIFIER, Role
from ttrpg_engine.projections import ViewAccess

_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
MAX_SESSION_SECONDS = 3600


class AccessDenied(PermissionError):
    """A uniform response for absent, expired, revoked, or unauthorized access."""

    def __init__(self) -> None:
        super().__init__("Campaign access unavailable")


class Operation(StrEnum):
    PLAYER_READ = "player_read"
    GM_READ = "gm_read"
    ACTOR_WRITE = "actor_write"
    GM_WRITE = "gm_write"


def _id(value: object) -> bool:
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class Session:
    id: str
    principal_id: str
    digest: bytes = field(repr=False)
    expires_at: int
    revoked: bool = False


@dataclass(frozen=True, slots=True)
class Membership:
    campaign_id: str
    principal_id: str
    role: Role
    actor_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if (not _id(self.campaign_id) or not _id(self.principal_id)
                or not isinstance(self.role, Role)
                or not isinstance(self.actor_ids, frozenset)
                or not all(_id(actor_id) for actor_id in self.actor_ids)):
            raise ValueError("invalid campaign membership")


class Directory(Protocol):
    """Trusted storage interface. Implementations persist only session digests."""

    def session(self, digest: bytes) -> Session | None: ...
    def membership(self, campaign_id: str, principal_id: str) -> Membership | None: ...


@dataclass(frozen=True, slots=True)
class Authorized:
    session_id: str
    campaign_id: str
    principal_id: str
    operation: Operation
    actor_id: str | None

    def view_access(self) -> ViewAccess:
        if self.operation is Operation.PLAYER_READ:
            return ViewAccess(self.campaign_id, Role.PLAYER)
        if self.operation is Operation.GM_READ:
            return ViewAccess(self.campaign_id, Role.TRUSTED_GM)
        raise AccessDenied()

    def command_access(self, command: Command) -> ActorAccess:
        if command.actor_id != self.actor_id or command.campaign_id != self.campaign_id:
            raise AccessDenied()
        if self.operation is Operation.ACTOR_WRITE:
            return ActorAccess(self.campaign_id, self.principal_id, Role.PLAYER)
        if self.operation is Operation.GM_WRITE:
            return ActorAccess(self.campaign_id, self.principal_id, Role.TRUSTED_GM)
        raise AccessDenied()

    def audit_fields(self) -> dict[str, str]:
        return {
            "session_id": self.session_id, "campaign_id": self.campaign_id,
            "principal_id": self.principal_id, "operation": self.operation.value,
        }


class CampaignAuthorization:
    def __init__(self, directory: Directory, *, token_key: bytes,
                 clock: Callable[[], float] = time.time) -> None:
        if type(token_key) is not bytes or len(token_key) < 32:
            raise ValueError("token key must contain at least 32 bytes")
        self._directory = directory
        self._key = token_key
        self._clock = clock

    def _digest(self, token: str) -> bytes:
        return hmac.digest(self._key, token.encode("ascii"), "sha256")

    def issue(self, principal_id: str, *, lifetime: int = MAX_SESSION_SECONDS) -> tuple[str, Session]:
        """Use after external identity verification. Persist the session before delivery."""
        if not _id(principal_id) or type(lifetime) is not int or not 1 <= lifetime <= MAX_SESSION_SECONDS:
            raise ValueError("invalid verified principal or session lifetime")
        token = secrets.token_urlsafe(32)
        return token, Session(uuid4().hex, principal_id, self._digest(token),
                              int(self._clock()) + lifetime)

    def _verified_session(self, token: str) -> Session:
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise AccessDenied()
        digest = self._digest(token)
        try:
            session = self._directory.session(digest)
            if (
                not isinstance(session, Session) or session.revoked is not False
                or not _id(session.id) or not _id(session.principal_id)
                or type(session.digest) is not bytes or not hmac.compare_digest(session.digest, digest)
                or type(session.expires_at) is not int or session.expires_at <= int(self._clock())
            ):
                raise AccessDenied()
        except Exception:
            # No backend details or bearer values belong on a user-facing path.
            raise AccessDenied() from None
        return session

    def principal(self, token: str) -> str:
        """Identify a verified session before enumerating its memberships."""
        return self._verified_session(token).principal_id

    def verify_grant_owner(self, campaign_id: str, principal_id: str, actor_id: str) -> None:
        """Verify the trusted policy's owner against current campaign membership."""
        try:
            member = self._directory.membership(campaign_id, principal_id)
        except Exception:
            raise AccessDenied() from None
        if (
            not isinstance(member, Membership) or member.campaign_id != campaign_id
            or member.principal_id != principal_id or member.role is not Role.PLAYER
            or actor_id not in member.actor_ids
        ):
            raise AccessDenied()

    def authorize(self, token: str, campaign_id: str, operation: Operation, *,
                  actor_id: str | None = None) -> Authorized:
        if not _id(campaign_id) or not isinstance(operation, Operation):
            raise AccessDenied()
        writing = operation in (Operation.ACTOR_WRITE, Operation.GM_WRITE)
        if (writing and not _id(actor_id)) or (not writing and actor_id is not None):
            raise AccessDenied()
        session = self._verified_session(token)
        try:
            member = self._directory.membership(campaign_id, session.principal_id)
        except Exception:
            raise AccessDenied() from None
        if (
            not isinstance(member, Membership) or member.campaign_id != campaign_id
            or member.principal_id != session.principal_id
            or (operation in (Operation.GM_READ, Operation.GM_WRITE)
                and member.role is not Role.TRUSTED_GM)
            or (operation is Operation.ACTOR_WRITE and (
                member.role is not Role.PLAYER or actor_id not in member.actor_ids
            ))
        ):
            raise AccessDenied()
        return Authorized(session.id, campaign_id, session.principal_id, operation, actor_id)
