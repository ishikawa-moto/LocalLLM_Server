"""Bind independently reviewed resource evidence to one fixed load-only trial."""
from ctypes import c_size_t, sizeof
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from types import MappingProxyType

BRANCH = "GSQ-LOAD-ONLY/CREATE-IN-JOB-LIST"
TARGET = "PC70"
CANDIDATE_PIN = "17b8a639ec9bba6b09323244fa306534036f4fabd6affccbc4222e08e36060ac"
ENGINE_PIN = "69260c4c96084a05b270db2b0ac1175da63fb079dac2634679689982910a8923"
SIZE_T_MAX = (1 << (8 * sizeof(c_size_t))) - 1
# Compiled trust anchors. This candidate has no real reviewed evidence or issuer.
_REVIEWED = MappingProxyType({})
_SCHEMA = "localbrain-load-commit/1"
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, eq=False)
class CommitTrial:
    trial_id: str


def _pairs(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("LOAD_COMMIT_EVIDENCE_DUPLICATE")
    return result


def _amount(value, minimum=0):
    if type(value) is not int or not minimum <= value <= SIZE_T_MAX:
        raise ValueError("LOAD_COMMIT_EVIDENCE_BYTES")
    return value


@dataclass(frozen=True)
class CommitBudget:
    trial: CommitTrial
    cap_bytes: int
    outside_job_bytes: int
    reserve: tuple[int, int, int, int]
    evidence_sha256: str
    evidence: bytes

    def fits(self, headroom_bytes):
        return (type(headroom_bytes) is int and self.reserve[1] < headroom_bytes <= SIZE_T_MAX
                and self.cap_bytes + self.outside_job_bytes + self.reserve[1] <= headroom_bytes)

    def verify(self):
        if (type(self.cap_bytes) is not int or type(self.outside_job_bytes) is not int
                or type(self.reserve) is not tuple or any(type(value) is not int for value in self.reserve)
                or reviewed_budget(self.trial, self.evidence) != self):
            raise ValueError("LOAD_COMMIT_EVIDENCE_CHANGED")


def reviewed_budget(trial, raw):
    if (type(trial) is not CommitTrial or type(trial.trial_id) is not str
            or not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", trial.trial_id)
            or type(raw) is not bytes or len(raw) > 16_384):
        raise ValueError("LOAD_COMMIT_EVIDENCE_UNBOUND")
    digest = sha256(raw).hexdigest()
    if _REVIEWED.get(trial.trial_id) != digest:
        raise ValueError("LOAD_COMMIT_EVIDENCE_UNREVIEWED")
    try:
        data = json.loads(raw, object_pairs_hook=_pairs)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("LOAD_COMMIT_EVIDENCE_FORMAT") from error
    scope = {"schema": _SCHEMA, "trial": trial.trial_id, "target": TARGET, "branch": BRANCH,
             "candidate_sha256": CANDIDATE_PIN, "engine_sha256": ENGINE_PIN, "unit": "bytes",
             "reserve_relation": "max-of-existing-floor-and-disjoint-production-plus-os",
             "outside_job_scope": "trial-increment-not-charged-to-this-job"}
    terms = {"job_hard_cap", "outside_job_increment", "existing_floor", "production_increment", "os_headroom"}
    if type(data) is not dict or set(data) != set(scope) | terms or any(
            data[key] != value for key, value in scope.items()):
        raise ValueError("LOAD_COMMIT_EVIDENCE_SCOPE")

    def reviewed_term(name):
        term = data[name]
        if (type(term) is not dict or set(term) != {"value", "basis_sha256"}
                or type(term["basis_sha256"]) is not str or not _DIGEST.fullmatch(term["basis_sha256"])):
            raise ValueError("LOAD_COMMIT_EVIDENCE_BASIS")
        return term["value"]

    def vector(name, minimum=0):
        values = reviewed_term(name)
        if type(values) is not dict or set(values) != {"ram", "commit", "vram", "disk_free"}:
            raise ValueError("LOAD_COMMIT_EVIDENCE_VECTOR")
        return tuple(_amount(values[key], minimum) for key in ("ram", "commit", "vram", "disk_free"))

    floor, production, system = vector("existing_floor", 1), vector("production_increment"), vector("os_headroom")
    # The existing floor and the composite reserve protect the same resources.
    reserve = tuple(_amount(max(a, b + c)) for a, b, c in zip(floor, production, system))
    return CommitBudget(trial, _amount(reviewed_term("job_hard_cap"), 1),
                        _amount(reviewed_term("outside_job_increment")), reserve, digest, raw)
