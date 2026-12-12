"""Shift-handover review packs for the pool information desk.

The morning shift leaves sixty check records on twelve inquiries (forty
bookable, twenty waiting for supplementary material).  After the same operator
renews their credential with the original scope, channel and sponsor, the
legacy handover aggregate can read zero checks on the new audience epoch while
the underlying inquiries stay bookable.  This module adds the corrective
artifact: a fixed six-slot review pack with an immutable draft snapshot, a
next-shift preparation record, and a leader signature taken against the
current state with a persisted decision basis.

Invariants enforced here:

* Every pack has exactly ``QUOTA`` (six) distinct check slots and reports the
  covered inquiry count, the number of bookable -> pending transitions since
  its draft, and the current pending count.
* Draft items, judgments and dates are frozen at draft time and stay readable
  afterwards; later correction publications move live check state only.
* Signing recomputes dispositions from the current state.  Pending slots are
  never reported as actionable, and the signing basis records why the draft
  time does not override the signing time.
* Preparation records started by the next shift are never deleted by signing;
  the signed response tells the leader which duty officers must keep preparing.
* A reader whose current audience profile lost a limited scope sees all six
  draft skeletons with frozen judgments/dates and counts that exclude limited
  content; signed packs and the current roster redact limited original text and
  metrics.
* Retry registrations are append-only events bound to an existing check and
  never add a counted check, so pack and roster counts stay stable.
* A pack dominated by another pack on (covered inquiries, newly pending) with
  at least one strict improvement cannot be accepted (signed).
"""
from dataclasses import dataclass
import copy
import json
from datetime import datetime, timezone

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import audiences, releases

QUOTA = 6
BOOKABLE = "bookable"  # 可约
PENDING = "pending"   # 待补
STATUSES = (BOOKABLE, PENDING)

DRAFT = "draft"
PREPARING = "preparing"
SIGNING = "signing"
SIGNED = "signed"
PACK_STATUSES = (DRAFT, PREPARING, SIGNING, SIGNED)

BASE_SCOPE = "handover-review"
LIMITED_SCOPE = "handover-limited"
DEFAULT_CHANNEL = "pool-desk"
DEFAULT_SCOPE = "pool-access-check"
DEFAULT_SPONSOR = "willow-org"

PREP_STATUSES = ("started", "preparing", "materials_ready", "completed", "stopped")
PREP_LABELS = {
    "started": "已按草稿开始备料",
    "preparing": "备料中",
    "materials_ready": "备料齐备",
    "completed": "备料完成",
    "stopped": "停止备料",
}


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def opt_text(value, maximum=280, default=""):
    """Validate optional free text while allowing an absent/empty value."""
    if value is None or value == "":
        return default
    return releases.text(value, maximum)


def pack_ref(data):
    """Resolve a pack id under the canonical ``pack`` key or common aliases."""
    value = data.get("pack") or data.get("pack_id") or data.get("package")
    if value is None:
        raise ValueError("Missing field: pack")
    return releases.key(value)


