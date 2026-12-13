"""Durable, trusted issuance for reviewed public checks."""

from dataclasses import asdict, dataclass

from ttrpg_engine.commands import ActionSlot, ActorAccess, _authorize
from ttrpg_engine.contracts import Command, ContractError, ErrorCode, IDENTIFIER, Role, Visibility
from ttrpg_engine.storage.postgres import PostgresRepository
from ttrpg_engine.storage.sqlite import SQLiteRepository


class DurableCheckGrants:
    def __init__(self, repository: SQLiteRepository | PostgresRepository) -> None:
        self._repository = repository

    def issue(self, command: Command, slot: ActionSlot, issuer: ActorAccess) -> None:
        if issuer.role is not Role.TRUSTED_GM:
            raise ContractError(ErrorCode.FORBIDDEN, "grant issuance requires the trusted GM")
        _authorize(command, slot, issuer)
        if (slot.visibility is not Visibility.PUBLIC or slot.followup is not None
                or not isinstance(slot.owner_id, str) or not IDENTIFIER.fullmatch(slot.owner_id)):
            raise ContractError(ErrorCode.INVALID_COMMAND, "expected a bounded public check grant")
        with self._repository.transaction() as tx:
            tx.save_action_grant(command, {"command": command.to_mapping(), "slot": asdict(slot)})

    def issue_runtime(
        self, command: Command, policy: "RuntimeCheckPolicy", issuer: ActorAccess,
        *, dc: int, modifier: int, cost: int,
    ) -> None:
        if issuer.role is not Role.TRUSTED_GM:
            raise ContractError(ErrorCode.FORBIDDEN, "grant issuance requires the trusted GM")
        slot = policy.slot(command, dc=dc, modifier=modifier, cost=cost)
        _authorize(command, slot, issuer)
        with self._repository.transaction() as tx:
            tx.save_action_grant(command, {
                "command": command.to_mapping(), "slot": asdict(slot),
                "runtime_issuer": issuer.principal_id,
            })

    def current_runtime(self, campaign_id: str, *, public_only: bool = False) -> Command | None:
        """Trusted discovery; expose only the exact command, never adjudication."""
        with self._repository.transaction() as tx:
            payload = tx.current_runtime_grant(campaign_id)
            if public_only and any(event.visibility != Visibility.PUBLIC for event in tx.events(campaign_id)):
                return None
        return Command.from_mapping(payload["command"]) if payload is not None else None

    def lookup(self, command: Command) -> ActionSlot | None:
        with self._repository.transaction() as tx:
            payload = tx.action_grant(command.campaign_id, command.action_id)
        if payload is None or payload["command"] != command.to_mapping():
            return None
        return ActionSlot(**(payload["slot"] | {"visibility": Visibility.PUBLIC}))


@dataclass(frozen=True, slots=True)
class RuntimeCheckPolicy:
    """Trusted campaign/actor policy, never constructed from wire input."""

    owner_id: str
    targets: frozenset[str | None]
    modifiers: frozenset[int]
    action_budget: int
    min_dc: int = 0
    max_dc: int = 40
    max_cost: int = 1

    def __post_init__(self) -> None:
        if (
            not isinstance(self.owner_id, str) or not IDENTIFIER.fullmatch(self.owner_id)
            or not isinstance(self.targets, frozenset) or not self.targets
            or not all(t is None or isinstance(t, str) and IDENTIFIER.fullmatch(t) for t in self.targets)
            or not isinstance(self.modifiers, frozenset) or not self.modifiers
            or not all(type(m) is int and -100 <= m <= 100 for m in self.modifiers)
            or not all(type(n) is int for n in (self.action_budget, self.min_dc, self.max_dc, self.max_cost))
            or not 0 <= self.min_dc <= self.max_dc <= 200
            or not 1 <= self.max_cost <= self.action_budget <= 1000
        ):
            raise ValueError("invalid runtime check policy")

    def slot(self, command: Command, *, dc: int, modifier: int, cost: int) -> ActionSlot:
        if (
            command.target_id not in self.targets or type(dc) is not int
            or not self.min_dc <= dc <= self.max_dc
            or type(modifier) is not int or modifier not in self.modifiers
            or type(cost) is not int or not 1 <= cost <= self.max_cost
        ):
            raise ContractError(ErrorCode.INVALID_COMMAND, "check outside campaign policy")
        return ActionSlot(
            command.campaign_id, command.actor_id, self.owner_id, command.target_id,
            command.action_id, command.intent_id, command.expected_revision,
            Visibility.PUBLIC, dc, modifier, self.action_budget, cost,
        )
