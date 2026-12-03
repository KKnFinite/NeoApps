"""MotherBrain lifecycle coordination for an operation and one node."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class NodeLifecycle:
    state: str
    blockers: tuple[str, ...]

    def as_payload(self):
        return asdict(self)


def evaluate_node(operation, completion):
    if operation.archived_at_utc is not None or operation.locked_at_utc is not None:
        return NodeLifecycle("archived", ())
    blockers = tuple(completion())
    return NodeLifecycle("live" if blockers else "finalized", blockers)
