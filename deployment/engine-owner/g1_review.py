"""Parent-side reviewed G1 helper profiles. Development hashes grant no rights."""
from types import MappingProxyType
from dataclasses import dataclass
from g1_limits import Deadlines

# The key is (bootstrap SHA-256, operation ID). No diagnostic timing defaults.
@dataclass(frozen=True)
class Review:
    cap_bytes: int
    deadlines: Deadlines

BOOTSTRAPS = MappingProxyType({})

@dataclass(frozen=True)
class EngineReview:
    cap_bytes: int
    projection_sha256: str
    resource_basis_sha256: str

ENGINES = MappingProxyType({})

# Independent release record. No entry may be inferred from an approval receipt alone.
_RELEASES = MappingProxyType({})

def require_release(operation,child,helper,engine):
    if type(helper) is not Review or type(engine) is not EngineReview:
        raise ValueError("G1_MISSING_REVIEW")
    identity=(child,helper.deadlines.basis_sha256,engine.projection_sha256,
              engine.resource_basis_sha256,helper.cap_bytes,engine.cap_bytes)
    if (_RELEASES.get(operation)!=identity or helper.deadlines.operation!=operation
            or BOOTSTRAPS.get((child,operation)) is not helper or ENGINES.get(operation) is not engine):
        raise ValueError("G1_RELEASE_UNBOUND")
