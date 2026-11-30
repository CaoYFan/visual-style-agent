from __future__ import annotations

from .platforms import registry
import fcntl
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from .domain import AgentError, Cancelled, NeedsInput


_task_locks = {}
_task_locks_guard = threading.Lock()


def _clear_inherited_task_locks():
    global _task_locks_guard
    for _, handle, _ in _task_locks.values():
        handle.close()
    _task_locks.clear()
    _task_locks_guard = threading.Lock()


os.register_at_fork(after_in_child=_clear_inherited_task_locks)


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def write_json(path: Path, value):
    atomic_write(path, (canonical(value) + "\n").encode())


@contextmanager
def single_task_lock(root: Path, *, reentrant=True):
    root = root.resolve()
    owner = (os.getpid(), threading.get_ident())
    with _task_locks_guard:
        if held := _task_locks.get(root):
            if not reentrant or held[0] != owner:
                raise AgentError("Another task is running in this data directory")
            held[2] += 1
        else:
            root.mkdir(parents=True, exist_ok=True)
            handle = (root / "agent.lock").open("a+")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException as error:
                handle.close()
                if isinstance(error, BlockingIOError):
                    raise AgentError("Another task is running in this data directory") from error
                raise
            _task_locks[root] = [owner, handle, 1]
    try:
        yield
    finally:
        if os.getpid() == owner[0]:
            with _task_locks_guard:
                held = _task_locks[root]
                held[2] -= 1
                if held[2] == 0:
                    try:
                        fcntl.flock(held[1], fcntl.LOCK_UN)
                    finally:
                        held[1].close()
                        del _task_locks[root]


@contextmanager
def run_lock(root: Path, job: str):
    # Existing standalone commands retain their directory lock. Queued runs lock independently.
    with single_task_lock(root/"locks"/job,reentrant=False):
        yield


