"""Single-use preparation exchange over an already authenticated-owned pipe."""
class Preparation:
    def __init__(self, operation, pipe, guard):
        if type(operation) is not str or len(operation) != 64 or any(c not in '0123456789abcdef' for c in operation):
            raise ValueError("G1_PREP_OPERATION")
        self.operation, self.pipe, self.guard = operation, pipe, guard
        self.used = False

    def _frame(self, name):
        return (name + " " + self.operation + "\n").encode("ascii")

    def parent(self, deadline, verify):
        if self.used: raise ValueError("G1_PREP_SPENT")
        self.used = True
        self.guard.check(deadline)
        if self.pipe.read_line(128, deadline) != self._frame("G1-PREP/1"):
            raise ValueError("G1_PREP_FRAME")
        self.guard.check(deadline)
        if verify() is not True:
            raise ValueError("G1_PREP_VERIFY")
        self.guard.check(deadline)
        if self.pipe.write_all(self._frame("G1-VERIFIED/1"), deadline) is not True:
            raise ValueError("G1_PREP_WRITE")
        self.guard.check(deadline)

    def child(self, deadline, load):
        if self.used: raise ValueError("G1_PREP_SPENT")
        self.used = True
        self.guard.check(deadline)
        loaded = load()
        self.guard.check(deadline)
        if self.pipe.write_all(self._frame("G1-PREP/1"), deadline) is not True:
            raise ValueError("G1_PREP_WRITE")
        self.guard.check(deadline)
        if self.pipe.read_line(128, deadline) != self._frame("G1-VERIFIED/1"):
            raise ValueError("G1_PREP_ACK")
        self.guard.check(deadline)
        return loaded
