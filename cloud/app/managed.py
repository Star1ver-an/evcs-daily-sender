"""Shared, versioned cloud plan. Only the authenticated manual bridge changes it."""
import json
import os
import re
import sqlite3
import stat
import tempfile
from copy import copy
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote, urlencode

from agent_wechat import AgentWechat, AgentWechatError
from settings import PLAN, BEIJING

PATH = Path('/records/cloud-plan.json')
FIELDS = {'revision', 'groupName', 'time', 'windowMinutes', 'enabled', 'until'}
DAY = timedelta(days=1)


class PlanError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def enabled():
    return os.environ.get('EVCS_MANAGED_PLAN') == '1'


def require(ok, code='invalid'):
    if not ok:
        raise PlanError(code)


@contextmanager
def lock():
    import fcntl
    with PATH.with_suffix('.lock').open('a+b') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def iso(s):
    require(type(s) is str and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', s))
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise PlanError('invalid') from None


def validate(p):
    require(type(p) is dict and set(p) in (FIELDS, FIELDS | {'groupNames'}))
    require(type(p['revision']) is int and 1 <= p['revision'] <= 2**53-1)
    name, at, window = p['groupName'], p['time'], p['windowMinutes']
    names = p.get('groupNames', [name])
    require(type(names) is list and 1 <= len(names) <= 20 and names[0] == name)
    require(all(type(v) is str and v == v.strip() and v.isprintable() and 0 < len(v) <= 64 for v in names))
    require(len(set(names))==len(names))
    require(type(at) is str and re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', at))
    require(type(window) is int and 5 <= window <= 60 and int(at[:2])*60+int(at[3:])+window <= 1440)
    require(type(p['enabled']) is bool)
    if p['until'] is not None:
        iso(p['until'])


def fingerprint(cfg, thread):
    require(type(thread) is str and re.fullmatch(r'[A-Za-z0-9_-]{1,247}@chatroom', thread), 'unverified')
    return sha256((cfg['own']+'\n'+thread).encode()).hexdigest()


class Schedule:
    def __init__(self, cfg, rows):
        require(PLAN.continuous and PLAN.source == 'platform' and cfg['account'] == PLAN.account and
                cfg['name'] == PLAN.room and fingerprint(cfg, cfg['thread']) == cfg['target'], 'unverified')
        require(type(rows) is list and rows and rows[0]['thread'] == cfg['thread'] and
                rows[0]['groupName'] == cfg['name'], 'storage')
        self.rows, self.rooms, self.index = rows, {}, 0
        self.base = cfg['target']
        previous = date.min
        for i, row in enumerate(rows, 1):
            require(set(row)-{'others'} == FIELDS | {'thread', 'from', 'skip'} and row['revision'] == i, 'storage')
            names = [row['groupName']] + [g['name'] for g in row.get('others',[])]
            validate(dict({k:row[k] for k in FIELDS},groupNames=names))
            since = iso(row['from'])
            require(since >= previous and type(row['skip']) is bool, 'storage')
            previous = since
            threads = [row['thread']] + [g['thread'] for g in row.get('others',[])]
            self.selected = [(fingerprint(cfg,t), n, t) for n,t in zip(names,threads)]
            require(len({t for _,_,t in self.selected})==len(names),'ambiguous')
            for target,name,_ in self.selected:
                self.rooms[target] = name
        self.revision = len(rows)
        self.target,self.group_name,self.thread = self.selected[0]
        self._own = cfg['own']

    def for_room(self, index):
        require(type(index) is int and 0 <= index < len(self.selected),'stale')
        view = copy(self)
        view.index = index
        view.target,view.group_name,view.thread = self.selected[index]
        return view

    def active_rooms(self, day=None):
        if day is None:
            return {target:name for target,name,_ in self.selected}
        stamp = (day+DAY).isoformat()
        row = next((r for r in reversed(self.rows) if r['from']<=stamp),None)
        if not row:
            return {}
        groups = [(row['thread'],row['groupName'])]+[(g['thread'],g['name']) for g in row.get('others',[])]
        return {fingerprint({'own':self._own},thread):name for thread,name in groups}

    def config(self, cfg):
        require(cfg['target'] == self.base and fingerprint(cfg, self.thread) == self.target, 'unverified')
        return dict(cfg, name=self.group_name, target=self.target, thread=self.thread)

    def public(self):
        return dict({k:self.rows[-1][k] for k in FIELDS},groupNames=list(self.active_rooms().values()))

    def _window(self, day):
        delivery = day + DAY
        stamp = delivery.isoformat()
        row = next((r for r in reversed(self.rows) if r['from'] <= stamp), None)
        if (day < PLAN.first_day or not row or not row['enabled'] or
                (row['until'] and stamp > row['until']) or (row['skip'] and stamp == row['from'])):
            return None, None
        start = datetime.combine(delivery, time.fromisoformat(row['time']), BEIJING)
        return start, start + timedelta(minutes=row['windowMinutes'])

    def start(self, day):
        return self._window(day)[0]

    def cutoff(self, day):
        return self._window(day)[1]

    def next_ms(self, now):
        today = now.astimezone(BEIJING).date()
        for day in (today-DAY, today):
            start = self.start(day)
            if start and start > now:
                return int(start.timestamp()*1000)
        return None


def load(cfg):
    # A missing or unreadable file must never reactivate the original schedule.
    try:
        info = PATH.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
                stat.S_IMODE(info.st_mode) == 0o600 and 0 < info.st_size <= 4*1024*1024, 'storage')
        data = json.loads(PATH.read_bytes())
        require(data['base'] == cfg['target'], 'unverified')
        return Schedule(cfg, data['versions'])
    except (OSError, KeyError, ValueError, TypeError, IndexError):
        raise PlanError('storage') from None


def persist(schedule):
    data = json.dumps({'base':schedule.base,'versions':schedule.rows},ensure_ascii=False).encode()
    require(len(data) <= 4*1024*1024, 'storage')
    with tempfile.NamedTemporaryFile(dir=PATH.parent, delete=False) as f:
        try:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, PATH)
            folder = os.open(PATH.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        finally:
            Path(f.name).unlink(missing_ok=True)


def initialize(cfg):
    """Explicit one-time migration. Not called by service startup or by a GET."""
    with lock():
        if PATH.exists():
            return load(cfg)
        row = dict(revision=1,groupName=cfg['name'],thread=cfg['thread'],time='07:00',
                   windowMinutes=30,until=None,enabled=PLAN.scheduled,skip=False)
        row['from'] = (PLAN.first_day+DAY).isoformat()
        p = Schedule(cfg,[row])
        persist(p)
        return p


def resolve(cfg, name):
    # Only return the exact, unique room. Never expose a roster to the platform.
    hub = AgentWechat(cfg['token'], cfg['account'], cfg['thread'], own_username=cfg['own'], group_name=cfg['name'])
    matches = set()
    args = {'limit':100}
    try:
        for _ in range(50):
            page = hub._request('/groups?'+urlencode(args))
            require(type(page) is dict and type(page.get('items')) is list,'unverified')
            for item in page['items']:
                require(type(item) is dict,'unverified')
                if name in (item.get('name'),item.get('displayName')) and item.get('isInGroup') is not False:
                    require(type(item.get('id')) is str and item['id']==item.get('roomId'),'unverified')
                    matches.add(item['id'])
            if not page.get('nextCursor'):
                break
            args['cursor'] = page['nextCursor']
        else:
            raise PlanError('unverified')
        require(matches,'not_found')
        require(len(matches)==1,'ambiguous')
        thread = matches.pop()
        fingerprint(cfg, thread)
        dest = AgentWechat(cfg['token'],cfg['account'],thread,own_username=cfg['own'],group_name=name)
        group = dest._request('/groups/'+quote(thread,safe=''))
        require(group and group.get('name')==group.get('displayName')==name and group.get('isInGroup') is True and
                group.get('id')==group.get('roomId')==thread and group.get('accountId',cfg['account'])==cfg['account'],'unverified')
        dest.check_target()
        return thread
    except AgentWechatError:
        raise PlanError('offline') from None


def submitted(day):
    path = PATH.parent/'outbox.sqlite'
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        return db.execute('SELECT 1 FROM deliveries WHERE business_key GLOB ? LIMIT 1',
                          ('evcs:daily:'+day.isoformat()+':*',)).fetchone() is not None


def save(cfg, plan, now):
    """Called with the same lock held by the scheduled sender."""
    require(enabled(), 'unverified')
    validate(plan)
    current = load(cfg)
    require(plan['revision']==current.revision, 'stale')
    today = now.astimezone(BEIJING).date()
    require(not plan['enabled'] or not plan['until'] or iso(plan['until']) >= today)
    names = plan.get('groupNames',[plan['groupName']])
    if dict(plan,groupNames=names) == current.public():
        return current
    existing = {name:thread for _,name,thread in current.selected}
    groups = []
    for name in names:
        thread = existing.get(name)
        if thread is None:
            require(now.timestamp() < cfg['expiry'], 'offline')
            thread = resolve(cfg,name)
        groups.append(dict(name=name,thread=thread))
    when = datetime.combine(today,time.fromisoformat(plan['time']),BEIJING)
    skip = when <= now or submitted(today-DAY)
    row = dict({k:plan[k] for k in FIELDS},revision=current.revision+1,thread=groups[0]['thread'],others=groups[1:],skip=skip)
    row['from'] = today.isoformat()
    result = Schedule(cfg, current.rows+[row])
    persist(result)
    return result