class Store:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.guard = None
        self.active_node = None
        self._savepoint = 0
        root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / "business.sqlite")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          PRAGMA synchronous=FULL;
          CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, config TEXT, request TEXT, status TEXT, reason TEXT);
          CREATE TABLE IF NOT EXISTS records(job TEXT, kind TEXT, key TEXT, data TEXT, PRIMARY KEY(job,kind,key));
          CREATE TABLE IF NOT EXISTS stages(job TEXT, key TEXT, input_hash TEXT, task TEXT, status TEXT, result TEXT,
            PRIMARY KEY(job,key));
          CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, job TEXT, stage TEXT, type TEXT, data TEXT);
          CREATE TABLE IF NOT EXISTS counters(job TEXT, kind TEXT, used INTEGER, PRIMARY KEY(job,kind));
          CREATE TABLE IF NOT EXISTS rounds(job TEXT, idx INTEGER, product TEXT, data TEXT,
            PRIMARY KEY(job,idx), UNIQUE(job,product));
          CREATE TABLE IF NOT EXISTS migrations(version INTEGER PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, request_hash TEXT NOT NULL, request TEXT NOT NULL,
            created_at REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS brands(id TEXT PRIMARY KEY, name TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS brand_keys(namespace TEXT, kind TEXT, value TEXT, brand_id TEXT NOT NULL,
            PRIMARY KEY(namespace,kind,value));
          CREATE TABLE IF NOT EXISTS brand_tasks(id TEXT PRIMARY KEY, brand_id TEXT UNIQUE NOT NULL, created_at REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS learning_scopes(id TEXT PRIMARY KEY, task_id TEXT NOT NULL, category TEXT NOT NULL,
            series TEXT NOT NULL, substyle TEXT NOT NULL, UNIQUE(task_id,category,series,substyle));
          CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, task_id TEXT NOT NULL, scope_id TEXT NOT NULL,
            batch_id TEXT NOT NULL, config TEXT NOT NULL, mode TEXT NOT NULL, brief TEXT NOT NULL,
            status TEXT NOT NULL, reason TEXT, created_at REAL NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
            next_run_at REAL NOT NULL DEFAULT 0, retries INTEGER NOT NULL DEFAULT 0,
            snapshot TEXT, command TEXT, owner TEXT, token INTEGER NOT NULL DEFAULT 0, lease_until REAL, retry_policy TEXT);
          CREATE TABLE IF NOT EXISTS batch_items(id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, position INTEGER NOT NULL,
            source TEXT NOT NULL, data TEXT, status TEXT NOT NULL, reason TEXT, brand_id TEXT, scope_id TEXT,
            product_key TEXT, run_id TEXT, evidence TEXT, duplicate_of TEXT);
          CREATE INDEX IF NOT EXISTS items_identity ON batch_items(scope_id,product_key,status);
          CREATE INDEX IF NOT EXISTS runnable ON runs(status,next_run_at,priority,created_at);
          CREATE TABLE IF NOT EXISTS leases(resource TEXT PRIMARY KEY, owner TEXT NOT NULL, run_id TEXT NOT NULL,
            token INTEGER NOT NULL, expires_at REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS resource_pauses(resource TEXT PRIMARY KEY, reason TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS collection_holds(resource TEXT PRIMARY KEY, run_id TEXT UNIQUE NOT NULL);
          CREATE TABLE IF NOT EXISTS budget_accounts(scope TEXT, id TEXT, kind TEXT, ceiling INTEGER NOT NULL,
            used INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,id,kind));
          CREATE TABLE IF NOT EXISTS model_budget_accounts(scope TEXT,id TEXT,kind TEXT,currency TEXT NOT NULL,
            ceiling INTEGER NOT NULL,used INTEGER NOT NULL,reserved INTEGER NOT NULL,PRIMARY KEY(scope,id,kind));
          CREATE TABLE IF NOT EXISTS model_calls(job TEXT,id TEXT,stage TEXT,model TEXT,status TEXT,
            reservation TEXT NOT NULL,receipt TEXT,PRIMARY KEY(job,id));
          CREATE TABLE IF NOT EXISTS model_entries(
            id INTEGER PRIMARY KEY,job TEXT NOT NULL,call_id TEXT,kind TEXT NOT NULL,
            amounts TEXT NOT NULL,reason TEXT,operator TEXT,
            created_at REAL NOT NULL DEFAULT (unixepoch()),
            CHECK(kind IN ('reserve','settle','release','unknown_writeoff','adjustment')),
            CHECK((kind='adjustment' AND reason IS NOT NULL AND operator IS NOT NULL AND length(trim(reason))>0 AND length(trim(operator))>0)
               OR (kind!='adjustment' AND call_id IS NOT NULL)));
          CREATE UNIQUE INDEX IF NOT EXISTS model_entry_once ON model_entries(job,call_id,kind)
            WHERE kind NOT IN ('adjustment','release');
          CREATE TRIGGER IF NOT EXISTS model_entry_call BEFORE INSERT ON model_entries
            WHEN NEW.kind!='adjustment' AND NOT EXISTS(
              SELECT 1 FROM model_calls WHERE job=NEW.job AND id=NEW.call_id)
            BEGIN SELECT RAISE(ABORT,'unknown model call'); END;
          INSERT OR IGNORE INTO migrations VALUES(7);
          INSERT OR IGNORE INTO migrations VALUES(2);
        """)
        with self.transaction():
            if "retry_policy" not in {r["name"] for r in self.db.execute("PRAGMA table_info(runs)")}:
                self.db.execute("ALTER TABLE runs ADD COLUMN retry_policy TEXT")
        self._migrate_progress()
        self._migrate_learning()
        self.db.executescript('''CREATE TABLE IF NOT EXISTS production_rounds(id TEXT PRIMARY KEY,config TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS production_round_members(job TEXT PRIMARY KEY,round_id TEXT NOT NULL);''')

    def _migrate_learning(self):
        # Separate from V6: existing installations need the new feeds as well as the new tables.
        with self.transaction():
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS feed_delivery AFTER INSERT ON records WHEN NEW.kind='deliveries' BEGIN
                INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                VALUES('delivery',NEW.key,0,'delivery.created',NEW.job,(julianday('now')-2440587.5)*86400,
                  json_object('sha256',NEW.key,'flow_complete',json_extract(NEW.data,'$.flow_complete'))); END""")
            for operation in ['INSERT','UPDATE']:
                self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS feed_learning_{operation.lower()} AFTER {operation} ON records
                    WHEN NEW.kind IN ('learning_reviews','learning_decisions','accepted_learning','visual_inputs') BEGIN
                    INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                    VALUES(NEW.kind,NEW.key,0,NEW.kind || '.changed',NEW.job,(julianday('now')-2440587.5)*86400,
                      json_object('id',NEW.key,'status',json_extract(NEW.data,'$.status'),'hash',json_extract(NEW.data,'$.hash'))); END""")
                self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS feed_model_accounts_{operation.lower()} AFTER {operation} ON model_budget_accounts BEGIN
                    INSERT INTO entity_versions VALUES('model_budget',NEW.scope || '/' || NEW.id,1)
                      ON CONFLICT(kind,id) DO UPDATE SET version=version+1;
                    INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                    SELECT 'model_budget',NEW.scope || '/' || NEW.id,version,'model_budget.changed',
                      CASE WHEN NEW.scope='run' THEN NEW.id ELSE NULL END,(julianday('now')-2440587.5)*86400,
                      json_object('scope',NEW.scope,'id',NEW.id,'kind',NEW.kind,'used',NEW.used,'reserved',NEW.reserved,'limit',NEW.ceiling,'currency',NEW.currency)
                    FROM entity_versions WHERE kind='model_budget' AND id=NEW.scope || '/' || NEW.id; END""")
                self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS feed_model_calls_{operation.lower()} AFTER {operation} ON model_calls BEGIN
                    INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                    VALUES('model_call',NEW.id,0,'model_call.changed',NEW.job,(julianday('now')-2440587.5)*86400,
                      json_object('id',NEW.id,'stage',NEW.stage,'status',NEW.status,'model',NEW.model)); END""")

    def _migrate_progress(self):
        if self.db.execute("SELECT 1 FROM migrations WHERE version=6").fetchone():return
        with self.transaction():
            self.db.execute("""CREATE TABLE IF NOT EXISTS node_runs(job TEXT,node_key TEXT,attempt INTEGER,
                kind TEXT,parent TEXT,status TEXT,started_at REAL,ended_at REAL,elapsed_ms REAL,
                input_hash TEXT,outputs TEXT,error TEXT,reason TEXT,usage TEXT,metadata TEXT,
                PRIMARY KEY(job,node_key,attempt))""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS link_checks(item_id TEXT PRIMARY KEY,status TEXT,
                owner TEXT,token INTEGER DEFAULT 0,lease_until REAL,attempts INTEGER DEFAULT 0,
                created_at REAL,started_at REAL,finished_at REAL,result TEXT)""")
            self.db.execute("CREATE TABLE IF NOT EXISTS entity_versions(kind TEXT,id TEXT,version INTEGER,PRIMARY KEY(kind,id))")
            self.db.execute("""CREATE TABLE IF NOT EXISTS change_events(id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT,entity_id TEXT,version INTEGER,event TEXT,run_id TEXT,created_at REAL,data TEXT)""")
            self.db.execute("CREATE INDEX IF NOT EXISTS change_run ON change_events(run_id,id)")
            self.db.execute("""CREATE TABLE IF NOT EXISTS api_requests(key TEXT PRIMARY KEY,request_hash TEXT,
                status_code INTEGER,response TEXT,created_at REAL)""")
            tables=[("batches","batch","NEW.id","NULL","json_object('id',NEW.id)","1"),
                ("brand_tasks","task","NEW.id","NULL","json_object('id',NEW.id)","1"),
                ("learning_scopes","scope","NEW.id","NULL","json_object('id',NEW.id,'task_id',NEW.task_id)","1"),
                ("runs","run","NEW.id","NEW.id","json_object('id',NEW.id,'task_id',NEW.task_id,'status',NEW.status,'reason',NEW.reason)",
                 "OLD.status IS NOT NEW.status OR OLD.reason IS NOT NEW.reason OR OLD.command IS NOT NEW.command OR OLD.config IS NOT NEW.config OR OLD.priority IS NOT NEW.priority OR OLD.snapshot IS NOT NEW.snapshot"),
                ("batch_items","item","NEW.id","NEW.run_id","json_object('id',NEW.id,'batch_id',NEW.batch_id,'status',NEW.status,'reason',NEW.reason)","1"),
                ("link_checks","link","NEW.item_id","NULL","json_object('item_id',NEW.item_id,'status',NEW.status)","OLD.status IS NOT NEW.status OR OLD.result IS NOT NEW.result"),
                ("node_runs","node","NEW.job || '/' || NEW.node_key","NEW.job","json_object('node_key',NEW.node_key,'attempt',NEW.attempt,'status',NEW.status,'kind',NEW.kind)","1"),
                ("jobs","job","NEW.id","NEW.id","json_object('id',NEW.id,'status',NEW.status,'reason',NEW.reason)","OLD.status IS NOT NEW.status OR OLD.reason IS NOT NEW.reason"),
                ("budget_accounts","budget","NEW.scope || '/' || NEW.id","NULL","json_object('scope',NEW.scope,'id',NEW.id,'kind',NEW.kind,'used',NEW.used,'limit',NEW.ceiling)","OLD.used IS NOT NEW.used OR OLD.ceiling IS NOT NEW.ceiling")]
            for table,kind,ident,run,data,condition in tables:
                for operation in ("INSERT","UPDATE"):
                    when=f"WHEN {condition}" if operation=="UPDATE" else ""
                    self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS feed_{table}_{operation.lower()}
                        AFTER {operation} ON {table} {when} BEGIN
                        INSERT INTO entity_versions VALUES('{kind}',{ident},1)
                          ON CONFLICT(kind,id) DO UPDATE SET version=version+1;
                        INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                          SELECT '{kind}',{ident},version,'{kind}.changed',{run},(julianday('now')-2440587.5)*86400,{data}
                          FROM entity_versions WHERE kind='{kind}' AND id={ident}; END""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS feed_review AFTER UPDATE ON records
                WHEN NEW.kind IN ('reviews','outbox','decisions') BEGIN
                INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                VALUES(NEW.kind,NEW.key,0,NEW.kind || '.changed',NEW.job,(julianday('now')-2440587.5)*86400,
                  json_object('id',NEW.key,'status',json_extract(NEW.data,'$.status'))); END""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS feed_review_created AFTER INSERT ON records
                WHEN NEW.kind IN ('reviews','outbox','decisions') BEGIN
                INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                VALUES(NEW.kind,NEW.key,0,NEW.kind || '.changed',NEW.job,(julianday('now')-2440587.5)*86400,
                  json_object('id',NEW.key,'status',json_extract(NEW.data,'$.status'))); END""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS feed_alias AFTER INSERT ON brand_keys BEGIN
                INSERT INTO entity_versions SELECT 'task',id,1 FROM brand_tasks WHERE brand_id=NEW.brand_id
                  ON CONFLICT(kind,id) DO UPDATE SET version=version+1;
                INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                  SELECT 'task',t.id,v.version,'task.changed',NULL,(julianday('now')-2440587.5)*86400,json_object('id',t.id)
                  FROM brand_tasks t JOIN entity_versions v ON v.kind='task' AND v.id=t.id WHERE t.brand_id=NEW.brand_id; END""")
            for operation,ref in (("INSERT","NEW"),("DELETE","OLD")):
                self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS feed_pause_{operation.lower()} AFTER {operation} ON resource_pauses BEGIN
                    INSERT INTO entity_versions VALUES('resource',{ref}.resource,1) ON CONFLICT(kind,id) DO UPDATE SET version=version+1;
                    INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                      SELECT 'resource',{ref}.resource,version,'resource.changed',NULL,(julianday('now')-2440587.5)*86400,json_object('resource',{ref}.resource)
                      FROM entity_versions WHERE kind='resource' AND id={ref}.resource; END""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS feed_runtime AFTER INSERT ON events BEGIN
                INSERT INTO change_events(kind,entity_id,version,event,run_id,created_at,data)
                  VALUES('runtime',NEW.stage,0,NEW.type,NEW.job,(julianday('now')-2440587.5)*86400,json(NEW.data)); END""")
            self.db.execute("INSERT OR IGNORE INTO migrations VALUES(3)")
            self.db.execute("INSERT OR IGNORE INTO migrations VALUES(4)")
            self.db.execute("INSERT OR IGNORE INTO migrations VALUES(5)")
            self.db.execute("INSERT OR IGNORE INTO migrations VALUES(6)")
            if not self.db.execute("SELECT 1 FROM migrations WHERE version=7").fetchone():
                self.db.execute("""INSERT OR IGNORE INTO collection_holds
                    SELECT 'account:' || json_extract(config,'$.platform_options.account_id'), id FROM runs
                    WHERE status IN ('waiting_input','failed') AND reason IN ('platform_restricted','platform_detail_missing','login',
                        'needs_evidence','platform_timeout','platform_connection','product_unavailable','collection_checkpoint')
                    AND json_extract(config,'$.platform_adapter')=?
                    AND json_extract(config,'$.collect_full_reference_set')=1
                    AND length(json_extract(config,'$.platform_options.account_id'))>0
                    AND COALESCE(json_extract(config,'$.platform_options.source_mode'),'browser')='browser'
                    AND json_extract(config,'$.platform_options.capture_manifest') IS NULL
                    AND NOT EXISTS (SELECT 1 FROM records WHERE job=runs.id AND kind='reference_sets' AND key='complete')
                    ORDER BY created_at,id""",(registry.installed()[registry.LEGACY].spec,))
                self.db.execute("INSERT INTO migrations VALUES(7)")

    @contextmanager
    def transaction(self):
        if self.db.in_transaction:
            self._savepoint+=1
            name=f"nested_{self._savepoint}"
            self.db.execute(f"SAVEPOINT {name}")
            try:
                yield
                self.db.execute(f"RELEASE SAVEPOINT {name}")
            except BaseException:
                self.db.execute(f"ROLLBACK TO SAVEPOINT {name}")
                self.db.execute(f"RELEASE SAVEPOINT {name}")
                raise
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def version(self, kind: str, ident: str):
        row=self.db.execute("SELECT version FROM entity_versions WHERE kind=? AND id=?",(kind,ident)).fetchone()
        return row[0] if row else 0

    def node(self, job: str, key: str, kind: str, inputs=None, **metadata):
        from .progress import NodeSpan
        return NodeSpan(self,job,key,kind,inputs,metadata)

    def check_owner(self):
        if self.guard:
            self.guard()

    def close(self):
        self.db.close()

    def create(self, job: str, config: dict, request: dict):
        managed=request.get("queue_run")==job and self.db.execute("SELECT id FROM runs WHERE id=?",(job,)).fetchone()
        if not managed and self.db.execute("SELECT id FROM jobs WHERE status NOT IN ('completed','cancelled','failed','model_session') AND NOT EXISTS (SELECT 1 FROM runs WHERE runs.id=jobs.id)").fetchone():
            raise AgentError("Finish or cancel the existing single task first")
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)", (job, canonical(config), canonical(request), "created", None))

    def create_model_session(self, job: str, config: dict, request: dict):
        """A background text-classification ledger, independent of the foreground workflow."""
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,'model_session',NULL)",
                            (job, canonical(config), canonical(request)))

    def job(self, job: str) -> dict:
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if not row:
            raise AgentError("Unknown job id")
        result = dict(row)
        for key in ["config", "request"]:
            result[key] = json.loads(result[key])
        return result

    def status(self, job: str, status: str, reason: str | None = None):
        self.check_owner()
        with self.db:
            self.db.execute("UPDATE jobs SET status=?, reason=? WHERE id=?", (status, reason, job))

    def request_cancel(self, job: str):
        with self.db:
            info=self.job(job)
            if info["status"] in {"completed","cancelled","failed"}:
                return
            self.db.execute("INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO NOTHING",
                            (job,"control","cancel",canonical({"requested":True})))
            status="cancelling" if info["status"] in {"running","cancelling"} else "cancelled"
            self.db.execute("UPDATE jobs SET status=?, reason='user_cancelled' WHERE id=?",(status,job))

    def check_cancel(self, job: str):
        self.check_owner()
        if self.get(job,"control","cancel"):
            raise Cancelled("User requested cancellation")

    def put(self, job: str, kind: str, key: str, value):
        self.check_owner()
        with self.db:
            self.db.execute("INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(job,kind,key) DO UPDATE SET data=excluded.data",
                            (job, kind, key, canonical(value)))

    def get(self, job: str, kind: str, key: str, default=None):
        row = self.db.execute("SELECT data FROM records WHERE job=? AND kind=? AND key=?", (job, kind, key)).fetchone()
        return json.loads(row[0]) if row else default

    def records(self, job: str, kind: str) -> list:
        return [json.loads(r[0]) for r in self.db.execute("SELECT data FROM records WHERE job=? AND kind=? ORDER BY key", (job, kind))]

    def event(self, job: str, stage: str, kind: str, data):
        self.check_owner()
        with self.db:
            self.db.execute("INSERT INTO events(job,stage,type,data) VALUES(?,?,?,?)", (job, stage, kind, canonical(data)))

    def events(self, job: str) -> list:
        return [dict(r) for r in self.db.execute("SELECT * FROM events WHERE job=? ORDER BY id", (job,))]

    def queue_budget_scopes(self, job):
        queued = self.db.execute("""SELECT task_id,batch_id,json_extract(snapshot,'$.independent_effect_budget') AS independent
            FROM runs WHERE id=?""", (job,)).fetchone()
        if not queued:return []
        return ([] if queued['independent'] else [('task',queued['task_id'])]) + [('batch',queued['batch_id'])]

    def consume(self, job: str, kind: str, limit: int, stage: str | None=None, stage_limit: int | None=None):
        # A grant is durable BEFORE Node is permitted to make the call.
        with self.transaction():
            self.check_cancel(job)
            row = self.db.execute("SELECT used FROM counters WHERE job=? AND kind=?", (job, kind)).fetchone()
            used = row[0] if row else 0
            if used >= limit:
                raise NeedsInput("budget_exceeded", f"{kind} budget exhausted ({used}/{limit})")
            if kind=='model_requests':
                ceiling=self.get(job,'learning_forecast_work','current',{}).get('request_ceiling')
                if ceiling is not None and used>=ceiling:
                    raise NeedsInput('stage_forecast_exceeded','本轮模型调用已达到冻结计划的预估上限')
            scopes=self.queue_budget_scopes(job)
            for scope,ident in scopes:
                budget=self.db.execute("SELECT ceiling,used FROM budget_accounts WHERE scope=? AND id=? AND kind=?",(scope,ident,kind)).fetchone()
                if not budget or budget["used"]>=budget["ceiling"]:
                    raise NeedsInput("budget_exceeded",f"{scope} {ident} {kind} budget exhausted")
            if stage is not None:
                stage_key=f"stage:{stage}:{kind}"
                prior=self.db.execute("SELECT used FROM counters WHERE job=? AND kind=?",(job,stage_key)).fetchone()
                stage_used=prior[0] if prior else 0
                if stage_used >= stage_limit:
                    raise NeedsInput("budget_exceeded", f"Stage {stage} {kind} budget exhausted")
                self.db.execute("INSERT INTO counters VALUES(?,?,?) ON CONFLICT(job,kind) DO UPDATE SET used=excluded.used",
                                (job,stage_key,stage_used+1))
            self.db.execute("INSERT INTO counters VALUES(?,?,?) ON CONFLICT(job,kind) DO UPDATE SET used=excluded.used", (job, kind, used + 1))
            for scope,ident in scopes:
                self.db.execute("UPDATE budget_accounts SET used=used+1 WHERE scope=? AND id=? AND kind=?",(scope,ident,kind))

    def counters(self, job: str) -> dict:
        return {r[0]: r[1] for r in self.db.execute("SELECT kind,used FROM counters WHERE job=? AND kind NOT LIKE 'stage:%'", (job,))}

    def cached_stage(self, job: str, key: str, input_hash: str):
        row = self.db.execute("SELECT * FROM stages WHERE job=? AND key=?", (job, key)).fetchone()
        if row and row["input_hash"] != input_hash:
            raise AgentError("Stage id reused with different inputs")
        return json.loads(row["result"]) if row and row["status"] == "succeeded" else None

    def stage_started(self, job: str, key: str, input_hash: str, task: str):
        self.check_owner()
        with self.db:
            self.db.execute("INSERT INTO stages VALUES(?,?,?,?,?,NULL) ON CONFLICT(job,key) DO UPDATE SET status='running'",
                            (job, key, input_hash, task, "running"))

    def stage_done(self, job: str, key: str, result: dict):
        self.check_owner()
        with self.db:
            self.db.execute("UPDATE stages SET status='succeeded', result=? WHERE job=? AND key=?", (canonical(result), job, key))

    def commit_round(self, job: str, index: int, product: str, record: dict):
        self.check_owner()
        with self.db:
            prior = self.db.execute("SELECT data FROM rounds WHERE job=? AND idx=?", (job, index)).fetchone()
            if prior:
                if prior[0] != canonical(record):
                    raise AgentError("Committed round cannot change on replay")
                return
            self.db.execute("INSERT INTO rounds VALUES(?,?,?,?)", (job, index, product, canonical(record)))

    def rounds(self, job: str) -> list:
        return [json.loads(r[0]) for r in self.db.execute("SELECT data FROM rounds WHERE job=? ORDER BY idx", (job,))]