def check_ref(data):
    value = data.get("check") or data.get("check_id")
    if value is None:
        raise ValueError("Missing field: check")
    return releases.key(value)


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS handover_inquiries (
        shelf TEXT NOT NULL,
        id TEXT NOT NULL,
        title TEXT NOT NULL,
        requester TEXT NOT NULL DEFAULT '',
        channel TEXT NOT NULL DEFAULT 'pool-desk',
        scope TEXT NOT NULL DEFAULT 'pool-access-check',
        sponsor TEXT NOT NULL DEFAULT 'none',
        day INTEGER NOT NULL DEFAULT 0,
        date TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS handover_checks (
        shelf TEXT NOT NULL,
        id TEXT NOT NULL,
        inquiry TEXT NOT NULL,
        seq INTEGER NOT NULL,
        checker TEXT NOT NULL,
        channel TEXT NOT NULL,
        scope TEXT NOT NULL,
        sponsor TEXT NOT NULL DEFAULT 'none',
        registered_status TEXT NOT NULL CHECK(registered_status IN ('bookable','pending')),
        status TEXT NOT NULL CHECK(status IN ('bookable','pending')),
        judgment TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL DEFAULT '',
        day INTEGER NOT NULL DEFAULT 0,
        date TEXT NOT NULL DEFAULT '',
        access_scope TEXT,
        retry_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,id),
        UNIQUE(shelf,inquiry,seq)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS handover_check_retries (
        shelf TEXT NOT NULL,
        check_id TEXT NOT NULL,
        retry_id TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,check_id,retry_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS handover_legacy_records (
        shelf TEXT NOT NULL,
        id TEXT NOT NULL,
        shift TEXT NOT NULL,
        actor TEXT NOT NULL,
        epoch INTEGER NOT NULL DEFAULT 0,
        recorded_checks INTEGER NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS handover_corrections (
        shelf TEXT NOT NULL,
        id TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        day INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS handover_transitions (
        shelf TEXT NOT NULL,
        id TEXT NOT NULL,
        correction TEXT NOT NULL,
        check_id TEXT NOT NULL,
        inquiry TEXT NOT NULL,
        from_status TEXT NOT NULL,
        to_status TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS review_packs (
        shelf TEXT NOT NULL,
        id TEXT NOT NULL,
        shift TEXT NOT NULL DEFAULT 'morning',
        day INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL CHECK(status IN ('draft','preparing','signing','signed')),
        quota INTEGER NOT NULL DEFAULT 6,
        selection_digest TEXT NOT NULL,
        draft_actor TEXT NOT NULL DEFAULT '',
        drafted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        draft_clock INTEGER NOT NULL DEFAULT 0,
        draft_metrics TEXT NOT NULL DEFAULT '{}',
        reviewed_by TEXT,
        reviewed_at TEXT,
        prep_started_at TEXT,
        signing_started_at TEXT,
        sign_actor TEXT,
        signed_at TEXT,
        sign_clock INTEGER,
        sign_metrics TEXT,
        sign_basis TEXT,
        sign_snapshot TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS review_pack_items (
        shelf TEXT NOT NULL,
        pack TEXT NOT NULL,
        slot INTEGER NOT NULL,
        check_id TEXT NOT NULL,
        inquiry TEXT NOT NULL,
        draft_status TEXT NOT NULL,
        draft_judgment TEXT NOT NULL DEFAULT '',
        draft_date TEXT NOT NULL DEFAULT '',
        draft_day INTEGER NOT NULL DEFAULT 0,
        draft_text TEXT NOT NULL DEFAULT '',
        access_scope TEXT,
        PRIMARY KEY(shelf,pack,slot),
        UNIQUE(shelf,pack,check_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS review_pack_prep (
        shelf TEXT NOT NULL,
        pack TEXT NOT NULL,
        check_id TEXT NOT NULL,
        duty_actor TEXT NOT NULL,
        status TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(shelf,pack,check_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS review_pack_prep_events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        shelf TEXT NOT NULL,
        pack TEXT NOT NULL,
        check_id TEXT NOT NULL,
        duty_actor TEXT NOT NULL,
        status TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_hc_inquiry ON handover_checks(shelf,inquiry)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_hc_status ON handover_checks(shelf,status)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_ht_check ON handover_transitions(shelf,check_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_rpi_pack ON review_pack_items(shelf,pack)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_rpp_pack ON review_pack_prep(shelf,pack)")


# ---------------------------------------------------------------------------
# Reader-bound projection
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Viewer:
    actor: str | None
    epoch: int | None
    role: str | None
    scopes: frozenset[str]
    channels: frozenset[str]
    trusted: bool = False
    present: bool = True
    usable: bool = True

    def permits(self, scope):
        return self.trusted or not scope or scope in self.scopes


def _viewer(db, shelf, data, write=False):
    """Resolve the current audience profile used for channel and scope checks."""
    actor = data.get("actor")
    channel = data.get("channel")
    if not actor:
        # The operator endpoint is trusted at the edge; no actor means a
        # full-fidelity internal projection (used by seed/load tooling).
        return Viewer(None, None, None, frozenset(), frozenset(), trusted=True)
    actor = releases.key(actor)
    if channel is not None:
        channel = releases.key(channel)
    row = audiences._latest(db, shelf["id"], actor)
    if row is None:
        if write:
            raise ServiceError(403, "profile_unavailable",
                               "The operator has no current audience profile")
        # Reads stay available but every scoped item is treated as limited.
        return Viewer(actor, None, None, frozenset(), frozenset(), present=False)
    profile = dict(row)
    channels = frozenset(json.loads(profile["channels"]))
    scopes = frozenset(json.loads(profile["scopes"]))
    usable = not profile["revoked"] and profile["expires"] > shelf["clock"]
    if channel is not None and channel not in channels:
        raise ServiceError(403, "channel_denied",
                           "Current audience profile cannot use that channel")
    if not usable:
        raise ServiceError(403, "profile_unavailable",
                           "The reader has no current audience profile")
    return Viewer(actor, profile["epoch"], profile["role"], scopes, channels)


def _limited(item, viewer):
    scope = item.get("access_scope")
    return bool(scope) and not viewer.permits(scope)


# ---------------------------------------------------------------------------
# Metrics and dominance
# ---------------------------------------------------------------------------

def _metrics(items, at="current"):
    """Pack metrics over canonical item dicts.

    ``at='draft'`` reports the frozen draft stock (new transitions are zero by
    definition); ``at='current'`` recomputes live stock and transitions since
    the draft baseline.
    """
    if at == "draft":
        stock_key = "draft_status"
        pending = sum(1 for i in items if i.get(stock_key) == PENDING)
        new_pending = 0
    else:
        def live_status(i):
            return i.get("current_status") or i.get("draft_status") or BOOKABLE
        pending = sum(1 for i in items if live_status(i) == PENDING)
        new_pending = sum(
            1 for i in items
            if i.get("draft_status") == BOOKABLE and live_status(i) == PENDING
        )
    inquiries = {i["inquiry"] for i in items}
    return {
        "quota": QUOTA,
        "slot_count": len(items),
        "covered_inquiry_count": len(inquiries),
        "draft_pending_count": sum(1 for i in items if i.get("draft_status") == PENDING),
        "new_pending_count": new_pending,
        "current_pending_count": pending,
        "current_bookable_count": len(items) - pending,
    }


def _headline(metrics):
    return {
        "covered_inquiry_count": metrics["covered_inquiry_count"],
        "new_pending_count": metrics["new_pending_count"],
        "current_pending_count": metrics["current_pending_count"],
    }


def dominates(strong, weak):
    """Pareto rule from the handover specification.

    ``strong`` dominates ``weak`` when it covers at least as many inquiries
    and has at least as many newly-pending items, with one dimension strictly
    larger.  Equal pairs are tied, not dominating.
    """
    return (
        strong["covered_inquiry_count"] >= weak["covered_inquiry_count"]
        and strong["new_pending_count"] >= weak["new_pending_count"]
        and (
            strong["covered_inquiry_count"] > weak["covered_inquiry_count"]
            or strong["new_pending_count"] > weak["new_pending_count"]
        )
    )


def _canonical_items(db, shelf_id, pack_id):
    rows = db.execute("""
        SELECT pi.slot, pi.check_id, pi.inquiry, pi.draft_status,
               pi.draft_judgment, pi.draft_date, pi.draft_day, pi.draft_text,
               pi.access_scope AS snapshot_scope,
               h.status AS current_status, h.text AS current_text,
               h.access_scope AS check_scope
        FROM review_pack_items pi
        LEFT JOIN handover_checks h
               ON h.shelf = pi.shelf AND h.id = pi.check_id
        WHERE pi.shelf = ? AND pi.pack = ?
        ORDER BY pi.slot
    """, (shelf_id, pack_id)).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["access_scope"] = item.get("check_scope") or item.get("snapshot_scope")
        items.append(item)
    return items


def _shift_counts(db, shelf_id):
    row = db.execute(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS pending, "
        "SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS bookable "
        "FROM handover_checks WHERE shelf=?",
        (PENDING, BOOKABLE, shelf_id),
    ).fetchone()
    return {"total": row["total"], "pending": row["pending"] or 0,
            "bookable": row["bookable"] or 0}


def _prep_rows(db, shelf_id, pack_id):
    rows = db.execute("""
        SELECT check_id, duty_actor, status, note, created_at, updated_at
        FROM review_pack_prep WHERE shelf=? AND pack=? ORDER BY updated_at, check_id
    """, (shelf_id, pack_id)).fetchall()
    result = []
    for row in rows:
        entry = dict(row)
        entry["status_label"] = PREP_LABELS.get(entry["status"], entry["status"])
        result.append(entry)
    return result


def _guidance(items, prep_rows, pack_row):
    prep_by_check = {row["check_id"]: row for row in prep_rows}
    guidance = []
    for item in items:
        current = item.get("current_status") or item["draft_status"]
        prep = prep_by_check.get(item["check_id"])
        duty_actor = (prep["duty_actor"] if prep else pack_row["reviewed_by"]) or None
        needs_material = current == PENDING
        guidance.append({
            "slot": item["slot"],
            "check": item["check_id"],
            "check_id": item["check_id"],
            "inquiry": item["inquiry"],
            "duty_actor": duty_actor,
            "draft_status": item["draft_status"],
            "current_status": current,
            "actionable": current == BOOKABLE,
            "prep_status": prep["status"] if prep else ("acknowledged" if pack_row["reviewed_by"] else None),
            "prep_status_label": PREP_LABELS.get(prep["status"]) if prep else None,
            "prep_recorded": prep is not None,
            "continue_preparing": needs_material,
            "recommended_action": "continue-supplement-materials" if needs_material else "finish-and-standby",
            "reason": (
                "更正材料发布后该核对已从可约转为待补，值班员需继续补齐材料后才能办"
                if needs_material else
                "签署时点该核对仍为可约，按草稿启动的备料可以收尾或待命"
            ),
        })
    officers = {}
    for entry in guidance:
        officer = entry["duty_actor"] or "unassigned"
        bucket = officers.setdefault(officer, {
            "duty_actor": entry["duty_actor"], "continue_count": 0,
            "finish_count": 0, "checks": []})
        bucket["checks"].append(entry["check"])
        if entry["continue_preparing"]:
            bucket["continue_count"] += 1
        else:
            bucket["finish_count"] += 1
    return guidance, list(officers.values())


# ---------------------------------------------------------------------------
# Canonical shift seed (12 inquiries x 5 checks = 60)
# ---------------------------------------------------------------------------

ANCHOR_ITEMS = [f"C-Q{i:02d}-1" for i in range(1, QUOTA + 1)]
LIMITED_ITEMS = ["C-Q01-1", "C-Q02-1"]
CANONICAL_CORRECTIONS = [
    ("CORR-1", ["C-Q01-1"]),
    ("CORR-2", ["C-Q02-1"]),
    ("CORR-3", ["C-Q03-1", "C-Q04-1"]),
    ("CORR-4", ["C-Q05-1"]),
]


def _ensure_profile(db, shelf_id, actor, expected_epoch, role, scopes, channels,
                    expires, sponsor):
    existing = audiences._latest(db, shelf_id, actor)
    if existing is not None:
        return {"actor": actor, "epoch": existing["epoch"], "changed": False, "ensured": True}
    return audiences.grant(db, {
        "shelf": shelf_id, "actor": actor, "expected_epoch": expected_epoch,
        "role": role, "scopes": scopes, "channels": channels,
        "expires": expires, "sponsor": sponsor,
    })


def seed_shift(db, data):
    """Create the documented morning world idempotently.

    The world is the exact acceptance fixture: twelve inquiries, five checks
    each (sixty total; forty bookable and twenty pending), the same operator
    renewed on the unchanged scope/channel/sponsor (epoch 1 -> 2), and the
    legacy handover record that reads zero checks on the new epoch.
    """
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    shelf_id = releases.key(data.get("shelf", "willow-desk"))
    shelf = releases.create(db, {"shelf": shelf_id,
                                "clock": releases.integer(data.get("clock", 120), 0, 10**9)})
    clock = shelf["clock"]
    day = releases.integer(data.get("day", 121), 0, 10**9)
    date = releases.text(data.get("date", "2026-12-12"), 20)
    already_seeded = db.execute(
        "SELECT COUNT(*) c FROM handover_checks WHERE shelf=?", (shelf_id,)).fetchone()["c"] == 60

    desk_scopes = [BASE_SCOPE, LIMITED_SCOPE, "published"]
    desk_channels = [DEFAULT_CHANNEL, "handover-desk"]
    _ensure_profile(db, shelf_id, "morning-clerk", 0, "editor",
                    desk_scopes, desk_channels, max(clock + 80, 200), DEFAULT_SPONSOR)
    # Renewal with the identical original scope/channel/sponsor but a later
    # expiry: audiences records a new epoch.  The legacy handover aggregate is
    # epoch-scoped and therefore shows zero checks afterwards.
    morning = audiences._latest(db, shelf_id, "morning-clerk")
    if morning["epoch"] < 2:
        # audiences.grant's expected_epoch is the current latest epoch; the new
        # profile is stored as epoch + 1 (here 2) with the same triple.
        audiences.grant(db, {
            "shelf": shelf_id, "actor": "morning-clerk", "expected_epoch": morning["epoch"],
            "role": "editor", "scopes": desk_scopes, "channels": desk_channels,
            "expires": max(clock + 120, 240), "sponsor": DEFAULT_SPONSOR,
        })
    _ensure_profile(db, shelf_id, "next-clerk", 0, "editor",
                   desk_scopes, desk_channels, max(clock + 120, 240), DEFAULT_SPONSOR)
    _ensure_profile(db, shelf_id, "shift-leader", 0, "coordinator",
                    desk_scopes + ["handover-sign"], desk_channels,
                    max(clock + 120, 240), DEFAULT_SPONSOR)
    _ensure_profile(db, shelf_id, "load-duty", 0, "editor",
                   desk_scopes, [DEFAULT_CHANNEL], max(clock + 100000, 100000),
                   DEFAULT_SPONSOR)

    reasons = [
        "协助团体许可复印件未归档",
        "保养校验单日期与访问窗口待复核",
        "主办方续证授权函待补充",
        "升降椅巡检签名页缺失",
        "团体名单与许可人数不一致",
    ]
    for i in range(1, 13):
        inquiry = f"Q-{i:02d}"
        db.execute(
            "INSERT OR IGNORE INTO handover_inquiries"
            "(shelf,id,title,requester,channel,scope,sponsor,day,date) VALUES(?,?,?,?,?,?,?,?,?)",
            (shelf_id, inquiry, f"问询{i:02d}：教学池无障碍升降椅资料核对",
             f"community-group-{i:02d}", DEFAULT_CHANNEL, DEFAULT_SCOPE,
             DEFAULT_SPONSOR, day, date),
        )
        for k in range(1, 6):
            check_id = f"C-Q{i:02d}-{k}"
            # Deterministic 20 pending / 40 bookable layout:
            # every fifth check (12) plus the third check of Q-01..Q-08 (8).
            pending = k == 5 or (k == 3 and i <= 8)
            status = PENDING if pending else BOOKABLE
            if check_id in LIMITED_ITEMS:
                text = (f"【限阅原文】{inquiry} 团体负责人联系方式与主办方授权函核对摘录"
                        f"（{date} 早班第{k}次核对），仅限当班复核与班长签署调阅。")
                judgment = "可约：限阅材料核对通过，当前具备预约条件"
                access_scope = LIMITED_SCOPE
            elif pending:
                reason = reasons[(i + k) % len(reasons)]
                text = f"核对 {inquiry} 第{k}次：{reason}，证据链不完整，暂不可办。"
                judgment = f"待补：{reason}"
                access_scope = None
            else:
                text = (f"核对 {inquiry} 第{k}次：保养核验与协助许可时窗重合，"
                        f"{date} 结果可约，引用编号已留存。")
                judgment = "可约：核对通过，当前具备预约条件"
                access_scope = None
            db.execute(
                "INSERT OR IGNORE INTO handover_checks"
                "(shelf,id,inquiry,seq,checker,channel,scope,sponsor,"
                "registered_status,status,judgment,text,day,date,access_scope) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (shelf_id, check_id, inquiry, k, "morning-clerk", DEFAULT_CHANNEL,
                 DEFAULT_SCOPE, DEFAULT_SPONSOR, status, status, judgment, text,
                 day, date, access_scope),
            )

    db.execute(
        "INSERT OR IGNORE INTO handover_legacy_records"
        "(shelf,id,shift,actor,epoch,recorded_checks,note) VALUES(?,?,?,?,?,?,?)",
        (shelf_id, "HO-MORNING-20261212", "morning", "morning-clerk", 2, 0,
         "同一人按原范围、渠道和主办方续证（epoch 1→2）后，交班汇总按新纪元"
         "读取显示0次核对；12份问询上的60次核对仍在，当前问题仍可约。"),
    )

    counts = _shift_counts(db, shelf_id)
    inquiry_count = db.execute(
        "SELECT COUNT(*) c FROM handover_inquiries WHERE shelf=?", (shelf_id,)).fetchone()["c"]
    record = db.execute(
        "SELECT recorded_checks, epoch FROM handover_legacy_records "
        "WHERE shelf=? AND id='HO-MORNING-20261212'", (shelf_id,)).fetchone()
    return {
        "seeded": True,
        "replayed": already_seeded,
        "shelf": shelf_id,
        "day": day,
        "date": date,
        "clock": clock,
        "inquiry_count": inquiry_count,
        "check_count": counts["total"],
        "bookable_count": counts["bookable"],
        "pending_count": counts["pending"],
        "actors": {"morning": "morning-clerk", "next": "next-clerk",
                   "leader": "shift-leader", "load": "load-duty"},
        "channel": DEFAULT_CHANNEL,
        "scope": DEFAULT_SCOPE,
        "sponsor": DEFAULT_SPONSOR,
        "p1_pack": "P1",
        "p1_items": ANCHOR_ITEMS,
        "limited_checks": LIMITED_ITEMS,
        "canonical_corrections": [
            {"correction": cid, "targets": targets} for cid, targets in CANONICAL_CORRECTIONS
        ],
        "legacy_record": {"id": "HO-MORNING-20261212",
                          "recorded_checks": record["recorded_checks"],
                          "epoch": record["epoch"]},
    }


# ---------------------------------------------------------------------------
# Inquiry / check registration and retry dedup
# ---------------------------------------------------------------------------

def register_inquiry(db, data):
    releases.fields(data, ("shelf", "inquiry"),
                   ("title", "requester", "channel", "scope", "sponsor", "day", "date", "actor"))
    shelf = releases.head(db, data["shelf"])
    inquiry = releases.key(data["inquiry"])
    title = releases.text(data.get("title", f"问询 {inquiry}"), 120)
    channel = releases.key(data.get("channel", DEFAULT_CHANNEL))
    scope = releases.key(data.get("scope", DEFAULT_SCOPE))
    sponsor = releases.key(data.get("sponsor", DEFAULT_SPONSOR))
    day = releases.integer(data.get("day", shelf["clock"]), 0, 10**9)
    date = opt_text(data.get("date"), 20)
    created = db.execute(
        "INSERT OR IGNORE INTO handover_inquiries"
        "(shelf,id,title,requester,channel,scope,sponsor,day,date) VALUES(?,?,?,?,?,?,?,?,?)",
        (shelf["id"], inquiry, title, opt_text(data.get("requester"), 120),
         channel, scope, sponsor, day, opt_text(data.get("date"), 20)),
    ).rowcount
    return {"shelf": shelf["id"], "inquiry": inquiry, "created": bool(created)}


def record_check(db, data):
    releases.fields(data, ("shelf", "inquiry", "check", "seq", "actor", "channel",
                           "scope", "status"),
                    ("sponsor", "text", "judgment", "day", "date", "access_scope"))
    shelf = releases.head(db, data["shelf"])
    inquiry = releases.key(data["inquiry"])
    check_id = releases.key(data["check"])
    seq = releases.integer(data["seq"], 1, 99)
    status = data["status"]
    if status not in STATUSES:
        raise ValueError("status must be bookable or pending")
    if data.get("access_scope") is not None:
        access_scope = releases.key(data["access_scope"])
    else:
        access_scope = None
    inquiry_row = db.execute(
        "SELECT id FROM handover_inquiries WHERE shelf=? AND id=?",
        (shelf["id"], inquiry)).fetchone()
    if inquiry_row is None:
        raise ServiceError(404, "inquiry_unknown", "The inquiry has not been registered")
    prior = db.execute("SELECT * FROM handover_checks WHERE shelf=? AND id=?",
                       (shelf["id"], check_id)).fetchone()
    if prior is not None:
        if (prior["inquiry"], prior["seq"], prior["registered_status"]) != (inquiry, seq, status):
            raise ServiceError(409, "check_conflict",
                               "Check identifier already belongs to another registration")
        return {"shelf": shelf["id"], "check": check_id, "inquiry": inquiry,
                "seq": seq, "status": prior["status"], "replayed": True}
    if db.execute("SELECT 1 FROM handover_checks WHERE shelf=? AND inquiry=? AND seq=?",
                  (shelf["id"], inquiry, seq)).fetchone():
        raise ServiceError(409, "check_seq_conflict", "That inquiry already has this check sequence")
    judgment = data.get("judgment")
    if judgment is None:
        judgment = ("可约：核对通过，当前具备预约条件" if status == BOOKABLE
                    else "待补：材料不全，需补充后复核")
    else:
        judgment = releases.text(judgment, 280)
    db.execute(
        "INSERT INTO handover_checks"
        "(shelf,id,inquiry,seq,checker,channel,scope,sponsor,registered_status,status,"
        "judgment,text,day,date,access_scope) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (shelf["id"], check_id, inquiry, seq, releases.key(data["actor"]),
         releases.key(data["channel"]), releases.key(data["scope"]),
         releases.key(data.get("sponsor", "none")), status, status,
         judgment, opt_text(data.get("text"), 2000),
         releases.integer(data.get("day", shelf["clock"]), 0, 10**9),
         opt_text(data.get("date"), 20), access_scope),
    )
    return {"shelf": shelf["id"], "check": check_id, "inquiry": inquiry, "seq": seq,
            "status": status, "registered_status": status, "access_scope": access_scope,
            "replayed": False}


def register_retry(db, data):
    """Log a retry registration for an existing check without counting a new check."""
    releases.fields(data, ("shelf", "retry"),
                    ("check", "check_id", "actor", "channel", "note"))
    shelf = releases.head(db, data["shelf"])
    check_id = check_ref(data)
    retry_id = releases.key(data["retry"])
    check = db.execute("SELECT * FROM handover_checks WHERE shelf=? AND id=?",
                       (shelf["id"], check_id)).fetchone()
    if check is None:
        raise ServiceError(404, "check_unknown", "The check being retried is unavailable")
    inserted = db.execute(
        "INSERT OR IGNORE INTO handover_check_retries(shelf,check_id,retry_id,actor,note) "
        "VALUES(?,?,?,?,?)",
        (shelf["id"], check_id, retry_id, releases.key(data.get("actor", "retry-operator")),
         opt_text(data.get("note"), 280, "重试登记")),
    ).rowcount
    if inserted:
        db.execute("UPDATE handover_checks SET retry_count=retry_count+1, updated_at=? "
                   "WHERE shelf=? AND id=?", (now(), shelf["id"], check_id))
    total = db.execute("SELECT COUNT(*) c FROM handover_checks WHERE shelf=?",
                       (shelf["id"],)).fetchone()["c"]
    retry_total = db.execute(
        "SELECT COUNT(*) c FROM handover_check_retries WHERE shelf=? AND check_id=?",
        (shelf["id"], check_id)).fetchone()["c"]
    return {"shelf": shelf["id"], "check": check_id, "retry": retry_id,
            "registered": bool(inserted), "retry_count": retry_total,
            "check_count": total,
            "counted_checks_unchanged": True}


def register_legacy_record(db, data):
    releases.fields(data, ("shelf", "record", "shift", "actor", "epoch", "recorded_checks"),
                   ("note",))
    shelf = releases.head(db, data["shelf"])
    record_id = releases.key(data["record"])
    recorded = releases.integer(data["recorded_checks"], 0, 10**6)
    db.execute(
        "INSERT OR IGNORE INTO handover_legacy_records(shelf,id,shift,actor,epoch,"
        "recorded_checks,note) VALUES(?,?,?,?,?,?,?)",
        (shelf["id"], record_id, releases.key(data["shift"]), releases.key(data["actor"]),
         releases.integer(data["epoch"], 0, 10**9), recorded,
         opt_text(data.get("note"), 500)),
    )
    return {"shelf": shelf["id"], "record": record_id, "recorded_checks": recorded}


def reconcile(db, data):
    releases.fields(data, ("shelf",), ("actor",))
    shelf = releases.head(db, data["shelf"])
    groups = [dict(row) for row in db.execute("""
        SELECT checker AS actor, channel, scope, sponsor, COUNT(*) AS check_count,
               COUNT(DISTINCT inquiry) AS inquiry_count
        FROM handover_checks WHERE shelf=?
        GROUP BY checker, channel, scope, sponsor ORDER BY checker, channel, scope
    """, (shelf["id"],)).fetchall()]
    records = []
    recorded_total = 0
    for row in db.execute(
            "SELECT * FROM handover_legacy_records WHERE shelf=? ORDER BY created_at,id",
            (shelf["id"],)).fetchall():
        record = dict(row)
        epochs = [r["epoch"] for r in db.execute(
            "SELECT epoch FROM reader_profiles WHERE shelf=? AND actor=? ORDER BY epoch",
            (shelf["id"], record["actor"])).fetchall()]
        recorded_total += record["recorded_checks"]
        records.append({
            "record": record["id"], "shift": record["shift"], "actor": record["actor"],
            "epoch": record["epoch"], "recorded_checks": record["recorded_checks"],
            "profile_epochs": epochs, "note": record["note"],
        })
    actual = sum(g["check_count"] for g in groups)
    inquiries = db.execute(
        "SELECT COUNT(DISTINCT inquiry) c FROM handover_checks WHERE shelf=?",
        (shelf["id"],)).fetchone()["c"]
    return {
        "shelf": shelf["id"],
        "actual_check_count": actual,
        "distinct_inquiry_count": inquiries,
        "identity_groups": groups,
        "handover_records": records,
        "recorded_check_count": recorded_total,
        "discrepancy": actual - recorded_total,
        "renewal_anomaly": any(r["recorded_checks"] == 0 for r in records) and actual > 0,
    }


# ---------------------------------------------------------------------------
# Draft packs
# ---------------------------------------------------------------------------

def _normalize_items(raw):
    if not isinstance(raw, list) or not raw:
        raise ValueError("Provide the six check slots as a list")
    ids = []
    for entry in raw:
        if isinstance(entry, str):
            check_id = entry
        elif isinstance(entry, dict):
            check_id = entry.get("check") or entry.get("check_id")
        else:
            raise ValueError("Each pack slot must be a check identifier")
        ids.append(releases.key(check_id))
    return ids


def draft_pack(db, data):
    releases.fields(data, ("shelf",),
                    ("pack", "pack_id", "package", "items", "checks", "slots",
                     "actor", "channel", "shift", "day"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data, write=True)
    pack_id = pack_ref(data)
    raw_items = data.get("items")
    if raw_items is None:
        raw_items = data.get("checks", data.get("slots"))
    item_ids = _normalize_items(raw_items)
    if len(item_ids) != QUOTA:
        raise ServiceError(422, "pack_quota",
                           f"A review pack keeps exactly {QUOTA} check slots; got {len(item_ids)}")
    if len(set(item_ids)) != len(item_ids):
        raise ServiceError(422, "duplicate_pack_item", "A pack cannot list the same check twice")
    shift = releases.key(data.get("shift", "morning"))
    day = releases.integer(data.get("day", shelf["clock"]), 0, 10**9)
    selection_digest = payload_hash({"pack": pack_id, "items": item_ids})

    existing = db.execute("SELECT * FROM review_packs WHERE shelf=? AND id=?",
                          (shelf["id"], pack_id)).fetchone()
    if existing is not None:
        if existing["selection_digest"] != selection_digest:
            raise ServiceError(409, "pack_conflict",
                               "Pack number already has an immutable draft with another selection")
        return _draft_response(db, shelf, dict(existing), viewer, replay=True)

    snapshots = []
    for slot, check_id in enumerate(item_ids, 1):
        check = db.execute("SELECT * FROM handover_checks WHERE shelf=? AND id=?",
                           (shelf["id"], check_id)).fetchone()
        if check is None:
            raise ServiceError(404, "check_unknown",
                               f"Pack slot {slot} references unknown check {check_id}")
        snapshots.append((slot, dict(check)))

    metrics = _metrics([{
        "inquiry": c["inquiry"], "draft_status": c["status"],
        "access_scope": c["access_scope"],
    } for _, c in snapshots], "draft")
    db.execute(
        "INSERT INTO review_packs"
        "(shelf,id,shift,day,status,quota,selection_digest,draft_actor,drafted_at,"
        "draft_clock,draft_metrics) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (shelf["id"], pack_id, shift, day, DRAFT, QUOTA, selection_digest,
         viewer.actor or data.get("actor") or "trusted-operator", now(),
         shelf["clock"], encode(metrics)),
    )
    for slot, check in snapshots:
        db.execute(
            "INSERT INTO review_pack_items"
            "(shelf,pack,slot,check_id,inquiry,draft_status,draft_judgment,draft_date,"
            "draft_day,draft_text,access_scope) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (shelf["id"], pack_id, slot, check["id"], check["inquiry"], check["status"],
             check["judgment"], check["date"], check["day"], check["text"],
             check["access_scope"]),
        )
    row = db.execute("SELECT * FROM review_packs WHERE shelf=? AND id=?",
                     (shelf["id"], pack_id)).fetchone()
    return _draft_response(db, shelf, dict(row), viewer, replay=False)


def _prep_for_response(db, shelf_id, pack_id, viewer, items=None):
    rows = _prep_rows(db, shelf_id, pack_id)
    if viewer.trusted:
        return rows
    if items is None:
        items = _canonical_items(db, shelf_id, pack_id)
    visible_checks = {
        r["check_id"] for r in items if not _limited(r, viewer)
    }
    return [r for r in rows if r["check_id"] in visible_checks]


def _draft_response(db, shelf, pack, viewer, replay=False):
    items = _canonical_items(db, shelf["id"], pack["id"])
    visible = [i for i in items if not _limited(i, viewer)]
    metrics = _metrics(visible, "draft")
    presented = []
    for item in items:
        limited = _limited(item, viewer)
        entry = {
            "slot": item["slot"],
            "check": item["check_id"],
            "check_id": item["check_id"],
            "inquiry": item["inquiry"],
            "draft_status": item["draft_status"],
            "draft_result": "可约" if item["draft_status"] == BOOKABLE else "待补",
            "judgment": item["draft_judgment"],
            "draft_judgment": item["draft_judgment"],
            "date": item["draft_date"],
            "draft_date": item["draft_date"],
            "day": item["draft_day"],
            "draft_day": item["draft_day"],
            "restricted": limited,
        }
        if not limited:
            entry["text"] = item["draft_text"]
            entry["original_text"] = item["draft_text"]
            entry["access_scope"] = item["access_scope"]
        else:
            entry["text"] = None
        presented.append(entry)
    response = {
        "pack": pack["id"],
        "pack_id": pack["id"],
        "pack_no": pack["id"],
        "shelf": shelf["id"],
        "view": "draft",
        "status": pack["status"],
        "shift": pack["shift"],
        "day": pack["day"],
        "quota": QUOTA,
        "slot_count": QUOTA,
        "item_count": len(items),
        "visible_item_count": len(visible),
        "restricted_item_count": len(items) - len(visible),
        "drafted_by": pack["draft_actor"],
        "drafted_at": pack["drafted_at"],
        "draft_clock": pack["draft_clock"],
        "selection_digest": pack["selection_digest"],
        **_headline(metrics),
        "metrics": metrics,
        "items": presented,
        "preparation": _prep_for_response(db, shelf["id"], pack["id"], viewer, items),
        "replayed": replay,
    }
    if len(visible) == len(items):
        response["draft_metrics"] = json.loads(pack["draft_metrics"])
    return response


def read_draft(db, data):
    releases.fields(data, ("shelf",),
                    ("pack", "pack_id", "package", "actor", "channel"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data)
    pack = _load_pack(db, shelf["id"], pack_ref(data))
    return _draft_response(db, shelf, pack, viewer)


def _load_pack(db, shelf_id, pack_id):
    pack_id = releases.key(pack_id)
    row = db.execute("SELECT * FROM review_packs WHERE shelf=? AND id=?",
                     (shelf_id, pack_id)).fetchone()
    if row is None:
        raise ServiceError(404, "review_pack_unknown", "Review pack is unavailable")
    return dict(row)


# ---------------------------------------------------------------------------
# Next-shift preparation
# ---------------------------------------------------------------------------

def acknowledge_draft(db, data):
    releases.fields(data, ("shelf", "actor"),
                    ("pack", "pack_id", "package", "channel", "note"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data, write=True)
    pack = _load_pack(db, shelf["id"], pack_ref(data))
    changed = pack["status"] == DRAFT
    if changed:
        db.execute(
            "UPDATE review_packs SET status=?, reviewed_by=?, reviewed_at=? "
            "WHERE shelf=? AND id=?",
            (PREPARING, viewer.actor, now(), shelf["id"], pack["id"]),
        )
    elif not pack["reviewed_by"]:
        db.execute("UPDATE review_packs SET reviewed_by=?, reviewed_at=? WHERE shelf=? AND id=?",
                   (viewer.actor, now(), shelf["id"], pack["id"]))
    row = _load_pack(db, shelf["id"], pack["id"])
    return {"pack": pack["id"], "status": row["status"], "reviewed_by": row["reviewed_by"],
            "reviewed_at": row["reviewed_at"], "changed": changed}


def _prep_entries(raw):
    if isinstance(raw, dict) and raw.get("check"):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ValueError("Provide preparation entries")
    entries = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("Each preparation entry must be an object")
        check_id = releases.key(entry.get("check") or entry.get("check_id"))
        status = entry.get("status", "started")
        if status not in PREP_STATUSES:
            raise ValueError(f"Preparation status must be one of {', '.join(PREP_STATUSES)}")
        note = opt_text(entry.get("note"), 280)
        entries.append((check_id, status, note))
    return entries


def record_preparation(db, data):
    releases.fields(data, ("shelf", "actor"),
                    ("pack", "pack_id", "package", "channel", "items",
                     "preparations", "records", "check", "check_id", "status", "note"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data, write=True)
    pack = _load_pack(db, shelf["id"], pack_ref(data))
    items_raw = data.get("items")
    if items_raw is None:
        items_raw = data.get("preparations", data.get("records"))
    if items_raw is not None:
        entries = _prep_entries(items_raw)
    else:
        if "check" not in data and "check_id" not in data or "status" not in data:
            raise ValueError("Provide items or a single check/status entry")
        entries = _prep_entries({"check": data.get("check") or data.get("check_id"),
                                 "status": data["status"],
                                 "note": data.get("note", "")})
    pack_checks = {i["check_id"] for i in _canonical_items(db, shelf["id"], pack["id"])}
    recorded = []
    for check_id, status, note in entries:
        if check_id not in pack_checks:
            raise ServiceError(404, "pack_item_unknown",
                               f"Check {check_id} is not a slot of pack {pack['id']}")
        db.execute(
            "INSERT INTO review_pack_prep"
            "(shelf,pack,check_id,duty_actor,status,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(shelf,pack,check_id) DO UPDATE SET "
            "duty_actor=excluded.duty_actor,status=excluded.status,note=excluded.note,"
            "updated_at=excluded.updated_at",
            (shelf["id"], pack["id"], check_id, viewer.actor, status, note, now(), now()),
        )
        db.execute(
            "INSERT INTO review_pack_prep_events(shelf,pack,check_id,duty_actor,status,note) "
            "VALUES(?,?,?,?,?,?)",
            (shelf["id"], pack["id"], check_id, viewer.actor, status, note),
        )
        recorded.append({"check": check_id, "status": status,
                         "status_label": PREP_LABELS[status], "note": note})
    if pack["status"] == DRAFT:
        db.execute(
            "UPDATE review_packs SET status=?, prep_started_at=COALESCE(prep_started_at,?) "
            "WHERE shelf=? AND id=?",
            (PREPARING, now(), shelf["id"], pack["id"]),
        )
    elif not pack["prep_started_at"]:
        db.execute("UPDATE review_packs SET prep_started_at=? WHERE shelf=? AND id=?",
                   (now(), shelf["id"], pack["id"]))
    return {"pack": pack["id"], "status": PREPARING if pack["status"] == DRAFT else pack["status"],
            "recorded": recorded, "preparation": _prep_rows(db, shelf["id"], pack["id"])}


def list_preparation(db, data):
    releases.fields(data, ("shelf",),
                    ("pack", "pack_id", "package", "actor", "channel"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data)
    pack = _load_pack(db, shelf["id"], pack_ref(data))
    return {"pack": pack["id"], "status": pack["status"],
            "preparation": _prep_for_response(db, shelf["id"], pack["id"], viewer)}


# ---------------------------------------------------------------------------
# Correction materials and state transitions
# ---------------------------------------------------------------------------

def _targets(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 24:
        raise ValueError("Publish between one and 24 correction targets")
    targets = []
    seen = set()
    for entry in raw:
        if isinstance(entry, str):
            check_id, reason = entry, ""
        elif isinstance(entry, dict):
            check_id = entry.get("check") or entry.get("check_id")
            reason = str(entry.get("reason", ""))[:280]
        else:
            raise ValueError("Each correction target must be a check identifier")
        check_id = releases.key(check_id)
        if check_id in seen:
            raise ValueError("A correction cannot target the same check twice")
        seen.add(check_id)
        targets.append((check_id, reason))
    return targets


def publish_correction(db, data):
    releases.fields(data, ("shelf",),
                    ("correction", "correction_id", "material", "targets", "checks",
                     "rows", "actor", "note", "day"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data, write=True)
    correction_id = releases.key(
        data.get("correction") or data.get("correction_id") or data.get("material"))
    raw_targets = data.get("targets")
    if raw_targets is None:
        raw_targets = data.get("checks", data.get("rows"))
    targets = _targets(raw_targets)
    prior = db.execute("SELECT id FROM handover_corrections WHERE shelf=? AND id=?",
                       (shelf["id"], correction_id)).fetchone()
    if prior is not None:
        transitions = [r["check_id"] for r in db.execute(
            "SELECT check_id FROM handover_transitions WHERE shelf=? AND correction=? "
            "ORDER BY id", (shelf["id"], correction_id)).fetchall()]
        return {"correction": correction_id, "status": "published", "replayed": True,
                "transition_count": len(transitions), "transitioned": transitions}
    day = releases.integer(data.get("day", shelf["clock"]), 0, 10**9)
    db.execute("INSERT INTO handover_corrections(shelf,id,actor,note,day) VALUES(?,?,?,?,?)",
               (shelf["id"], correction_id, viewer.actor or "trusted-operator",
                opt_text(data.get("note"), 500), day))
    transitioned, already_pending = [], []
    for check_id, reason in targets:
        check = db.execute("SELECT * FROM handover_checks WHERE shelf=? AND id=?",
                           (shelf["id"], check_id)).fetchone()
        if check is None:
            raise ServiceError(404, "check_unknown",
                               f"Correction targets unknown check {check_id}")
        if check["status"] == PENDING:
            already_pending.append(check_id)
            continue
        db.execute("UPDATE handover_checks SET status=?, updated_at=? WHERE shelf=? AND id=?",
                   (PENDING, now(), shelf["id"], check_id))
        db.execute(
            "INSERT INTO handover_transitions(id,shelf,correction,check_id,inquiry,"
            "from_status,to_status) VALUES(?,?,?,?,?,?,?)",
            (f"TR-{correction_id}-{check_id}", shelf["id"], correction_id, check_id,
             check["inquiry"], BOOKABLE, PENDING),
        )
        transitioned.append(check_id)
    return {"correction": correction_id, "status": "published", "replayed": False,
            "transition_count": len(transitioned), "transitioned": transitioned,
            "already_pending": already_pending}


# ---------------------------------------------------------------------------
# Signing with the current-state decision basis and dominance guard
# ---------------------------------------------------------------------------

def _signed_item(item):
    current = item.get("current_status") or item["draft_status"]
    return {
        "slot": item["slot"],
        "check": item["check_id"],
        "check_id": item["check_id"],
        "inquiry": item["inquiry"],
        "draft_status": item["draft_status"],
        "draft_result": "可约" if item["draft_status"] == BOOKABLE else "待补",
        "draft_judgment": item["draft_judgment"],
        "judgment": item["draft_judgment"],
        "draft_date": item["draft_date"],
        "date": item["draft_date"],
        "draft_day": item["draft_day"],
        "current_status": current,
        "status": current,
        "current_result": "可约" if current == BOOKABLE else "待补",
        "actionable": current == BOOKABLE,
        "text": item.get("current_text") or item["draft_text"],
        "original_text": item.get("current_text") or item["draft_text"],
        "access_scope": item["access_scope"],
    }


def _dominance_report(db, shelf, pack):
    target_items = _canonical_items(db, shelf["id"], pack["id"])
    target_metrics = _metrics(target_items, "current")
    dominators = []
    peers = db.execute(
        "SELECT id FROM review_packs WHERE shelf=? AND shift=? AND id<>? ORDER BY id",
        (shelf["id"], pack["shift"], pack["id"])).fetchall()
    for peer in peers:
        peer_items = _canonical_items(db, shelf["id"], peer["id"])
        peer_metrics = _metrics(peer_items, "current")
        if dominates(peer_metrics, target_metrics):
            dominators.append({"pack": peer["id"], **_headline(peer_metrics)})
    frontier = []
    all_packs = db.execute(
        "SELECT id FROM review_packs WHERE shelf=? AND shift=? ORDER BY id",
        (shelf["id"], pack["shift"])).fetchall()
    summaries = []
    for row in all_packs:
        items = _canonical_items(db, shelf["id"], row["id"])
        summaries.append((row["id"], _metrics(items, "current")))
    for pack_id, metrics in summaries:
        if not any(other_id != pack_id and dominates(other_metrics, metrics)
                   for other_id, other_metrics in summaries):
            frontier.append(pack_id)
    return target_metrics, dominators, frontier, len(summaries)


def enter_signing(db, data):
    releases.fields(data, ("shelf",),
                    ("pack", "pack_id", "package", "actor", "channel"))
    shelf = releases.head(db, data["shelf"])
    _viewer(db, shelf, data, write=True)
    pack = _load_pack(db, shelf["id"], pack_ref(data))
    if pack["status"] == DRAFT or pack["status"] == PREPARING:
        db.execute("UPDATE review_packs SET status=?, signing_started_at=? WHERE shelf=? AND id=?",
                   (SIGNING, now(), shelf["id"], pack["id"]))
        status = SIGNING
        changed = True
    else:
        status = pack["status"]
        changed = False
    return {"pack": pack["id"], "status": status, "changed": changed}


def sign_pack(db, data):
    releases.fields(data, ("shelf",),
                    ("pack", "pack_id", "package", "actor", "channel", "note"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data, write=True)
    pack = _load_pack(db, shelf["id"], pack_ref(data))

    if pack["status"] == SIGNED and pack["sign_snapshot"]:
        snapshot = json.loads(pack["sign_snapshot"])
        snapshot["replayed"] = True
        return snapshot

    metrics, dominators, frontier, compared = _dominance_report(db, shelf, pack)
    if dominators:
        raise ServiceError(
            409, "pack_dominated",
            "Another pack covers no fewer inquiries and newly-pending checks with one "
            "strictly larger dimension; the poorer pack must not be accepted",
            details={"pack": pack["id"], "pack_metrics": _headline(metrics),
                     "dominating_packs": dominators})

    items = _canonical_items(db, shelf["id"], pack["id"])
    shift_counts = _shift_counts(db, shelf["id"])
    prep = _prep_rows(db, shelf["id"], pack["id"])
    guidance, officers = _guidance(items, prep, pack)
    transition_rows = [dict(r) for r in db.execute("""
        SELECT t.id, t.correction, t.check_id, t.inquiry, t.from_status, t.to_status,
               t.created_at, c.note AS correction_note
        FROM handover_transitions t
        JOIN review_pack_items pi ON pi.shelf = t.shelf AND pi.check_id = t.check_id
        LEFT JOIN handover_corrections c ON c.shelf = t.shelf AND c.id = t.correction
        WHERE t.shelf = ? AND pi.pack = ?
        ORDER BY t.created_at, t.id
    """, (shelf["id"], pack["id"])).fetchall()]
    correction_ids = sorted({row["correction"] for row in transition_rows})
    signed_at = now()
    basis = {
        "decision": "signed",
        "pack": pack["id"],
        "shelf": shelf["id"],
        "signer": viewer.actor or data.get("actor") or "trusted-operator",
        "signer_role": viewer.role,
        "signer_epoch": viewer.epoch,
        "signed_at": signed_at,
        "sign_clock": shelf["clock"],
        "draft": {
            "pack": pack["id"],
            "drafted_by": pack["draft_actor"],
            "drafted_at": pack["drafted_at"],
            "draft_clock": pack["draft_clock"],
            "selection_digest": pack["selection_digest"],
            "metrics": json.loads(pack["draft_metrics"]),
            "items": [{"slot": i["slot"], "check": i["check_id"],
                      "inquiry": i["inquiry"], "judgment": i["draft_judgment"],
                      "date": i["draft_date"]} for i in items],
        },
        "signing_time_metrics": metrics,
        "shift_counts_at_signing": shift_counts,
        "correction_materials": correction_ids,
        "correction_count": len(correction_ids),
        "transitions": transition_rows,
        "dominance": {"compared_packs": compared, "dominating_packs": [],
                      "frontier": frontier, "rule": "Pareto acceptance over "
                      "(covered_inquiry_count,new_pending_count)"},
        "preparation_records": prep,
        "duty_guidance": guidance,
        "affected_officers": officers,
        "time_rule": "The venue has no rule that draft time overrides signing time; "
                     "the signed disposition is computed at signing and the immutable "
                     "draft remains available for replay.",
        "note": opt_text(data.get("note"), 500),
    }
    snapshot = {
        "pack": pack["id"],
        "pack_id": pack["id"],
        "pack_no": pack["id"],
        "shelf": shelf["id"],
        "view": "signed",
        "status": SIGNED,
        "shift": pack["shift"],
        "day": pack["day"],
        "quota": QUOTA,
        "slot_count": QUOTA,
        "visible_item_count": len(items),
        "restricted_item_count": 0,
        "signed_by": basis["signer"],
        "signed_at": signed_at,
        "sign_clock": shelf["clock"],
        "drafted_at": pack["drafted_at"],
        "selection_digest": pack["selection_digest"],
        **_headline(metrics),
        "actionable_count": metrics["current_bookable_count"],
        "pending_slot_count": metrics["current_pending_count"],
        "shift_total_checks": shift_counts["total"],
        "shift_bookable_count": shift_counts["bookable"],
        "shift_pending_count": shift_counts["pending"],
        "metrics": metrics,
        "shift_counts": shift_counts,
        "items": [_signed_item(i) for i in items],
        "preparation": prep,
        "duty_guidance": guidance,
        "affected_officers": officers,
        "decision_basis": basis,
        "replayed": False,
    }
    db.execute(
        "UPDATE review_packs SET status=?, sign_actor=?, signed_at=?, sign_clock=?, "
        "sign_metrics=?, sign_basis=?, sign_snapshot=? WHERE shelf=? AND id=?",
        (SIGNED, basis["signer"], signed_at, shelf["clock"], encode(metrics),
         encode(basis), encode(snapshot), shelf["id"], pack["id"]),
    )
    return snapshot


def read_signed(db, data):
    releases.fields(data, ("shelf",),
                    ("pack", "pack_id", "package", "actor", "channel"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data)
    pack = _load_pack(db, shelf["id"], pack_ref(data))
    if pack["status"] != SIGNED or not pack["sign_snapshot"]:
        raise ServiceError(409, "pack_not_signed", "The pack has not been signed yet")
    snapshot = json.loads(pack["sign_snapshot"])
    return _project_signed(snapshot, viewer)


def _project_signed(snapshot, viewer):
    if viewer.trusted:
        return snapshot
    limited = {
        item["check_id"] for item in snapshot["items"]
        if item.get("access_scope") and not viewer.permits(item["access_scope"])
    }
    if not limited:
        return snapshot
    projected = copy.deepcopy(snapshot)
    canonical = []
    for item in snapshot["items"]:
        canonical.append({
            "check_id": item["check_id"], "inquiry": item["inquiry"],
            "slot": item["slot"], "draft_status": item["draft_status"],
            "current_status": item["current_status"], "access_scope": item.get("access_scope"),
        })
    visible = [i for i in canonical if i["check_id"] not in limited]
    metrics = _metrics(visible, "current")
    projected["metrics"] = metrics
    projected.update(_headline(metrics))
    projected["actionable_count"] = metrics["current_bookable_count"]
    projected["pending_slot_count"] = metrics["current_pending_count"]
    projected["visible_item_count"] = len(visible)
    projected["restricted_item_count"] = len(limited)
    projected["items"] = [
        {"slot": item["slot"], "check": item["check_id"], "check_id": item["check_id"],
         "inquiry": item["inquiry"], "restricted": True}
        if item["check_id"] in limited else item
        for item in projected["items"]
    ]
    projected.pop("decision_basis", None)
    projected["basis_redacted"] = True
    projected["duty_guidance"] = [
        g for g in snapshot.get("duty_guidance", []) if g["check"] not in limited
    ]
    projected["preparation"] = [
        p for p in snapshot.get("preparation", []) if p["check_id"] not in limited
    ]
    officers = {}
    for entry in projected["duty_guidance"]:
        officer = entry["duty_actor"] or "unassigned"
        bucket = officers.setdefault(officer, {"duty_actor": entry["duty_actor"],
                                                "continue_count": 0, "finish_count": 0,
                                                "checks": []})
        bucket["checks"].append(entry["check"])
        if entry["continue_preparing"]:
            bucket["continue_count"] += 1
        else:
            bucket["finish_count"] += 1
    projected["affected_officers"] = list(officers.values())
    return projected


def read_pack(db, data):
    releases.fields(data, ("shelf",),
                    ("pack", "pack_id", "package", "actor", "channel", "view"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data)
    pack = _load_pack(db, shelf["id"], pack_ref(data))
    view = data.get("view", "auto")
    if view == "draft":
        return _draft_response(db, shelf, pack, viewer)
    if view == "signed":
        if pack["status"] != SIGNED:
            raise ServiceError(409, "pack_not_signed", "The pack has not been signed yet")
        return _project_signed(json.loads(pack["sign_snapshot"]), viewer)
    if pack["status"] == SIGNED and pack["sign_snapshot"]:
        return _project_signed(json.loads(pack["sign_snapshot"]), viewer)
    return _draft_response(db, shelf, pack, viewer)


# ---------------------------------------------------------------------------
# Pack listing / dominance comparison
# ---------------------------------------------------------------------------

def _pack_summary(db, shelf_id, row):
    items = _canonical_items(db, shelf_id, row["id"])
    metrics = _metrics(items, "current")
    return {
        "pack": row["id"], "pack_id": row["id"], "pack_no": row["id"],
        "status": row["status"], "shift": row["shift"], "day": row["day"],
        "quota": QUOTA, "drafted_by": row["draft_actor"], "drafted_at": row["drafted_at"],
        "signed_by": row["sign_actor"], "signed_at": row["signed_at"],
        "draft_metrics": json.loads(row["draft_metrics"]),
        **_headline(metrics), "metrics": metrics,
    }


def list_packs(db, data):
    releases.fields(data, ("shelf",), ("actor", "channel", "shift", "limit"))
    shelf = releases.head(db, data["shelf"])
    _viewer(db, shelf, data)
    limit = releases.integer(data.get("limit", 100), 1, 500)
    sql = "SELECT * FROM review_packs WHERE shelf=?"
    params = [shelf["id"]]
    if data.get("shift"):
        sql += " AND shift=?"
        params.append(releases.key(data["shift"]))
    sql += " ORDER BY id LIMIT ?"
    rows = db.execute(sql, params + [limit]).fetchall()
    summaries = [_pack_summary(db, shelf["id"], row) for row in rows]
    by_shift = {}
    for summary in summaries:
        by_shift.setdefault(summary["shift"], []).append(summary)
    for group in by_shift.values():
        for summary in group:
            dominators = [other["pack"] for other in group
                          if other["pack"] != summary["pack"]
                          and dominates(other["metrics"], summary["metrics"])]
            summary["dominated"] = bool(dominators)
            summary["dominating_packs"] = dominators
    return {"shelf": shelf["id"], "count": len(summaries), "packs": summaries}


def compare_packs(db, data):
    releases.fields(data, ("shelf",),
                    ("actor", "channel", "pack", "pack_id", "package", "shift"))
    shelf = releases.head(db, data["shelf"])
    _viewer(db, shelf, data)
    target_ref = data.get("pack") or data.get("pack_id") or data.get("package")
    shift = releases.key(data["shift"]) if data.get("shift") else None
    if target_ref:
        target = _load_pack(db, shelf["id"], target_ref)
        shift = target["shift"]
    sql = "SELECT * FROM review_packs WHERE shelf=?"
    params = [shelf["id"]]
    if shift:
        sql += " AND shift=?"
        params.append(shift)
    sql += " ORDER BY id"
    rows = db.execute(sql, params).fetchall()
    summaries = [_pack_summary(db, shelf["id"], row) for row in rows]
    for summary in summaries:
        dominators = [other["pack"] for other in summaries
                      if other["pack"] != summary["pack"]
                      and dominates(other["metrics"], summary["metrics"])]
        summary["dominated"] = bool(dominators)
        summary["dominating_packs"] = dominators
    frontier = [s["pack"] for s in summaries if not s["dominated"]]
    result = {"shelf": shelf["id"], "shift": shift, "frontier": frontier, "packs": summaries}
    if target_ref:
        target_id = releases.key(target_ref)
        target = next((s for s in summaries if s["pack"] == target_id), None)
        if target is None:
            raise ServiceError(404, "review_pack_unknown", "Review pack is unavailable")
        result["target"] = target
        result["dominating_packs"] = target["dominating_packs"]
        result["acceptable"] = not target["dominated"]
    return result


# ---------------------------------------------------------------------------
# Next-shift current roster with reader-bound masking
# ---------------------------------------------------------------------------

def current_list(db, data):
    releases.fields(data, ("shelf",),
                    ("actor", "channel", "inquiry", "inquiry_id"))
    shelf = releases.head(db, data["shelf"])
    viewer = _viewer(db, shelf, data)
    inquiry_filter = releases.key(data.get("inquiry") or data.get("inquiry_id")) \
        if (data.get("inquiry") or data.get("inquiry_id")) else None

    inquiry_rows = db.execute(
        "SELECT * FROM handover_inquiries WHERE shelf=? ORDER BY id", (shelf["id"],)).fetchall()
    inquiries = []
    visible_total = 0
    limited_total = 0
    visible_counts = {BOOKABLE: 0, PENDING: 0}
    canonical = _shift_counts(db, shelf["id"])

    for inquiry_row in inquiry_rows:
        inquiry = dict(inquiry_row)
        if inquiry_filter and inquiry["id"] != inquiry_filter:
            continue
        check_rows = db.execute(
            "SELECT * FROM handover_checks WHERE shelf=? AND inquiry=? ORDER BY seq",
            (shelf["id"], inquiry["id"])).fetchall()
        checks = []
        inq_visible = {BOOKABLE: 0, PENDING: 0}
        inq_limited = 0
        for row in check_rows:
            check = dict(row)
            limited = _limited(check, viewer)
            if limited:
                inq_limited += 1
                limited_total += 1
                checks.append({
                    "check": check["id"], "check_id": check["id"],
                    "inquiry": check["inquiry"], "seq": check["seq"],
                    "restricted": True,
                })
                continue
            visible_total += 1
            inq_visible[check["status"]] += 1
            visible_counts[check["status"]] += 1
            checks.append({
                "check": check["id"], "check_id": check["id"],
                "inquiry": check["inquiry"], "seq": check["seq"],
                "checker": check["checker"], "channel": check["channel"],
                "scope": check["scope"], "sponsor": check["sponsor"],
                "registered_status": check["registered_status"],
                "status": check["status"],
                "current_status": check["status"],
                "result": "可约" if check["status"] == BOOKABLE else "待补",
                "judgment": check["judgment"],
                "text": check["text"], "original_text": check["text"],
                "day": check["day"], "date": check["date"],
                "access_scope": check["access_scope"],
                "retry_count": check["retry_count"],
                "restricted": False,
            })
        entry = {
            "inquiry": inquiry["id"], "inquiry_id": inquiry["id"],
            "title": inquiry["title"], "requester": inquiry["requester"],
            "channel": inquiry["channel"], "scope": inquiry["scope"],
            "sponsor": inquiry["sponsor"], "day": inquiry["day"], "date": inquiry["date"],
            "check_count": len(check_rows),
            "visible_check_count": sum(inq_visible.values()),
            "restricted_check_count": inq_limited,
            "visible_counts": {"bookable": inq_visible[BOOKABLE],
                               "pending": inq_visible[PENDING]},
            "checks": checks,
        }
        if inq_limited == 0:
            entry["counts"] = {"bookable": inq_visible[BOOKABLE],
                               "pending": inq_visible[PENDING]}
        inquiries.append(entry)

    response = {
        "shelf": shelf["id"],
        "clock": shelf["clock"],
        "reader_actor": viewer.actor,
        "reader_epoch": viewer.epoch,
        "reader_role": viewer.role,
        "total_inquiry_count": len(inquiries) if inquiry_filter else inquiry_count(db, shelf["id"]),
        "total_checks": canonical["total"],
        "visible_checks": visible_total,
        "restricted_checks": limited_total,
        "visible_counts": {"bookable": visible_counts[BOOKABLE],
                           "pending": visible_counts[PENDING]},
        "current_pending_count": visible_counts[PENDING],
        "current_bookable_count": visible_counts[BOOKABLE],
        "inquiries": inquiries,
    }
    if limited_total == 0:
        response["counts"] = {"bookable": canonical["bookable"], "pending": canonical["pending"]}
        response["shift_pending_count"] = canonical["pending"]
        response["shift_bookable_count"] = canonical["bookable"]
    else:
        response["metrics_redacted"] = True
    return response


def inquiry_count(db, shelf_id):
    return db.execute("SELECT COUNT(*) c FROM handover_inquiries WHERE shelf=?",
                      (shelf_id,)).fetchone()["c"]
