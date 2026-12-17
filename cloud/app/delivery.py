"""Record an irreversible submit attempt before contacting the local hub."""
import hashlib
import sqlite3
import time

from agent_wechat import AgentWechatError

ACTIVE = ('queued', 'submitting', 'unconfirmed')
STATES = ACTIVE + ('accepted', 'failed', 'needs_review', 'cancelled')

def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()

class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=4)
        self.db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            business_key TEXT PRIMARY KEY, content_hash TEXT NOT NULL, status TEXT NOT NULL,
            created INTEGER NOT NULL, updated INTEGER NOT NULL, receipt TEXT)""")
        self.db.commit()

    def close(self):
        self.db.close()

    def read(self, key):
        return self.db.execute("SELECT status,content_hash,receipt FROM deliveries WHERE business_key=?", (key,)).fetchone()

    def _update(self, key, received):
        if not received:
            return self.read(key)[0]
        state, receipt = received['state'], received['id']
        if state not in STATES or not receipt:
            raise AgentWechatError('返回状态无法核实')
        with self.db:
            self.db.execute("""UPDATE deliveries SET status=?,updated=?,receipt=?
                WHERE business_key=? AND status IN ('queued','submitting','unconfirmed')
                AND (receipt IS NULL OR receipt=?)""", (state,int(time.time()),receipt,key,receipt))
        return self.read(key)[0]

    def reconcile(self, client, key):
        row = self.read(key)
        if row is None or row[0] not in ACTIVE:
            return row[0] if row else None
        return self._update(key, client.lookup(key))

    def submit_once(self, client, key, text, valid=lambda: True):
        existing = self.read(key)
        if existing:
            if digest(text) != existing[1]:
                raise AgentWechatError('同一任务的内容已变化，暂停自动发送')
            return self.reconcile(client, key)
        client.check_target()
        if not valid():
            raise AgentWechatError('已超出发送时间')
        current = int(time.time())
        with self.db:
            n = self.db.execute("""INSERT INTO deliveries VALUES(?,?,'unconfirmed',?,?,NULL)
                ON CONFLICT(business_key) DO NOTHING""",(key,digest(text),current,current)).rowcount
        if n != 1:
            winner = self.read(key)
            if not winner or winner[1] != digest(text):
                raise AgentWechatError('同一任务的内容已变化，暂停自动发送')
            return self.reconcile(client, key)
        if not valid():
            raise AgentWechatError('发送时段已结束，转人工检查')
        return self._update(key, client.send_text(text, key, valid=valid))
