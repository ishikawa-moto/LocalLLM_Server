"""Explicit G1 deadlines on the same Windows monotonic clock as the parent."""
from dataclasses import dataclass
import math
import re


@dataclass(frozen=True)
class Deadlines:
    operation: str
    basis_sha256: str
    first: float
    parent: float
    reverse: float
    close: float
    overall: float

    def __post_init__(self):
        if (not all(type(s) is str and re.fullmatch("[a-f0-9]{64}", s)
                    for s in (self.operation, self.basis_sha256))
                or not all(type(t) is float and math.isfinite(t) and t > 0 for t in self.times)
                or tuple(sorted(self.times)) != self.times):
            raise ValueError("G1_PHASE_DEADLINES_UNPROVEN")

    @property
    def times(self):
        return self.first, self.parent, self.reverse, self.close, self.overall

    def wire(self):
        return (self.basis_sha256, *(value.hex() for value in self.times))

    @classmethod
    def read(cls, operation, values):
        basis, *times = values
        if len(times) != 5 or not all(re.fullmatch(r"0x[0-9a-f]+\.[0-9a-f]+p[+-][0-9]+", t) for t in times):
            raise ValueError("G1_PHASE_DEADLINES_UNPROVEN")
        return cls(operation, basis, *(float.fromhex(t) for t in times))
