"""Read the private deployment owner's grants. This component cannot issue grants."""
import math
import time
from qwen4_frames import require

# Provisioned by the deployment owner in the same database as browser_claim.
SCHEMA = """CREATE TABLE IF NOT EXISTS browser_release(
  operation TEXT PRIMARY KEY NOT NULL, request_id TEXT UNIQUE NOT NULL,
  session_id TEXT NOT NULL, prompt_sha TEXT NOT NULL, wire TEXT NOT NULL,
  release_sha TEXT NOT NULL, expires INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('approved','revoked','spent')))"""


class ReviewedAuthority:
    def __init__(self, owner, release_sha, clock=time.time):
        require(type(release_sha) is str and len(release_sha)==64 and
                bytes.fromhex(release_sha).hex()==release_sha,'release')
        self.owner, self.release_sha, self.clock = owner, release_sha, clock

    def available(self):
        return self.owner.available(self.release_sha) is True

    def prepare(self,rid,cid,prompt,digest,cancel):
        return self.owner.prepare(rid,cid,prompt,digest,cancel,self.release_sha)

    def consume(self,db,lease,rid,cid,prompt,digest,op,review):
        require(db.in_transaction,'transaction')
        if review!=self.release_sha or lease.operation.operation_id!=op:
            return False
        now=self.clock()
        require(type(now) in (int,float) and math.isfinite(now) and now>0,'clock')
        changed=db.execute("""UPDATE browser_release SET state='spent'
            WHERE state='approved' AND operation=? AND request_id=? AND session_id=?
            AND prompt_sha=? AND wire=? AND release_sha=? AND typeof(expires)='integer'
            AND expires>?""",(op,rid,cid,prompt,digest,review,now)).rowcount
        return changed==1


import startup_gate
import sqlite3
from contextlib import closing

DATABASE = 'runtime/qwen4-once.sqlite3'
DDL = SCHEMA + """;
CREATE TABLE qwen4_once (
                request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, prompt_sha TEXT NOT NULL,
                state TEXT CHECK(state IN ('running','complete','cancelled','unknown')) NOT NULL,
                answer_sha TEXT);
CREATE UNIQUE INDEX qwen4_active
                ON qwen4_once((1)) WHERE state IN ('running','unknown');
CREATE TABLE browser_claim(
                request_id TEXT PRIMARY KEY REFERENCES qwen4_once(request_id),
                operation TEXT UNIQUE NOT NULL, wire TEXT NOT NULL,
                release_sha TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('claimed','written')));"""


def connect(path):
    db=startup_gate.connect(path,timeout=2)
    try:
        if startup_gate.enabled():
            # Verify partial-index predicates as well as the column and index shapes.
            with closing(sqlite3.connect(':memory:')) as reference:
                reference.executescript(DDL)
                query="SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
                require(db.execute(query).fetchall()==reference.execute(query).fetchall(),'ledger_schema')
        return db
    except BaseException:
        db.close()
        raise
