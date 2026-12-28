"""Local deployment adapter for pre-authorized Browser Chat operations.
The route receives neither a callable nor the ability to create approval records.
The private owner provides the immutable permit and the native preparation lease.
"""
from contextlib import closing
from dataclasses import dataclass
from math import isfinite
from threading import Lock
from uuid import UUID
import time

from qwen4_frames import require
from qwen4_release import connect


def digest(value):
    return type(value) is str and len(value)==64 and bytes.fromhex(value).hex()==value


@dataclass(frozen=True)
class Permit:
    operation: str
    request_id: str
    session_id: str
    prompt_sha: str
    wire: str
    release_sha: str
    expires: int

    def values(self):
        return (self.operation,self.request_id,self.session_id,self.prompt_sha,
                self.wire,self.release_sha,self.expires)


class DeploymentOwner:
    def __init__(self, database, release_sha, native, clock=time.time):
        require(digest(release_sha),'release')
        self.database,self.release_sha,self.native,self.clock=database,release_sha,native,clock
        self.lock=Lock()
        self.retained=None

    def available(self, review):
        return (review==self.release_sha and self.retained is None
                and self.native.available(review) is True)

    def validate(self, permit, cancel):
        now=self.clock()
        require(type(now) in (int,float) and isfinite(now) and now>0,'clock')
        require(type(permit) is Permit and permit.release_sha==self.release_sha
                and type(permit.expires) is int and now<permit.expires
                and all(digest(x) for x in (permit.operation,permit.prompt_sha,permit.wire))
                and all(type(x) is str and str(UUID(x))==x for x in
                        (permit.request_id,permit.session_id))
                and not cancel.is_set(),'permit')

    def prepare(self,rid,cid,prompt,wire,cancel,review):
        with self.lock:
            require(self.available(review) and not cancel.is_set(),'unavailable')
            permit=self.native.permit(rid,cid,prompt,wire,review)
            self.validate(permit,cancel)
            require(permit.values()[1:6]==(rid,cid,prompt,wire,review),'operation')
            lease=self.native.prepare(permit,cancel)
            self.retained=lease
            try:
                require(lease.operation.operation_id==permit.operation and
                        lease.request_id==rid and lease.wire==wire and
                        lease.cancel is cancel and lease.release_sha==review,'binding')
                with closing(connect(self.database)) as db:
                    db.execute('PRAGMA synchronous=FULL')
                    with db:
                        db.execute('BEGIN IMMEDIATE')
                        self.validate(permit,cancel)
                        result=db.execute("""INSERT INTO browser_release
                            (operation,request_id,session_id,prompt_sha,wire,release_sha,expires,state)
                            SELECT ?,?,?,?,?,?,?, 'approved' FROM qwen4_once
                            WHERE request_id=? AND session_id=? AND prompt_sha=? AND state='running'
                            AND NOT EXISTS (SELECT 1 FROM browser_claim WHERE request_id=? OR operation=?)
                            ON CONFLICT DO NOTHING""",
                            permit.values()+(rid,cid,prompt,rid,permit.operation))
                        if result.rowcount!=1:
                            # The issuer will refuse this exact, already revoked grant.
                            row=db.execute("""SELECT state FROM browser_release WHERE operation=?
                                AND request_id=? AND session_id=? AND prompt_sha=? AND wire=?
                                AND release_sha=? AND expires=?""",permit.values()).fetchone()
                            require(row==('revoked',),'admission')
                        self.validate(permit,cancel)
            except BaseException:
                if lease.release_if_confirmed() is True:
                    self.retained=None
                raise
            self.retained=None
            return lease

    def revoke(self,permit):
        # Issuance and the existing ReviewedAuthority consumption use the same DB.
        require(type(permit) is Permit and permit.release_sha==self.release_sha,'release')
        with closing(connect(self.database)) as db:
            db.execute('PRAGMA synchronous=FULL')
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute("""INSERT INTO browser_release
                    (operation,request_id,session_id,prompt_sha,wire,release_sha,expires,state)
                    VALUES (?,?,?,?,?,?,?,'revoked') ON CONFLICT DO NOTHING""",permit.values())
                changed=db.execute("""UPDATE browser_release SET state='revoked'
                    WHERE operation=? AND request_id=? AND session_id=? AND prompt_sha=?
                    AND wire=? AND release_sha=? AND expires=? AND state='approved'""",
                    permit.values()).rowcount
                if changed==0:
                    row=db.execute("""SELECT state FROM browser_release WHERE operation=? AND request_id=?
                        AND session_id=? AND prompt_sha=? AND wire=? AND release_sha=? AND expires=?""",
                        permit.values()).fetchone()
                    return row==('revoked',)
        return True
