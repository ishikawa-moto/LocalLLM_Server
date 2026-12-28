"""Join a deployment-reviewed operation to the same SQLite request before engine creation."""
from contextlib import closing
from hashlib import sha256
import startup_gate
from qwen4_release import connect
from uuid import UUID

from qwen4_frames import require


class RefusedBeforeClaim(Exception):
    """A definite policy refusal before issuing any engine capability."""


class ReleasedLowMemory(RefusedBeforeClaim):
    """Confirmed rejection before any native claim, with all preparation released."""


class BrowserIssuer:
    def __init__(self, database, authority):
        self.database, self.authority = database, authority
        if startup_gate.enabled():
            startup_gate.validate_schema(database)
            return
        with closing(connect(database)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS browser_claim(
                request_id TEXT PRIMARY KEY REFERENCES qwen4_once(request_id),
                operation TEXT UNIQUE NOT NULL, wire TEXT NOT NULL,
                release_sha TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('claimed','written')))""")

    def ready(self):
        return self.authority.available() is True

    def acquire(self, rid, digest, cancel):
        require(str(UUID(rid))==rid and not cancel.is_set(), 'request')
        with closing(connect(self.database)) as db:
            row=db.execute("SELECT session_id,prompt_sha FROM qwen4_once WHERE request_id=? AND state='running'",(rid,)).fetchone()
        require(row is not None,'request_not_running')
        cid, prompt = row
        # The authority owns the release, resource review, monotonic clock and retained OS handles.
        return self.authority.prepare(rid,cid,prompt,digest,cancel)

    def claim(self, lease, rid, digest, cancel):
        op=lease.operation.operation_id
        review=lease.release_sha
        require(all(type(s) is str and len(s)==64 and bytes.fromhex(s).hex()==s for s in (op,review,digest)),'pins')
        with closing(connect(self.database)) as db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute("SELECT session_id,prompt_sha FROM qwen4_once WHERE request_id=? AND state='running'",(rid,)).fetchone()
                require(row is not None and not cancel.is_set(),'inactive')
                if not startup_gate.opened():
                    raise RefusedBeforeClaim()
                decision = self.authority.consume(db,lease,rid,*row,digest,op,review)
                require(db.in_transaction,'transaction')
                if decision is False:
                    raise RefusedBeforeClaim()
                require(decision is True,'unknown_decision')
                db.execute("INSERT INTO browser_claim VALUES(?,?,?,?,'claimed')",(rid,op,digest,review))
                lease.attempt._check(lease.phases.first)
                require(not cancel.is_set(),'cancelled')
                if not startup_gate.opened():
                    raise RefusedBeforeClaim()
        return True

    def withdraw_before_claim(self, lease, rid, digest):
        op = lease.operation.operation_id
        with closing(connect(self.database)) as db:
            db.execute('PRAGMA synchronous=FULL')
            with db:
                db.execute('BEGIN IMMEDIATE')
                n = db.execute("""UPDATE browser_release SET state='revoked'
                    WHERE operation=? AND request_id=? AND wire=? AND release_sha=? AND state='approved'
                    AND NOT EXISTS (SELECT 1 FROM browser_claim WHERE request_id=? OR operation=?)""",
                    (op,rid,digest,lease.release_sha,rid,op))
                require(n.rowcount==1,'withdraw_unconfirmed')

    def confirm_write(self, lease, wire):
        # Only after the monitored writer has accepted the entire GEN frame.
        digest=sha256(wire).hexdigest()
        with closing(connect(self.database)) as db:
            db.execute('PRAGMA synchronous=FULL')
            with db:
                n=db.execute("""UPDATE browser_claim SET state='written'
                    WHERE request_id=? AND operation=? AND wire=? AND release_sha=? AND state='claimed'""",
                    (lease.request_id,lease.operation.operation_id,digest,lease.release_sha)).rowcount
                require(n==1,'write_receipt')
