#!/usr/bin/env python3
"""Uplink daemon — mirror shared local conversations up to the MASTER homeserver.

PLAN-MASTER-SYNC.md §5.4 / §7 / §8. A headless, OUTBOUND-ONLY Matrix client. It
authenticates to the teammate's LOCAL homeserver (read) and to the MASTER
homeserver (write, as the teammate's own scoped account). It never listens on a
socket and never holds a bridge session or external send-capability.

It has TWO send paths into a conversation, and they are deliberately separate
code, not one path with a switch:

  1. Direct auto-send (direct-share-level plan, D2) — a conversation the
     teammate has explicitly set to the 'direct' level auto-sends MANAGER
     proposals with no review click, through _direct_send_gate()/_auto_send().
     Bounded by a LIVE manager identity plus a LIVE consent point-read.
  2. Scheduled send (roadmap F7) — a message the TEAMMATE wrote and scheduled
     themselves, dispatched at send_at through _scheduled_send_gate()/
     _scheduled_dispatch(). Bounded by a durable record of the teammate's own
     intent that every later check can only weaken: a fresh re-read proving
     they authored it, a fail-closed cancellation point-read, the same
     sanitization, a fire window that never fires late in silence, a 30-day
     horizon, an attributed non-space target, the shared rate cap, and the
     superseded check. Losing state.db CANCELS schedules; the queue is never
     rebuilt by rescanning a room.
  A manager-TIMED proposal is path 1 deferred: the same twelve gates on a fresh
  re-read at send_at, with D2-3's anchor moved to send_at.

Path 1 is gated by the twelve checks in _direct_send_gate()/_auto_send() — server-stamped
manager sender, send-grade sanitization, freshness, mirrored-target membership,
a FRESH consent point-read at send time, a persisted per-room hourly cap,
intent-recorded-before-dispatch, exactly one non-actionable inbox record either
way, a pre/post-dispatch failure split, a durable audit table, and
master-identity binding that suspends auto-send on any rebinding until the
teammate re-acks. Any gate failing, and every other level, still lands in the
teammate's proposal inbox as an ordinary draft they send themselves.

Security invariants enforced here:
  - Outbound only: two urllib clients, no server. Master is written strictly as
    the teammate's scoped account (MASTER_TOKEN); the manager is invited at PL 0
    with events_default 50 so the manager can read but never send (§8.3).
  - One-way: events flow LOCAL -> MASTER only. Nothing is read from MASTER and
    applied to LOCAL.
  - Consent boundary: only rooms whose effective state resolves to shared
    (agents/uplink/consent.py, a byte-parity port of shared/model/consent.js)
    are mirrored. Sharing is EXPLICIT-ONLY: a per-conversation level of
    'share' or 'direct' mirrors, and absent-or-unrecognized is private —
    nothing is inherited from a contact profile or a standing policy any more.
    Flip-to-not-shared DELETES the master mirror (revocation). The one-time
    migration that materializes previously-inherited shares as explicit
    overrides is migrate_explicit_levels() (D0); it runs before the first
    reconcile can evaluate a deletion under the new rules.
  - Idempotency: SQLite event_map prevents duplicate posts across restarts; the
    per-room watermark advances ONLY after the master confirms 200 OK. When the
    master is unreachable the daemon buffers and retries with backoff and does
    NOT advance the watermark (§7, §8.2, §11).

Config is via environment only (no config file, no secrets on argv):
  LOCAL_HS_URL   base URL of the teammate's local homeserver (e.g. http://127.0.0.1:8008)
  LOCAL_USER     the teammate's local mxid  (e.g. @jkali:localhost)
  LOCAL_TOKEN    the teammate's local access token
  MASTER_HS_URL  base URL of the master homeserver (e.g. http://127.0.0.1:8018)
  MASTER_USER    the teammate's master mxid  (e.g. @alice:master)
  MASTER_TOKEN   the teammate's SCOPED master access token
  MANAGER_MXID   the manager mxid to invite read-only (e.g. @manager:master)
  MASTER_SPACE   the teammate's per-user space room id on master (e.g. !RbaZ...:master)
Optional:
  UPLINK_DB          state db path       (default: <this dir>/state.db)
  UPLINK_BACKFILL    optional archive cap (default: 0 = all retained local history)
  UPLINK_HISTORY_PAGE_SIZE  bounded discovery/delivery page (default/max: 200)
  MASTER_ENROLL_URL  explicit HTTPS or loopback enrollment/recovery endpoint
  UPLINK_MEDIA_MAX   media re-upload byte cap (default: 26214400 = 25MB; over -> placeholder)
  UPLINK_SYNC_TIMEOUT  /sync long-poll ms for the LOCAL tail AND the master
                       proposal pull (default: 5000). The idle loop period is
                       roughly the SUM of the two long-polls, so keep it short:
                       each side's worst-case forwarding latency is about the
                       OTHER side's long-poll plus processing.
  UPLINK_RECONCILE_MS  min ms between full reconcile passes (default: 30000).
                       Reconcile does a full initial /sync of the local hs, so
                       it stays on its own slower cadence while tail/pull spin.
  UPLINK_LOG_LEVEL   INFO|DEBUG           (default: INFO)
  UPLINK_CRM_BATCH_ENABLED  1 enables reviewed CRM submission/dispatch; default 0.
                       Cancellation and exact outcome reconciliation remain available.
  UPLINK_DIRECT_SEND_ROOM_HOURLY  D2.6 rolling per-room auto-send cap
                       (default: 20). Persisted in state.db, so it survives
                       KeepAlive restarts; 0 disables auto-send entirely.

Python 3.9+ stdlib only (urllib + sqlite3). No pip dependencies.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Pure logic (no I/O) lives beside this file so tests import it without booting
# the daemon. sys.path already contains this dir when run as a script; add it
# explicitly so `python3 agents/uplink/uplink.py` works from any cwd.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import consent            # noqa: E402
import invites            # noqa: E402  (bridge-invite predicate, pure leaf)
import reconcile          # noqa: E402
import durable_sync       # noqa: E402
import crm_control        # noqa: E402  (ordered local policy + typed CRM control)
import native_read

# The durable address-book store (agents/contacts/contacts_store.py, Task 1) is
# the SOURCE for the contact mirror. It is a sibling package; add its dir to the
# path and import the module directly (stdlib-only, no side effects at import).
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "contacts"))
import contacts_store     # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))

# ---- source detection: the known bridge spaces, mirroring shared/ui/sources.js.
# A local room's source is the source-space (by m.room.name) it is a child of.
sys.path.insert(0, os.path.normpath(os.path.join(BASE, "..", "..", "shared")))
from source_catalog import SOURCES, SPACE_SOURCES
import message_receipts
from message_timestamps import stamp_timestamp, valid_ts, ORIGIN_TS, TS_SOURCE, CORRECTION_TYPE
SOURCE_LABEL_TO_ID = dict(SPACE_SOURCES, X="twitter")
SOURCE_ID_TO_LABEL = {source["id"]: source["label"] for source in SOURCES if source["kind"] == "source"}

SOURCE_TAG_TYPE = "com.jkali.source"        # state event on the mirror room (badge)
# §12 phase 5 unified contacts: a conversation may belong to a contact profile
# (one person across sources). Profiles live in user account-data
# com.jkali.contact_profiles (shared/model/contacts.js). When the uplink mirrors
# a member of a SHARED profile it STAMPS the mirror room with com.jkali.profile
# {id, displayName} so the master can group that person's threads together.
CONTACT_PROFILES_TYPE = "com.jkali.contact_profiles"  # user account-data
PROFILE_TAG_TYPE = "com.jkali.profile"      # state event on the mirror room
PROFILE_SHARE_STATES = {"share", "private", "inherit"}
FROM_ME_KEY = "com.jkali.from_me"
ORIGIN_TS_KEY = "com.jkali.origin_ts"
SOURCE_KEY = "com.jkali.source"
ORIGIN_SENDER_KEY = "com.jkali.origin_sender"
MEDIA_PLACEHOLDER_KEY = "com.jkali.media_placeholder"
# The teammate's own bridge-ghost mxids (self-align, shared/ui/account-data.js
# source (1)): messages the teammate sends from the native app (phone WhatsApp,
# etc.) arrive with the GHOST as sender, not cfg.local_user, so from_me must
# also match this user-written allowlist. Only the authoritative account-data
# list is used here — the UI's cosmetic frequency heuristic (source (2)) is
# deliberately NOT ported, because this stamp is a durable record on master.
SELF_IDENTITIES_TYPE = "com.jkali.self_identities"

# V2 proposal channel (PLAN-MASTER-SYNC.md §2 v2 / §7). A DEDICATED per-teammate
# proposal room on the master carries manager-authored com.jkali.proposal events;
# the uplink pulls each new one DOWN into a DEDICATED LOCAL proposals room it owns
# on the teammate hub. Both rooms are marked with the com.jkali.proposals state
# event. Proposals NEVER live in a mirror/conversation room. A proposal is an
# ordinary draft the teammate reviews and sends from their own guarded local
# path, EXCEPT for a conversation explicitly set to the 'direct' level, where
# the D2 auto-send below sends it and files a non-actionable record instead.
PROPOSAL_TYPE = "com.jkali.proposal"        # timeline event carrying a suggestion
PROPOSALS_MARKER = "com.jkali.proposals"    # state marker on a proposals room

# ---- D2 (direct-share-level plan): the auto-send exception ----------------
# Wire contract pinned by the plan's "Wire contract (S2/S3)" section — apps/user
# (S2) already renders exactly these fields, so none of them may be renamed or
# reshaped on one side alone.
AUTO_SENT_KEY = "com.jkali.auto_sent"          # true on the non-actionable record (D2.8)
SENT_EVENT_ID_KEY = "sent_event_id"            # the LOCAL event id the send produced
SEND_AMBIGUOUS_KEY = "com.jkali.send_ambiguous"  # post-dispatch, outcome unknown (D2.9)
# COSMETIC ONLY (F14): stamped on the auto-sent m.room.message so apps/user can
# badge the bubble and the mirror carries it up. It is forgeable by anything
# holding the teammate token and MUST NEVER feed the from_me gate or any other
# trust decision — nothing in this daemon or the apps reads it back.
AUTO_SENT_FROM_PROPOSAL_KEY = "com.jkali.auto_sent_from_proposal"
# D2.11 master-identity binding. Both are LOCAL user account-data on the
# teammate's own homeserver (never proposal-room events); apps/user's
# suspensionAffordance()/ackDirectSendSuspension() are the other half.
DIRECT_SEND_SUSPENDED_TYPE = "com.jkali.direct_send_suspended"
DIRECT_SEND_ACK_TYPE = "com.jkali.direct_send_ack"
# D2b: per-mirror share level, read by apps/master to label its draft
# affordance ("Send" only for 'direct'). Cosmetic on the master side — the
# authorization is the teammate-side consent point-read in D2.5.
SHARE_LEVEL_TYPE = "com.jkali.share_level"
# ---- F7 (roadmap §F7): SCHEDULED SEND — the daemon's SECOND send path -----
# Bounded by a durable record of the TEAMMATE'S OWN intent, which later checks
# can only weaken, never widen. The teammate's browser writes a
# com.jkali.scheduled_send into their LOCAL proposals room; this daemon only
# ever READS that type (it is never written here — tests/unit/
# uplink_scheduled_send.test.py asserts that statically) and WRITES exactly one
# com.jkali.scheduled_outcome per terminal transition. Cancellation is a STATE
# event whose state_key is the scheduled event id, point-read at fire time.
SCHEDULED_SEND_TYPE = "com.jkali.scheduled_send"        # READ-ONLY here (teammate-authored)
SCHEDULED_CANCEL_TYPE = "com.jkali.scheduled_cancel"    # STATE event, state_key = scheduled event id
SCHEDULED_OUTCOME_TYPE = "com.jkali.scheduled_outcome"  # the one terminal record this daemon files
# Cosmetic provenance on the dispatched message (same role, and the same
# "never a trust input", as AUTO_SENT_FROM_PROPOSAL_KEY). room_quiet_since's
# exempt_own_scheduled leg reads it ONLY together with the server-stamped
# sender being this account.
FROM_SCHEDULE_KEY = "com.jkali.from_schedule"
SCHEDULED_FIRE_WINDOW_MS = 10 * 60 * 1000               # S-4: never a late silent fire
SCHEDULED_HORIZON_MS = 30 * 24 * 60 * 60 * 1000         # S-5: teammate self-schedule horizon
SCHEDULED_MANAGER_HORIZON_MS = 24 * 60 * 60 * 1000      # manager-timed horizon
SCHEDULED_BATCH = 50                                    # rows examined per pass
SCHEDULED_BUDGET_S = 5                                  # per-pass wall budget (= deliver_pending's)
DIRECT_SEND_BODY_MAX = 8000                 # D2.2 send-grade clamp (= sendConvoMessage's)
DIRECT_SEND_FRESH_MS = 10 * 60 * 1000       # D2.3 replay bound: 10 minutes
SUPERSEDED_SCAN_LIMIT = 10                  # D2-12: newest local messages to inspect
READ_STATE_TYPE = "com.jkali.read_state"    # mirror-room state the uplink owns (read state)
ORIGIN_AVATAR_KEY = "com.jkali.origin_avatar"
FROM_PROPOSAL_KEY = "com.jkali.from_proposal"
HOPS_KEY = "com.jkali.hops"                 # F0: per-hop timestamps on mirrored events
# Bridge bot mxids from the shared catalog (already imported above) — a bot's
# own read receipt is never a person reading.
SOURCE_BOT_MXIDS = frozenset(s["botMxid"] for s in SOURCES if s.get("botMxid"))
DIRECT_SEND_ROOM_HOURLY = 20                # D2.6 default per-room rolling cap
DIRECT_SEND_WINDOW_S = 3600                 # D2.6 rolling window
# D2.2 send-grade sanitization: the SAME character classes as
# shared/ui/el.js sanitize() — C0 controls except \n (so \t IS stripped),
# DEL, bidi overrides/isolates, zero-width + directional marks, BOM. Kept as
# one literal class so a reader can diff it against the JS by eye.
SEND_STRIP_RE = re.compile(
    "[\x00-\x09\x0b-\x1f\x7f‪-‮⁦-⁩​-‏﻿]")

# §12 phase 5 contact mirror (Task 6). A DEDICATED per-teammate contacts room on
# the master carries one com.jkali.contact STATE event per SHARED address-book
# handle (keyed by sha1(source|network_id)); the room is marked com.jkali.contacts
# and power-leveled so the manager can only READ. The uplink pushes only handles
# whose SOURCE resolves to shared under com.jkali.contact_share_policy — a
# not-shared handle never leaves the machine.
CONTACT_STATE_TYPE = "com.jkali.contact"    # per-handle state event on the contacts room
CONTACTS_MARKER = "com.jkali.contacts"      # state marker on the contacts room

# D0 (direct-share-level plan): the one-time migration to EXPLICIT per-conversation
# levels. consent.py no longer inherits from profile/per-source/global policy, so
# every conversation that was mirrored purely because of a standing policy must be
# materialized as an explicit 'share' override BEFORE the new resolver is allowed
# to evaluate deletions — otherwise the first pass after the upgrade would revoke
# every standing-policy share. The flag lives in state.db `meta`; the marker tells
# the teammate UI the daemon has stopped honoring standing policies (F7).
MIGRATED_FLAG = "migrated_explicit_levels"  # meta key, "1" once the pass completed

# state.db schema version (sqlite PRAGMA user_version). Bump it and add a block
# to Uplink._migrate_db() for any change to an EXISTING table's shape — the
# CREATE-IF-NOT-EXISTS init cannot evolve a teammate's already-created db.
#   0 = pre-S3 (mirror_rooms/event_map/proposal_map/contact_mirror/meta)
#   1 = D2/D2b: proposal_map.outcome, mirror_rooms.stamped_level,
#       direct_send_log, direct_send_audit
#   3 = F7 scheduled send: direct_send_audit.source (the discriminator that
#       says whether master_event_id names a MASTER proposal event or a LOCAL
#       scheduled_send event)
SCHEMA_VERSION = 3
# One-time re-PUT of the two proposal-room topics after the D2 copy change
# (the old strings asserted an absolute that auto-send breaks, and a topic is
# only written at room creation).
TOPIC_COPY_FLAG = "proposal_topics_direct_copy"
# The room topics BOTH proposals rooms carry. Before D2 each asserted an
# absolute — that no proposal is ever dispatched without the teammate's click —
# which the direct level breaks, so they now state the exception instead. A
# topic is only written at room creation, hence the one-time re-PUT above for
# installs whose rooms already exist.
MASTER_PROPOSALS_TOPIC = (
    "Manager suggestions for this teammate. The teammate reviews each one and "
    "sends it themselves — EXCEPT in conversations they have set to Direct, "
    "where their own uplink sends it into the conversation without review.")
LOCAL_PROPOSALS_TOPIC = (
    "Suggested messages from the manager. Review each one and send it yourself "
    "— EXCEPT in conversations you have set to Direct, where your uplink "
    "already sent it and files the record here after the fact.")

# ---- bridge-invite auto-join (the "invites" stage) ------------------------
# The decision of WHICH invites may be accepted lives entirely in invites.py, a
# pure leaf that is a byte-for-byte port of apps/user/invites.js — change one
# and change the other in the SAME commit, then rerun
# tests/conformance/invites_conformance.py. Nothing below re-implements any of
# its checks; this module only performs the joins it returns.
AUTOJOIN_ACK_TYPE = "com.jkali.autojoin_ack"  # LOCAL user account-data (apps/user writes it)
INVITE_MAX_EXAMINE = 100                      # candidates inspected per pass
INVITE_MAX_JOINS = 30                         # joins admitted per pass
INVITE_JOIN_HOURLY = 200                      # PERSISTED rolling cap, all rooms
INVITE_JOIN_WINDOW_S = 3600                   # rolling window for that cap
# A hard (non-429 4xx) join failure is memoized with an exponential deadline and
# NEVER permanently: a withdrawn-then-reissued invite must still be joinable.
INVITE_RETRY_BACKOFF_S = (3600, 6 * 3600, 24 * 3600)
INVITE_RETRY_MAX_S = 7 * 24 * 3600
# apps/user/main.js's bridgeIdentities(), evaluated here: the code-owned bots and
# their space names from the SHARED catalog, with childSpaceNames (Discord's
# "Direct Messages" is a real m.space whose name is NOT prefixed with the source
# spaceName). Deliberately NOT shared/source_catalog.py's SPACE_SOURCES, which
# drops that field, nor SOURCE_LABEL_TO_ID's X="twitter" display alias.
INVITE_SOURCE_SPACES = [
    {"spaceName": s["spaceName"], "botMxid": s["botMxid"],
     "childSpaceNames": list(s.get("childSpaceNames") or [])}
    for s in SOURCES
    if s.get("kind") == "source" and isinstance(s.get("botMxid"), str) and s["botMxid"]
    and isinstance(s.get("spaceName"), str) and s["spaceName"]
]
INVITE_BOT_MXIDS = [s["botMxid"] for s in INVITE_SOURCE_SPACES]

# Byte-parity with shared/matrix/client.js MXC_RE (server / media-id charset).
MXC_RE = re.compile(r"^mxc://([A-Za-z0-9.\-:]+)/([A-Za-z0-9_-]+)$")
# Generic Matrix room-id shape (any server_name) — the proposal's target_room is
# a teammate-LOCAL room id, so it is validated by shape, not by a server-pinned
# regex. The uplink never SENDS to target_room; it only records it inside the
# forwarded com.jkali.proposal event for the teammate's guarded send path to
# re-validate later.
ROOMID_RE = re.compile(r"^![^:]+:[A-Za-z0-9.\-:]+$")
# Person-targeted proposal handle gates. Byte-parity with the master app's
# buildIdentifierProposalContent (apps/master/main.js E164_RE/EMAIL_RE) and the
# teammate inbox's parseProposal (apps/user/proposals.js). A person-targeted
# proposal carries a handle instead of a target_room; the uplink only whitelists
# it as inert data — the teammate's guarded start-chat path re-validates it
# authoritatively before anything is sent.
PROPOSAL_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
PROPOSAL_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
# Short lowercase source id (e.g. "imessage", "wa"); tight gate so a hostile
# master cannot smuggle an arbitrary string into the carried-down target_source.
PROPOSAL_SOURCE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# Mxid shape gate for self_identities entries. shared/ui/account-data.js pins
# its MXID_RE to ':localhost'; here the same-server constraint is enforced in
# read_self_mxids() against cfg.local_user's own server name instead of a
# hardcoded literal, so the daemon stays deployable off-localhost.
MXID_RE = re.compile(r"^@[^:]+:[A-Za-z0-9.\-:]+$")
MEDIA_MSGTYPES = ("m.image", "m.video", "m.audio", "m.file")
MEDIA_LABELS = {"m.image": "Photo", "m.video": "Video", "m.audio": "Audio", "m.file": "File"}
DEFAULT_MEDIA_MAX = 25 * 1024 * 1024        # 25 MB re-upload cap (§8.2, v1.5)

log = logging.getLogger("uplink")


def legacy_effective_shared(convo, policy, override, profile=None):
    """The PRE-D1 (inherit-semantics) share decision — kept for D0 ONLY.

    This is a frozen copy of the boolean the old four-level resolver returned:
      1. per-conversation override, EXACT 'share' / 'private' only
      2. contact-profile share-state 'share' / 'private'
      3. per-source policy 'share-all' / 'private-all'
      4. global standing policy 'share-all'
      5. safe default: not shared
    It exists so migrate_explicit_levels() can ask "was this room shared under
    the OLD rules?" and materialize that answer as an explicit override. It is
    NEVER consulted for a live mirroring decision — consent.effective_shared()
    is the only authorization path — and nothing new may call it.

    Note the F8 compat fact this pins: the old code recognized only the exact
    strings 'share'/'private', so a stored 'direct' override behaves here as
    INHERIT (falls through to profile/source/global), not as private. That is
    what a partial rollback to old code would do, and tests/unit/
    uplink_migration.test.py pins it.
    """
    if override == "share":
        return True
    if override == "private":
        return False

    prof = profile if isinstance(profile, dict) else None
    if prof:
        if prof.get("share") == "share":
            return True
        if prof.get("share") == "private":
            return False

    pol = policy if isinstance(policy, dict) else {}
    c = convo if isinstance(convo, dict) else {}
    sid = c.get("sourceId")
    sid = sid if isinstance(sid, str) and sid else None
    # Same gated per-source lookup the old resolver used (valid key, own entry,
    # exact value) — reuse consent's gate rather than re-deriving it here.
    src = consent._source_rule(pol.get("sources"), sid)
    if src == "share-all":
        return True
    if src == "private-all":
        return False

    return pol.get("global") == "share-all"


def sanitize_proposal_content(content, sender, event_id, origin_ts):
    """Whitelist a master com.jkali.proposal content dict into the local shape.

    Pure (no I/O, no self) so it is unit-testable. Accepts BOTH proposal shapes
    and returns None (fail-closed) for anything malformed, so the caller records
    it as handled and never retries:

    - ROOM proposal: `target_room` is a valid room id (SHAPE only — a
      teammate-LOCAL room id, re-validated against the live joined set by
      whoever eventually sends: the teammate's guarded send path, or — for a
      'direct' conversation — D2's positive mirror-set membership check, which
      is the only thing here that lets this daemon send to it). Carries down
      target_room/body/created_by/origin_ts/proposal_source_event/template.
    - PERSON-TARGETED proposal: no target_room, but a `target_identifier` that
      is a valid E.164 handle OR strict email, a `target_source` that is a short
      lowercase source id, and a non-empty body. The handle is inert data here —
      re-validated authoritatively at the teammate before any start-chat. Carries
      down target_source/target_identifier/target_display?/body/created_by/
      origin_ts/proposal_source_event/template. NO target_room.

    target_room takes precedence: if it is present and valid, the room shape wins
    and no identifier keys leak into the output. body must be a non-empty string
    for either shape."""
    c = content if isinstance(content, dict) else {}
    body = c.get("body")
    if not isinstance(body, str) or not body.strip():
        return None

    # D2-1 (F16): created_by is COSMETIC and is pinned to the SERVER-STAMPED
    # sender, never taken from content. A manager-authored proposal is
    # indistinguishable from one whose content claimed a different author, so a
    # self-declared created_by must not survive into the teammate's inbox where
    # it would read as provenance. Nothing anywhere makes a trust decision on
    # this field — the auto-send gate compares ev["sender"] itself (D2.1).
    created_by = sender or ""
    ots = c.get("origin_ts") if isinstance(c.get("origin_ts"), int) else origin_ts

    target = c.get("target_room")
    if isinstance(target, str) and ROOMID_RE.match(target):
        # ---- room proposal (unchanged behavior) ----
        out = {
            "target_room": target,
            "body": body,
            "created_by": created_by,
            "origin_ts": ots,
            # Provenance back to the master event (audit; also the dedup txn seed).
            "com.jkali.proposal_source_event": event_id,
        }
        if c.get("com.jkali.send_mode") in ("direct", "suggest"):
            out["com.jkali.send_mode"] = c["com.jkali.send_mode"]
        if c.get("template") is True:
            out["template"] = True
        # F7 manager-timed: an INT (never a bool — `True` is an int in Python)
        # unix-ms instant the manager asked this suggestion to go out at. Inert
        # data on every path except the manager-timed one, where it is the
        # freshness anchor; the horizon and the level are checked there, not
        # here. Room proposals only: there is no scheduled start-a-new-chat.
        send_at = c.get("send_at")
        if isinstance(send_at, int) and not isinstance(send_at, bool):
            out["send_at"] = send_at
        return out

    # ---- person-targeted proposal ----
    identifier = c.get("target_identifier")
    source = c.get("target_source")
    if (isinstance(identifier, str)
            and (PROPOSAL_E164_RE.match(identifier) or PROPOSAL_EMAIL_RE.match(identifier))
            and isinstance(source, str) and PROPOSAL_SOURCE_RE.match(source)):
        out = {
            "target_source": source,
            "target_identifier": identifier,
            "body": body,
            "created_by": created_by,
            "origin_ts": ots,
            "com.jkali.proposal_source_event": event_id,
        }
        # target_display is cosmetic: carry only if a string, clamped.
        display = c.get("target_display")
        if isinstance(display, str) and display:
            out["target_display"] = display[:128]
        if c.get("template") is True:
            out["template"] = True
        return out

    # ---- neither shape valid: fail closed ----
    return None


def sanitize_send_body(body):
    """D2-2: send-grade sanitization of a proposal body, or None to refuse.

    Pure (no I/O, no self) so it is unit-testable. This runs IN ADDITION to
    sanitize_proposal_content()'s field whitelist, and only on the auto-send
    path — text that is about to leave the machine as a real message on the
    teammate's own account, where the master is the untrusted author:

      - strips the SAME character class as shared/ui/el.js sanitize()
        (SEND_STRIP_RE: C0 controls except newline, DEL, bidi overrides and
        isolates, zero-width/directional marks, BOM) so a proposal cannot
        smuggle invisible or direction-flipping text past the teammate;
      - clamps to DIRECT_SEND_BODY_MAX (8000), the same clamp the teammate's
        own guarded send path applies;
      - REFUSES (returns None) any body whose first non-whitespace character
        is '!' — bridge-command injection defense. mautrix bridges take
        '!wa …'-style commands from the user's own account in some scopes;
        rather than depend on how that resolves, no auto-sent message may
        ever begin with the command sigil. A refusal is not a silent drop:
        the caller falls back to the ordinary actionable draft, so the
        teammate still sees the proposal and can send it deliberately.

    Refuses an empty/blank result too (nothing to send after stripping).
    """
    if not isinstance(body, str):
        return None
    clean = SEND_STRIP_RE.sub("", body)[:DIRECT_SEND_BODY_MAX]
    stripped = clean.lstrip()
    if not stripped.strip():
        return None
    if stripped.startswith("!"):
        return None
    return clean


def read_state_from_room(room, self_ids, bot_ids):
    """Teammate + other-party read timestamps from one LOCAL /sync room section.

    teammate_read_ts: newest m.read receipt from the teammate's own account or
    one of their attested bridge ghosts. remote_read_ts: newest receipt from
    anyone else except a bridge bot. Pure; missing/malformed => 0.
    """
    out = {"teammate_read_ts": 0, "remote_read_ts": 0}
    if not isinstance(room, dict):
        return out
    unread = (room.get("unread_notifications") or {}).get("notification_count")
    if isinstance(unread, int) and not isinstance(unread, bool) and unread >= 0:
        out["unread_count"] = unread
    for e in ((room.get("ephemeral") or {}).get("events") or []):
        if not isinstance(e, dict) or e.get("type") != "m.receipt" or not isinstance(e.get("content"), dict):
            continue
        for per_event in e["content"].values():
            reads = per_event.get("m.read") if isinstance(per_event, dict) else None
            if not isinstance(reads, dict):
                continue
            for user, info in reads.items():
                ts = info.get("ts") if isinstance(info, dict) else None
                if not isinstance(ts, int) or isinstance(ts, bool):
                    continue
                if user in bot_ids:
                    continue
                key = "teammate_read_ts" if user in self_ids else "remote_read_ts"
                if ts > out[key]:
                    out[key] = ts
    return out


class MasterUnreachable(Exception):
    """Raised when the MASTER homeserver cannot be reached (buffer + backoff)."""


# --------------------------------------------------------------- handle owner
# Byte-parity Python port of the handle-grouping half of
# shared/model/contacts.js (normalizeProfiles + handleOwner). It exists so the
# uplink derives person_id from the AUTHORITATIVE account-data grouping exactly
# as the JS does, and the master therefore groups a handle under the same person.
# Composite key is `source + '|' + network_id`; a handle belongs to AT MOST ONE
# profile and the FIRST profile that claims it wins (re-normalized here so a
# malformed stored profile can never smuggle a handle into two profiles).
def _normalize_profiles_handles(profiles):
    """The handle-relevant subset of normalizeProfiles(): dedup profile ids
    (first wins), coerce displayName to a string, and claim each well-formed
    handle for the first profile that lists it. Returns an ordered list of
    {'id', 'displayName', 'handleIds': [(source, network_id), ...]}. roomIds do
    not affect handle ownership and are intentionally not processed here."""
    raw = profiles if isinstance(profiles, list) else []
    seen_ids = set()
    claimed = set()
    out = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        pid = p.get("id")
        if not isinstance(pid, str) or not pid or pid in seen_ids:
            continue
        seen_ids.add(pid)
        dn = p.get("displayName")
        dn = dn if isinstance(dn, str) else ""
        handles = []
        raw_handles = p.get("handleIds")
        if isinstance(raw_handles, list):
            for h in raw_handles:
                if not isinstance(h, dict):
                    continue
                source = h.get("source")
                source = source if isinstance(source, str) else ""
                network_id = h.get("network_id")
                network_id = network_id if isinstance(network_id, str) else ""
                if not source or not network_id:
                    continue
                key = source + "|" + network_id
                if key in claimed:
                    continue
                claimed.add(key)
                handles.append((source, network_id))
        out.append({"id": pid, "displayName": dn, "handleIds": handles})
    return out


def handle_owner(profiles, source, network_id):
    """The id of the profile that owns (source, network_id), or None.

    Byte-parity with handleOwner() in shared/model/contacts.js: same composite
    key, same first-profile-wins rule, same re-normalization. Given the raw
    `profiles` array from com.jkali.contact_profiles."""
    for p in _normalize_profiles_handles(profiles):
        for (src, nid) in p["handleIds"]:
            if src == source and nid == network_id:
                return p["id"]
    return None


class Config:
    def __init__(self, env):
        def req(k):
            v = env.get(k)
            if not v:
                sys.stderr.write("uplink: missing required env %s\n" % k)
                sys.exit(2)
            return v
        self.local_hs = req("LOCAL_HS_URL").rstrip("/")
        self.local_user = req("LOCAL_USER")
        self.local_token = req("LOCAL_TOKEN")
        # MASTER_* are OPTIONAL. They may come from env (the link.sh install path)
        # OR from the local hub account-data com.jkali.master_link, which the user
        # app's Settings > "Connect to organization" writes after redeeming an
        # enrollment code. Uplink.refresh_master_config() resolves the effective
        # values each loop; account-data wins over env when present.
        self.master_hs = (env.get("MASTER_HS_URL") or "").rstrip("/")
        self.master_user = env.get("MASTER_USER") or ""
        self.master_token = env.get("MASTER_TOKEN") or ""
        self.manager_mxid = env.get("MANAGER_MXID") or ""
        self.master_space = env.get("MASTER_SPACE") or ""
        self.env_master = {
            "master_hs": self.master_hs, "master_user": self.master_user,
            "master_token": self.master_token, "manager_mxid": self.manager_mxid,
            "master_space": self.master_space,
        }
        self.master_enroll_url = (env.get("MASTER_ENROLL_URL") or "").rstrip("/")
        self.master_authority_id = env.get("MASTER_AUTHORITY_ID") or ""
        self.master_data_epoch = env.get("MASTER_DATA_EPOCH") or ""
        self.install_id = env.get("BEEPA_INSTALL_ID") or ""
        self.env_master.update(master_enroll_url=self.master_enroll_url,
                               master_authority_id=self.master_authority_id,
                               master_data_epoch=self.master_data_epoch)
        self.db_path = env.get("UPLINK_DB") or os.path.join(BASE, "state.db")
        # The address-book store the contact mirror reads (Task 1). Defaults to
        # the importer's sibling store; the integration harness repoints it.
        self.contacts_db = env.get("UPLINK_CONTACTS_DB") or os.path.normpath(
            os.path.join(BASE, "..", "contacts", "contacts.db"))
        self.backfill = max(0, int(env.get("UPLINK_BACKFILL", "0")))
        self.history_page_size = max(1, min(int(env.get("UPLINK_HISTORY_PAGE_SIZE", "200")), 200))
        self.imessage_bot = env.get("IMESSAGE_BOT_MXID") or "@imessagebot:" + self.local_user.split(":", 1)[-1]
        self.sync_timeout = int(env.get("UPLINK_SYNC_TIMEOUT", "5000"))
        self.reconcile_ms = int(env.get("UPLINK_RECONCILE_MS", "30000"))
        self.log_level = env.get("UPLINK_LOG_LEVEL", "INFO")
        # v1.5 media re-upload: skip (-> placeholder) anything above this many bytes.
        self.media_max = max(0, int(env.get("UPLINK_MEDIA_MAX", str(DEFAULT_MEDIA_MAX))))
        # D2.6: rolling per-room hourly auto-send cap. Clamped at 0 (never
        # negative), so a hostile/typo'd value can only make auto-send rarer,
        # never unbounded; 0 disables auto-send entirely.
        self.crm_batch_enabled = env.get("UPLINK_CRM_BATCH_ENABLED", "0") == "1"
        self.direct_send_cap = max(0, int(
            env.get("UPLINK_DIRECT_SEND_ROOM_HOURLY", str(DIRECT_SEND_ROOM_HOURLY))))


# --------------------------------------------------------------------- matrix
def _mx(base, token, method, path, body=None, query=None, timeout=60):
    """One Matrix client-server API call. Returns parsed JSON (or {} on 200/no body).

    Raises MasterUnreachable on a transport error against a master URL so the
    caller can buffer; re-raises HTTPError otherwise.
    """
    url = base + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, method=method, data=data)
    req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


class Uplink(durable_sync.DurableSync):
    def __init__(self, cfg):
        self.cfg = cfg
        self.db = self._open_db(cfg.db_path)
        self.backoff = 1.0
        self.self_mxids = set()   # refreshed at the top of every reconcile()
        self._last_sourceless = None  # change-detector for the sourceless-share warning
        self._last_reconcile = float("-inf")    # monotonic-enough throttle for reconcile()
        # D2-11: auto-send is suspended until refresh_direct_send_binding()
        # (called at the top of ensure_proposal_rooms) says otherwise.
        self._direct_suspended = True
        # The rooms.invite section of reconcile's full /sync, handed to the
        # invites stage that runs right after it. One snapshot, one pass.
        self._last_invites = None
        self._invite_ack_logged = False   # the "waiting for the confirm" line, once

    def crm_local_once(self):
        """Local privacy controls remain available with the organization offline."""
        self._crm_control_healthy = False
        control = getattr(self, "_crm_control", None)
        if control is None:
            root = os.path.abspath(os.path.join(BASE, "..", ".."))
            if root not in sys.path:
                sys.path.insert(0, root)
            from agents.enrich.crm_resolver import ContactRoomReader
            reader = ContactRoomReader(
                contacts_db=self.cfg.contacts_db, local_user_mxid=self.cfg.local_user,
                read_context=lambda: {"owner_mxid": self.cfg.master_user,
                                      "generation": self._crm_control.generation},
                read_room_state=lambda room: self.local("GET", "/_matrix/client/v3/rooms/"
                    + urllib.parse.quote(room, safe="") + "/state", timeout=15),
                read_profiles=self.read_crm_profiles,
                read_contact_policy=self.read_contact_policy,
                read_contact_overrides=self.read_contact_overrides,
                install_root=os.environ.get("BEEPA_INSTALL_ROOT", root))
            self._crm_contact_reader = reader
            from agents.enrich.crm_native_history import NativeHistoryReader
            self._crm_native_history = NativeHistoryReader(room_reader=reader)
            from agents.enrich.crm_provider_history import ProviderHistoryReader
            self._crm_provider_history = ProviderHistoryReader(room_reader=reader)
            control = self._crm_control = crm_control.CRMControl(self,
                lambda binding, owner_mxid, generation: reader.resolve_contact(
                    binding["contact"], binding["contact_version"], owner_mxid, generation),
                batch_enabled=self.cfg.crm_batch_enabled)
        control.refresh(getattr(self, "_conn_state", False))
        control.local_once()
        self._crm_control_healthy = True

    def dispatch_crm_new_chat(self, row, claim, proposal, annotation):
        return self._crm_control.batch.dispatch_new_chat(row, claim, proposal, annotation)

    def read_crm_profiles(self):
        """Permission resolution cannot collapse malformed grouping to empty."""
        try:
            data = self.local("GET", "/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="") + "/account_data/" + CONTACT_PROFILES_TYPE, timeout=15)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return []
            raise
        return data["profiles"] if isinstance(data, dict) and isinstance(data.get("profiles"), list) else None

    def _crm_observation_ready(self):
        control = getattr(self, "_crm_control", None)
        return getattr(self, "_crm_control_healthy", True) is True and (control is None or control.local_ready)

    def crm_master_once(self):
        if not self._crm_observation_ready():
            raise OSError("local-policy-observation-incomplete")
        control = getattr(self, "_crm_control", None)
        if control is not None:
            control.master_once()

    def archive_level(self, room):
        if not self._crm_observation_ready():
            raise OSError("local-policy-observation-incomplete")
        control = getattr(self, "_crm_control", None)
        if control is not None and control.blocks_sharing(room):
            return "private"
        return super().archive_level(room)

    # -- local (read) and master (write) transports -------------------------
    def local(self, method, path, body=None, query=None, timeout=60):
        return _mx(self.cfg.local_hs, self.cfg.local_token, method, path, body, query, timeout)

    def master(self, method, path, body=None, query=None, timeout=60):
        try:
            return _mx(self.cfg.master_hs, self.cfg.master_token, method, path, body, query, timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and not getattr(self, "_recovering", False):
                self._recovering = True
                try:
                    if self.recover_master():
                        # The rejected request could not dispatch under a 401.
                        # A data-epoch transition invalidated its room, so let
                        # the scheduler rebuild instead of retrying a stale URL.
                        raise MasterUnreachable("credentials recovered; reconcile destination")
                finally:
                    self._recovering = False
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise MasterUnreachable(str(e))

    # -- state db -----------------------------------------------------------
    @staticmethod
    def _open_db(path):
        db = sqlite3.connect(path, check_same_thread=False)
        if db.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
            db.close()
            raise ValueError("Uplink database needs a newer application release")
        db.execute(
            "CREATE TABLE IF NOT EXISTS mirror_rooms ("
            "local_room_id TEXT PRIMARY KEY, master_room_id TEXT UNIQUE, "
            "source TEXT, last_synced_pos TEXT)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS event_map ("
            "local_event_id TEXT PRIMARY KEY, master_event_id TEXT)")
        # V2 proposal-pull dedup: master proposal event id -> the local event id
        # we wrote into the local proposals room. Mirrors event_map's role but for
        # the DOWN direction, so a restart/replay never double-posts a proposal.
        db.execute(
            "CREATE TABLE IF NOT EXISTS proposal_map ("
            "master_event_id TEXT PRIMARY KEY, local_event_id TEXT)")
        # §12 phase 5 contact mirror: the per-handle up-direction record — which
        # store version was last mirrored for a handle and under which master
        # state_key. This IS the mirror's memory: each pass diffs the desired
        # shared-and-live set against it (reconcile.plan_contact_mirror); rows
        # are written/deleted only after the master's 2xx. (com.jkali.contact
        # state events are idempotent by state_key, so a replay overwrites
        # rather than duplicates.)
        db.execute(
            "CREATE TABLE IF NOT EXISTS contact_mirror ("
            "source TEXT, network_id TEXT, mirrored_version INTEGER, "
            "master_state_key TEXT, PRIMARY KEY(source, network_id))")
        # Bridge-invite auto-join ledger (the "invites" stage). Three NEW tables,
        # so they belong in this CREATE-IF-NOT-EXISTS block rather than in
        # _migrate_db(): nothing here evolves an existing table's shape, and this
        # block runs for a brand-new AND a pre-existing db alike (SCHEMA_VERSION
        # is only for shape changes — see _migrate_db's docstring).
        # Hash-only, like direct_send_log: a room id names a conversation and a
        # DM portal's name is the contact's name, so neither is ever stored here.
        db.execute(                      # persisted rolling join-rate cap
            "CREATE TABLE IF NOT EXISTS invite_join_log ("
            "ts INTEGER NOT NULL, room_hash TEXT NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS invite_join_log_ts "
                   "ON invite_join_log (ts)")
        db.execute(                      # bounded memo of hard join failures
            "CREATE TABLE IF NOT EXISTS invite_join_failed ("
            "room_hash TEXT PRIMARY KEY, code INTEGER, ts INTEGER, "
            "attempts INTEGER, next_attempt INTEGER)")
        db.execute(                      # which rooms THIS daemon joined
            "CREATE TABLE IF NOT EXISTS daemon_joined ("
            "room_hash TEXT PRIMARY KEY, ts INTEGER)")
        # F7 scheduled send. SEPARATE STORAGE from proposal_map/direct_send_log
        # on purpose: no body and no room id are stored here — a room is named
        # only by its hash, and the body is re-read from the teammate's own
        # event at fire time. `authorship` is written ONCE at arm time and is
        # what routes a row to its own gate+dispatcher ('teammate') or to the
        # unchanged twelve D2 gates ('manager').
        #   state: armed | refuse_pending | cancel_pending | attempted   (live)
        #          sent | held | refused | ambiguous | cancelled         (terminal)
        db.execute(
            "CREATE TABLE IF NOT EXISTS scheduled_sends ("
            "event_id TEXT PRIMARY KEY, room_hash TEXT NOT NULL, send_at INTEGER NOT NULL, "
            "origin_ts INTEGER NOT NULL, state TEXT NOT NULL, reason TEXT, "
            "outcome_ts INTEGER, authorship TEXT NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS scheduled_sends_due "
                   "ON scheduled_sends (state, send_at)")
        # The non-space, source-ATTRIBUTED room set from the last reconcile
        # pass, hash-only. S-6 reads it: a scheduled send may only target a room
        # the source detector attributes to a bridge source, which is the same
        # bound that keeps a bridge MANAGEMENT room out of the mirror set.
        db.execute(
            "CREATE TABLE IF NOT EXISTS attributed_rooms ("
            "room_hash TEXT PRIMARY KEY, ts INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        db.commit()
        Uplink._migrate_db(db)
        durable_sync.install_schema(db)
        try:
            os.chmod(path, 0o600)  # secrets/state 600 regardless of umask
        except OSError:
            pass
        return db

    @staticmethod
    def _migrate_db(db):
        """Versioned schema migration (sqlite user_version), idempotent.

        The CREATE-IF-NOT-EXISTS block above only ever ADDS tables, so it
        cannot evolve a table that already exists on a teammate's machine.
        Everything that changes an existing shape lives here, guarded by
        `PRAGMA user_version`, and must be safe to run against BOTH a brand-new
        db (just created above) and a pre-existing pre-S3 one.

        v1 (D2/D2b, direct-share-level plan):
          - proposal_map.outcome  — the per-proposal outcome state
            (NULL/'fallback' = ordinary actionable draft in the inbox,
            'attempted' = auto-send dispatched with the result still unknown,
            'sent' = auto-sent + non-actionable record filed, 'ambiguous' =
            post-dispatch failure + labelled record filed). This is what makes
            the intent-before-send ordering (D2.7) durable across a crash.
          - mirror_rooms.stamped_level — the last com.jkali.share_level stamped
            on a mirror, so D2b re-stamps on a change instead of every pass.
          - direct_send_log   — the persisted rolling rate-cap counter (D2.6).
          - direct_send_audit — the durable auto-send audit trail (D2.10).
        Both new tables are hash-only: a room id is stored as room_hash, never
        in the clear, and no message body is ever recorded.

        v3 (F7 scheduled send):
          - direct_send_audit.source — 'direct' (master_event_id names a MASTER
            com.jkali.proposal), 'schedule' (it names a LOCAL
            com.jkali.scheduled_send) or 'manager_schedule' (a manager-timed
            proposal). The column exists because the audit table's
            master_event_id now holds ids from two different homeservers, and a
            reader must be able to tell which.
        """
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        # Column adds are guarded individually: a db created by a LATER
        # schema-init that already has the column must not fail the ALTER.
        for table, column, decl in (("proposal_map", "outcome", "TEXT"),
                                    ("mirror_rooms", "stamped_level", "TEXT"),
                                    ("direct_send_audit", "source", "TEXT")):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                              (table,)).fetchone():
                continue   # created below (or by the init block) with the column present
            cols = {r[1] for r in db.execute("PRAGMA table_info(%s)" % table).fetchall()}
            if column not in cols:
                db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))
        db.execute(
            "CREATE TABLE IF NOT EXISTS direct_send_log ("
            "ts INTEGER NOT NULL, room_hash TEXT NOT NULL)")
        db.execute(
            "CREATE INDEX IF NOT EXISTS direct_send_log_room "
            "ON direct_send_log (room_hash, ts)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS direct_send_audit ("
            "ts INTEGER NOT NULL, master_event_id TEXT, room_hash TEXT, outcome TEXT, "
            "source TEXT)")
        db.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)  # int constant, not input
        db.commit()

    def meta_get(self, k, default=None):
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def meta_set(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO meta (k,v) VALUES (?,?)", (k, v))
        self.db.commit()

    def mirror_for(self, local_room_id):
        r = self.db.execute(
            "SELECT master_room_id, source, last_synced_pos FROM mirror_rooms "
            "WHERE local_room_id=?", (local_room_id,)).fetchone()
        return r  # (master_room_id, source, last_synced_pos) or None

    def existing_mirror_ids(self):
        return [r[0] for r in self.db.execute(
            "SELECT local_room_id FROM mirror_rooms").fetchall()]

    def mapped_master_event(self, local_event_id):
        r = self.db.execute(
            "SELECT master_event_id FROM event_map WHERE local_event_id=?",
            (local_event_id,)).fetchone()
        return r[0] if r else None

    def mapped_ids_for_room(self, local_room_id):
        # event_map is global-keyed by local event id; membership is what the
        # idempotency filter needs, so a single set lookup suffices.
        return {r[0] for r in self.db.execute(
            "SELECT local_event_id FROM event_map").fetchall()}

    # -- consent ------------------------------------------------------------
    def read_self_mxids(self):
        """The teammate's own ghost mxids from com.jkali.self_identities.

        Mirrors fetchSelfIdentityAccountData() in shared/ui/account-data.js:
        admit only well-formed mxid strings; absent/error -> empty set.
        """
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + SELF_IDENTITIES_TYPE)
        try:
            data = self.local("GET", path)
        except urllib.error.HTTPError:
            return set()
        mxids = data.get("mxids") if isinstance(data, dict) else None
        local_server = self.cfg.local_user.rsplit(":", 1)[-1]
        return {m for m in (mxids if isinstance(mxids, list) else [])
                if isinstance(m, str) and MXID_RE.match(m)
                and m.rsplit(":", 1)[-1] == local_server}

    def read_policy(self):
        """The account share policy, which now carries `default_level`.

        404/ABSENT -> the safe default (global 'private', no sources, and thus
        a 'private' account default): nothing shared unless a level says so.
        ANY OTHER FAILURE PROPAGATES (same shape as read_contact_policy, which
        returns None for the same reason). This is load-bearing now that the
        policy decides rooms: collapsing a transient 500 into "no default"
        would look exactly like "the account holder revoked their default" and
        mass-revoke every defaulted room on one blip. A read we could not
        perform is NOT a revocation — the exception aborts the pass and
        run_stage backs the stage off.
        """
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + consent.SHARE_POLICY_TYPE)
        try:
            data = self.local("GET", path)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            return {"global": "private", "sources": {}}  # absent -> safe default
        return consent.normalize_policy(data)

    def pass_policy(self):
        """The account policy for THIS stage pass, read at most once.

        run_stage() clears the cache at the start of every stage, so a policy
        can never outlive the pass that read it. Every per-write consent
        recheck (durable_sync.archive_level) and the reconcile/ingestion
        resolution go through here, so one pass sees one consistent default
        rather than a per-room race. A non-404 read failure propagates out of
        here exactly as read_policy() raises it: pause, never revoke.
        """
        pol = getattr(self, "_pass_policy", None)
        if pol is None:
            pol = self._pass_policy = self.read_policy()
        return pol

    def read_profiles(self):
        """Return {local_room_id: {'id','displayName','share'}} from account-data.

        Reads com.jkali.contact_profiles and mirrors shared/model/contacts.js
        normalizeProfiles: a room belongs to AT MOST ONE profile (first profile
        wins), unknown share collapses to 'inherit', junk room ids dropped. A
        room with no profile is simply absent from the map. Absent event -> {}.
        """
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + CONTACT_PROFILES_TYPE)
        try:
            data = self.local("GET", path)
        except urllib.error.HTTPError:
            return {}  # absent -> no profiles
        profiles = data.get("profiles") if isinstance(data, dict) else None
        if not isinstance(profiles, list):
            return {}
        out = {}
        seen_ids = set()
        claimed = set()
        for p in profiles:
            if not isinstance(p, dict):
                continue
            pid = p.get("id")
            if not isinstance(pid, str) or not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            dn = p.get("displayName")
            dn = dn if isinstance(dn, str) else ""
            share = p.get("share")
            share = share if share in PROFILE_SHARE_STATES else "inherit"
            rooms = p.get("roomIds")
            if not isinstance(rooms, list):
                continue
            for rid in rooms:
                if not isinstance(rid, str) or not ROOMID_RE.match(rid):
                    continue
                if rid in claimed:
                    continue
                claimed.add(rid)
                out[rid] = {"id": pid, "displayName": dn, "share": share}
        return out

    # -- source detection from a /sync response -----------------------------
    @staticmethod
    def sources_from_sync(sync_data):
        """Map local_room_id -> source_id via source-space m.space.child state.

        A room is attributed to a source when it is a child of a space whose
        m.room.name matches a known bridge label (shared/ui/sources.js). Rooms
        not under any known source space have source None and are left private.
        """
        join = (((sync_data or {}).get("rooms") or {}).get("join")) or {}
        roots, edges = {}, {}
        for rid, room in join.items():
            states = list((room.get("state") or {}).get("events") or []) + list((room.get("timeline") or {}).get("events") or [])
            name, children, is_space = None, {}, False
            for event in states:
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "m.room.name":
                    name = (event.get("content") or {}).get("name")
                elif event.get("type") == "m.room.create":
                    is_space = (event.get("content") or {}).get("type") == "m.space"
                elif event.get("type") == "m.space.child":
                    # A later empty state event removes the earlier edge.
                    children[event.get("state_key")] = bool((event.get("content") or {}).get("via"))
            edges[rid] = [child for child, active in children.items() if active and child in join]
            if is_space and isinstance(name, str):
                for label, sid in SOURCE_LABEL_TO_ID.items():
                    if (name == label if label == "X" else name.startswith(label)):
                        roots[rid] = sid
                        break
        out = {}
        for root, source in roots.items():
            seen, pending = {root}, list(edges.get(root, []))
            while pending:
                child = pending.pop()
                if child in seen or (child in roots and child != root):
                    continue
                seen.add(child)
                out[child] = source
                pending.extend(edges.get(child, []))
        return out

    @staticmethod
    def space_ids_from_sync(sync_data):
        """Every joined room whose m.room.create says it is an m.space.

        sources_from_sync() attributes a source SPACE's children, and some of
        those children are themselves spaces (Discord's "Direct Messages"), so
        attribution alone does not mean "a conversation". F7's S-6 needs that
        distinction, and this is the cheapest honest way to get it: the same
        state+timeline scan sources_from_sync already does.
        """
        join = (((sync_data or {}).get("rooms") or {}).get("join")) or {}
        out = set()
        for rid, room in join.items():
            events = list(((room.get("state") or {}).get("events")) or []) \
                + list(((room.get("timeline") or {}).get("events")) or [])
            for e in events:
                if (isinstance(e, dict) and e.get("type") == "m.room.create"
                        and (e.get("content") or {}).get("type") == "m.space"):
                    out.add(rid)
                    break
        return out

    def persist_attributed_rooms(self, source_of, spaces):
        """F7 fix 6: record this reconcile pass's NON-SPACE attributed rooms.

        Hash-only, and a full replace — reconcile's /sync is the authority, so a
        room that stopped being attributed (its source space was left, the
        bridge renamed it) stops being a legal scheduled-send target on the
        same pass. S-6 reads this table; nothing else does.
        """
        now = int(time.time())
        rows = [(self._room_hash(rid), now) for rid in source_of if rid not in spaces]
        self.db.execute("DELETE FROM attributed_rooms")
        self.db.executemany(
            "INSERT OR REPLACE INTO attributed_rooms (room_hash, ts) VALUES (?,?)", rows)
        self.db.commit()

    def room_is_attributed(self, local_room_id):
        """S-6: is this room in the last reconcile pass's attributed set?"""
        return bool(self.db.execute(
            "SELECT 1 FROM attributed_rooms WHERE room_hash=?",
            (self._room_hash(local_room_id),)).fetchone())

    @staticmethod
    def room_name_from_sync(room):
        """Latest m.room.name from state AND timeline. /sync delivers state only
        up to the start of the timeline window, so a recent rename (e.g. the
        iMessage daemon's contact-name sync) rides in `timeline` — reading only
        `state` returned None and every mirror was created as "conversation".
        Timeline is chronological, so the last hit wins."""
        name = None
        events = ((((room or {}).get("state") or {}).get("events")) or []) \
            + ((((room or {}).get("timeline") or {}).get("events")) or [])
        for e in events:
            if isinstance(e, dict) and e.get("type") == "m.room.name":
                n = (e.get("content") or {}).get("name")
                if isinstance(n, str) and n:
                    name = n
        return name

    # -- reconcile ----------------------------------------------------------
    def full_sync(self):
        """A bounded full /sync of the LOCAL hs: state + account-data + recent."""
        flt = json.dumps({
            # timeline 20 (not 1): /sync partitions state at the timeline start,
            # so recent state events (space-child links, renames) ride in the
            # timeline block; a 1-event window can strand a link in the gap and
            # leave a shared room sourceless. sources_from_sync scans both.
            "room": {"timeline": {"limit": 20}, "state": {"lazy_load_members": False}},
        })
        data = self.local("GET", "/_matrix/client/v3/sync",
                          query={"filter": flt, "timeout": "0"}, timeout=120)
        self.observe_imessage_health(data)
        return data

    # -- invites: accept bridge-created portal invites while the app is shut --
    #
    # The bridges create a room per conversation and INVITE the teammate. Until
    # now only the browser app accepted those, so a new conversation stayed
    # invisible until someone opened the hub. This stage does the same thing,
    # under the SAME predicate (invites.py == apps/user/invites.js), from the
    # daemon.
    #
    # Joining is MEMBERSHIP, not a send and not a share: a joined room has no
    # com.jkali.share_override, so both consent resolvers answer 'private' and
    # nothing is mirrored. See CLAUDE.md for the two consequences that are
    # deliberately accepted (a re-invited portal that still carries an OLD
    # explicit override, and source-space joins making rooms attributable).
    #
    # LOGGING RULE for everything on this path: counts only. Never log
    # m.room.name (a DM portal's name is the contact's name; a source space's
    # name contains the teammate's phone number), never a sender mxid (a ghost
    # mxid embeds a phone number), never a room id. If a per-room line is ever
    # needed, use _room_hash(rid).
    def autojoin_acked(self):
        """FAIL-CLOSED ack gate: has the teammate confirmed auto-join in the app?

        apps/user writes com.jkali.autojoin_ack {ok: true, ts} into LOCAL user
        account-data on the affirmative first-run confirm (and only then). The
        daemon joins nothing until that event says exactly ok is True: any
        error, 404, non-dict content, or ok != True means no. Same shape as
        _direct_send_ack_matches.
        """
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + AUTOJOIN_ACK_TYPE)
        try:
            data = self.local("GET", path)
        except Exception:                          # noqa: BLE001 — fail closed
            return False
        return isinstance(data, dict) and data.get("ok") is True

    def invite_join_under_cap(self, now=None):
        """Is the daemon under the PERSISTED rolling join cap?

        invite_join_log lives in state.db (hash-only), so a join storm cannot be
        reset by crashing the daemon. Expired ticks are pruned on read, which
        keeps the table bounded by the cap itself. Same shape as
        direct_send_under_cap, but global rather than per-room: the thing being
        bounded is the total number of rooms this daemon joins unattended.
        """
        now = int(time.time() if now is None else now)
        cutoff = now - INVITE_JOIN_WINDOW_S
        self.db.execute("DELETE FROM invite_join_log WHERE ts < ?", (cutoff,))
        self.db.commit()
        used = self.db.execute(
            "SELECT COUNT(*) FROM invite_join_log WHERE ts>=?", (cutoff,)).fetchone()[0]
        return used < INVITE_JOIN_HOURLY

    def invite_deferred(self, room_hash, now):
        """True while a memoized hard failure's retry deadline is in the future."""
        row = self.db.execute("SELECT next_attempt FROM invite_join_failed WHERE room_hash=?",
                              (room_hash,)).fetchone()
        return bool(row) and isinstance(row[0], int) and row[0] > now

    def memoize_invite_failure(self, room_hash, code, now):
        """Record a hard (non-429 4xx) join failure with an EXPONENTIAL deadline.

        Never permanent: a withdrawn invite that the bridge reissues, or a
        forbidden room that is later opened, must become joinable again. 429 /
        5xx / transport failures never reach here — they stay plainly
        retryable and back the whole stage off through run_stage.
        """
        row = self.db.execute("SELECT attempts FROM invite_join_failed WHERE room_hash=?",
                              (room_hash,)).fetchone()
        attempts = (row[0] if row and isinstance(row[0], int) else 0) + 1
        delay = (INVITE_RETRY_BACKOFF_S[attempts - 1]
                 if attempts <= len(INVITE_RETRY_BACKOFF_S) else INVITE_RETRY_MAX_S)
        self.db.execute(
            "INSERT OR REPLACE INTO invite_join_failed "
            "(room_hash, code, ts, attempts, next_attempt) VALUES (?,?,?,?,?)",
            (room_hash, int(code), now, attempts, now + delay))
        self.db.commit()

    def join_invites(self):
        """One pass: admit the bridge-identified pending invites and join them."""
        section = self._last_invites
        self._last_invites = None      # one snapshot, one pass: never replayed
        if not section:
            return
        if not self.autojoin_acked():
            if not self._invite_ack_logged:
                self._invite_ack_logged = True
                log.info("invite auto-join waiting for the teammate's confirm in the app")
            return
        self._invite_ack_logged = False
        now = int(time.time())
        # Pre-filter BEFORE the predicate so memoized-failed rooms never consume
        # the examine budget (anti-starvation). Already-joined rooms cannot
        # appear here at all: this is a full /sync's rooms.invite.
        fresh = {}
        deferred = 0
        for rid, entry in section.items():
            if isinstance(rid, str) and self.invite_deferred(self._room_hash(rid), now):
                deferred += 1
                continue
            fresh[rid] = entry
        res = invites.bridge_invites_to_join(
            fresh, INVITE_BOT_MXIDS, self.cfg.local_user, INVITE_SOURCE_SPACES,
            {"maxExamine": INVITE_MAX_EXAMINE, "maxJoins": INVITE_MAX_JOINS})
        deferred += res["overCap"]
        joined = 0
        try:
            for rid in res["join"]:
                if not ROOMID_RE.match(rid):   # server shape re-asserted at the call
                    continue
                if not self.invite_join_under_cap(now):
                    deferred += 1
                    continue
                try:
                    self.local("POST", "/_matrix/client/v3/rooms/"
                               + urllib.parse.quote(rid, safe="") + "/join", {})
                except urllib.error.HTTPError as e:
                    # A 4xx other than 429 will not succeed by retrying soon
                    # (withdrawn invite, forbidden, gone) -> memoize with a
                    # deadline. 429/5xx raise, so run_stage backs the stage off
                    # and honors any Retry-After.
                    if e.code == 429 or not (400 <= e.code < 500):
                        raise
                    self.memoize_invite_failure(self._room_hash(rid), e.code, now)
                    deferred += 1
                    continue
                rh = self._room_hash(rid)
                self.db.execute("INSERT INTO invite_join_log (ts, room_hash) VALUES (?,?)",
                                (now, rh))
                self.db.execute("INSERT OR REPLACE INTO daemon_joined (room_hash, ts) "
                                "VALUES (?,?)", (rh, now))
                self.db.execute("DELETE FROM invite_join_failed WHERE room_hash=?", (rh,))
                self.db.commit()
                joined += 1
        finally:
            # Counts only, and only on change (a steady state of permanently
            # refused invites must not repeat itself every pass).
            counts = (joined, res["refusedNonBridge"], deferred)
            if any(counts) and counts != getattr(self, "_last_invite_counts", None):
                self._last_invite_counts = counts
                log.info("invites: joined=%d refused=%d deferred=%d", *counts)

    # -- D0: one-time migration to explicit per-conversation levels ----------
    def write_share_override(self, local_room_id, state, migrated=False):
        """PUT one room's explicit share level into the teammate's OWN room
        account-data on the LOCAL homeserver (the same event the teammate UI
        writes). `migrated` stamps the content so apps/user can show the
        one-time "review migrated shares" list — converting a revocable
        standing policy into explicit overrides is surfaced, never silent.
        """
        if not isinstance(local_room_id, str) or not ROOMID_RE.match(local_room_id):
            raise ValueError("invalid room id")
        if state not in consent.OVERRIDE_STATES:
            raise ValueError("invalid share level")
        content = {"state": state}
        if migrated:
            content["migrated"] = True
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/rooms/" + urllib.parse.quote(local_room_id, safe="")
                + "/account_data/" + consent.SHARE_OVERRIDE_TYPE)
        self.local("PUT", path, content)

    def write_consent_model_marker(self):
        """Record the consent MODEL VERSION in local user account-data (F7).

        Its presence is what tells apps/user that this daemon no longer honors
        the per-source / global standing policies, so the UI can stop offering
        controls it would not honor. Written only after the migration pass has
        materialized every inherited share.
        """
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + consent.CONSENT_MODEL_TYPE)
        self.local("PUT", path, {"version": consent.CONSENT_MODEL_EXPLICIT})

    MODEL_MARKER_META = "consent_model_written"

    def ensure_consent_model_marker(self):
        """Keep com.jkali.consent_model at the CURRENT model version.

        The D0 migration flag is one-shot, so a LATER model bump (3: per-room
        override, else the account default) would otherwise never reach an
        already-migrated install and its UI would wait forever for a daemon
        that had in fact already updated. Written once per version, tracked in
        state.db; a failed PUT raises and the next pass retries.
        """
        want = str(consent.CONSENT_MODEL_EXPLICIT)
        if self.meta_get(self.MODEL_MARKER_META) == want:
            return
        self.write_consent_model_marker()
        self.meta_set(self.MODEL_MARKER_META, want)

    def migrate_explicit_levels(self):
        """Materialize standing-policy shares as explicit 'share' overrides.

        Runs at most once per state.db (guarded by the MIGRATED_FLAG meta key)
        and returns {room_id: 'share'} for what it wrote this pass ({} on every
        later pass). ORDERING IS A HARD REQUIREMENT: reconcile() calls this
        BEFORE it resolves anything under the new (explicit-only) resolver, so
        a room kept alive by a standing policy gets its explicit override
        before any deletion is evaluated. This pass itself performs no master
        calls at all and therefore cannot delete a mirror.

        A room is migrated iff ALL of:
          - it is CURRENTLY mirrored (a row in mirror_rooms), and
          - it is still joined and attributable to a known source, and
          - it has no explicit per-room override already (an existing override
            is the teammate's own decision and is never rewritten), and
          - the OLD inherit-semantics resolver says it was shared.

        A failed write aborts the pass WITHOUT setting the flag (the exception
        propagates out of reconcile before any delete_mirror can run), so the
        next pass retries; already-written overrides are simply skipped then.
        """
        if self.meta_get(MIGRATED_FLAG) == "1":
            self.ensure_consent_model_marker()
            return {}
        sync_data = self.full_sync()
        policy = self.pass_policy()
        overrides = consent.overrides_from_sync(sync_data)
        source_of = self.sources_from_sync(sync_data)
        profile_of = self.read_profiles()
        join = (((sync_data or {}).get("rooms") or {}).get("join")) or {}
        written = {}
        for rid in sorted(self.existing_mirror_ids()):
            if rid in overrides:
                continue          # already an explicit level — never rewritten
            if rid not in join:
                continue          # no longer joined: nothing to preserve
            src = source_of.get(rid)
            if not src:
                continue          # unattributable: the old resolver skipped it too
            convo = {"id": rid, "sourceId": src,
                     "sourceLabel": SOURCE_ID_TO_LABEL.get(src, src)}
            prof = profile_of.get(rid)
            profile_arg = ({"displayName": prof["displayName"], "share": prof["share"]}
                           if prof else None)
            if not legacy_effective_shared(convo, policy, None, profile_arg):
                continue
            self.write_share_override(rid, "share", migrated=True)
            written[rid] = "share"
        self.ensure_consent_model_marker()
        self.meta_set(MIGRATED_FLAG, "1")   # flag LAST: the pass is idempotent
        log.info("consent model 2 (explicit levels): materialized %d inherited "
                 "share(s) as explicit overrides", len(written))
        return written

    def desired_shared(self, sync_data, extra_overrides=None):
        """Return (desired {room_id: level}, source_of, join, profile_of).

        Sharing is EXPLICIT-ONLY (D1): only the per-conversation override
        decides. D2b: the map carries the per-room LEVEL ('private'|'share'|
        'direct') rather than a bool, so reconcile() can stamp
        com.jkali.share_level on the mirror; the mirroring decision itself is
        unchanged and still goes through consent — level_is_shared(level) is
        exactly consent.effective_shared()'s answer for the same override.
        profile_of is still returned because create_mirror stamps a shared
        contact profile onto the mirror room for grouping on the master — it no
        longer affects the share decision.

        extra_overrides is the map D0's migration just wrote; merging it makes
        this pass independent of whether the /sync snapshot below already
        reflects those brand-new account-data events.

        A room with NO explicit override now takes the ACCOUNT DEFAULT
        (share_policy.default_level, absent => 'private'), so this pass reads
        the policy through pass_policy() — one read for the whole stage, and a
        non-404 read failure aborts it rather than fabricating "no default"
        and mass-revoking every defaulted room.
        """
        if not self._crm_observation_ready():
            raise OSError("local-policy-observation-incomplete")
        control = getattr(self, "_crm_control", None)
        policy = self.pass_policy()
        overrides = consent.overrides_from_sync(sync_data)
        if extra_overrides:
            overrides.update(extra_overrides)
        source_of = self.sources_from_sync(sync_data)
        profile_of = self.read_profiles()
        join = (((sync_data or {}).get("rooms") or {}).get("join")) or {}
        desired = {}
        for rid in join:
            src = source_of.get(rid)
            if not src:
                continue  # not a bridged conversation room -> never shared
            convo = {"id": rid, "sourceId": src, "sourceLabel": SOURCE_ID_TO_LABEL.get(src, src)}
            prof = profile_of.get(rid)
            profile_arg = ({"displayName": prof["displayName"], "share": prof["share"]}
                           if prof else None)
            override = overrides.get(rid)
            # The authorization answer stays consent.effective_shared()'s; the
            # level is only carried alongside it for the D2b stamp. If the two
            # ever disagreed we keep the RESOLVER's answer and record private,
            # so a stamp can never widen what is mirrored.
            level = consent.resolved_level(override, policy)
            if not consent.effective_shared(convo, policy, override, profile_arg):
                level = "private"
            if control is not None and control.blocks_sharing(rid):
                level = "private"
            desired[rid] = level
        # Visibility (pm_mng-es1): a per-room share level the source detector
        # cannot attribute is a consent decision this daemon cannot honor — say
        # so instead of silently skipping. Only on change, so the loop does not
        # repeat itself every pass.
        sourceless = sorted(rid for rid, st in overrides.items()
                            if st in ("share", "direct") and rid in join
                            and not source_of.get(rid))
        if sourceless != self._last_sourceless:
            self._last_sourceless = sourceless
            if sourceless:
                log.warning("shared-but-sourceless (will NOT mirror): %s",
                            ", ".join(sourceless))
        return desired, source_of, join, profile_of

    def reconcile(self):
        # Refresh once per pass; _forward_message (backfill + tail) reads it.
        self.self_mxids = self.read_self_mxids()
        # D0 ordering invariant: the explicit-levels migration completes (and
        # sets its flag) BEFORE anything is resolved under the new resolver, so
        # no delete_mirror can ever run against a not-yet-materialized standing
        # share. No-op on every pass after the first.
        migrated = self.migrate_explicit_levels()
        sync_data = self.full_sync()
        # Hand this pass's rooms.invite to the "invites" stage, which the run()
        # loop calls immediately after this one. It needs a FULL /sync:
        # tail_once's incremental stream delivers each invite exactly once and
        # advances sync_since unconditionally, so an invite deferred by a cap or
        # a transient error would be lost there, not retried.
        self._last_invites = (((sync_data or {}).get("rooms") or {}).get("invite")) or {}
        desired, source_of, join, profile_of = self.desired_shared(sync_data, migrated)
        # F7 S-6's target set. Persisted from the SAME snapshot the mirroring
        # decision uses, and independent of consent: a scheduled send is the
        # teammate's own message, so attribution (not sharing) is its bound.
        self.persist_attributed_rooms(source_of, self.space_ids_from_sync(sync_data))
        for rid in self.existing_mirror_ids():
            if self.mirror_status(rid) == "revoking":
                desired[rid] = "private"
        plan = reconcile.reconcile_decisions(desired, self.existing_mirror_ids())
        log.info("reconcile: create=%d delete=%d keep=%d",
                 len(plan["create"]), len(plan["delete"]), len(plan["keep"]))
        for rid in plan["delete"]:
            self.mark_revoking(rid)
        # Use the same bounded scheduler here: reconciliation must not bypass
        # a room's persisted retry deadline (including server rate limits).
        self.retry_revocations()
        for rid in plan["create"]:
            try:
                # Stamp the mirror with the profile ONLY when the room is a member
                # of a SHARED profile (share=='share') — that is what groups a
                # person's threads on the master. A profile set to private/inherit
                # never mirrors via the profile level, so it never stamps.
                prof = profile_of.get(rid)
                stamp = ({"id": prof["id"], "displayName": prof["displayName"]}
                         if prof and prof.get("share") == "share" else None)
                self.create_mirror(rid, source_of.get(rid),
                                   self.room_name_from_sync(join.get(rid)), stamp,
                                   desired.get(rid))
            except MasterUnreachable:
                raise
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    raise  # scheduler must honor server Retry-After
                log.warning("create_mirror %s failed: %s", rid, e)
        # D2b: re-stamp com.jkali.share_level on KEPT mirrors whose level
        # flipped in either direction (share <-> direct), plus the one-time
        # backfill of mirrors created before this stamp existed. A pure diff
        # against the last stamped level in state.db, so a steady state writes
        # nothing. The stamp is cosmetic on the master (it only picks the
        # console's affordance label); the authorization for an auto-send is
        # the teammate-side point-read in D2.5, never this state event.
        for rid, level in reconcile.plan_level_restamp(
                desired, self.stamped_levels(), plan["keep"]):
            try:
                self.stamp_share_level(rid, level)
            except MasterUnreachable:
                raise
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    raise  # scheduler must honor server Retry-After
                log.warning("share_level re-stamp %s failed: %s", rid, e)
        # Keep kept mirrors' names in step with the local rooms (contact names
        # arrive late; mirrors created before them said "conversation" forever).
        for rid in plan["keep"]:
            try:
                self.sync_mirror_name(rid, self.room_name_from_sync(join.get(rid)))
            except MasterUnreachable:
                raise
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    raise  # scheduler must honor server Retry-After
                log.warning("mirror rename %s failed: %s", rid, e)
        # Backfill/tail every kept + freshly-created room.
        for rid in sorted(set(plan["create"]) | set(plan["keep"])):
            self.sync_room(rid)
            # Full snapshots reseed existing receipts after an upgrade or a
            # new mirror generation, even if nobody produces another receipt.
            row = self.mirror_for(rid)
            if row and desired.get(rid) in ("share", "direct"):
                state = read_state_from_room(join.get(rid),
                                             set(self.self_mxids) | {self.cfg.local_user}, SOURCE_BOT_MXIDS)
                state = native_read.observe(self, rid, row[0], join.get(rid), state)
                self._queue_read_state(rid, row[0], state)
                self.queue_message_receipts(rid, row[0], join.get(rid))

    # -- mirror lifecycle ---------------------------------------------------
    def stamped_levels(self):
        """{local_room_id: last-stamped com.jkali.share_level} from state.db."""
        return {r[0]: r[1] for r in self.db.execute(
            "SELECT local_room_id, stamped_level FROM mirror_rooms").fetchall()}

    def stamp_share_level(self, local_room_id, level):
        """PUT the D2b com.jkali.share_level state event on this room's mirror.

        Refuses anything but the two sharing levels (a 'private' room has no
        mirror to stamp) and records the new level in state.db only AFTER the
        master's 2xx — an outage raises MasterUnreachable first, so the next
        pass simply re-plans the same re-stamp.
        """
        if level not in reconcile.SHARE_LEVELS:
            raise ValueError("invalid share level")
        row = self.mirror_for(local_room_id)
        if not row:
            return
        master_room_id = row[0]
        self.master("PUT", "/_matrix/client/v3/rooms/"
                    + urllib.parse.quote(master_room_id, safe="")
                    # empty state_key: the CS-API spells that as the two-segment
                    # form (no trailing slash), same as an m.room.topic PUT.
                    + "/state/" + SHARE_LEVEL_TYPE, {"level": level})
        self.db.execute("UPDATE mirror_rooms SET stamped_level=? WHERE local_room_id=?",
                        (level, local_room_id))
        self.db.commit()
        log.info("share_level stamp %s -> %s", local_room_id, level)

    def sync_mirror_name(self, local_room_id, name):
        """Keep a kept mirror's m.room.name in step with the local room's.

        Same diff pattern as stamp_share_level: last-pushed name tracked in
        state.db meta ('mname:<local_room_id>'), a master PUT only on change,
        recorded only after the 2xx. Without this, a mirror created before the
        local room got its contact name (or created as "conversation" by the
        old state-only name read) kept the stale name forever. Names are never
        logged (hash-only discipline)."""
        if not isinstance(name, str) or not name:
            return
        if self.meta_get("mname:" + local_room_id) == name:
            return
        row = self.mirror_for(local_room_id)
        if not row:
            return
        master_room_id = row[0]
        self.master("PUT", "/_matrix/client/v3/rooms/"
                    + urllib.parse.quote(master_room_id, safe="")
                    + "/state/m.room.name", {"name": name})
        self.meta_set("mname:" + local_room_id, name)
        log.info("mirror renamed %s", local_room_id)

    def create_mirror(self, local_room_id, source, name, profile=None, level=None):
        """Create a mirror room on MASTER, add to space, tag source, invite mgr.

        profile (when the room is a member of a SHARED contact profile) is
        {'id','displayName'} and is stamped as a com.jkali.profile state event so
        the master app can group this person's threads across platforms.
        level (D2b) is the room's share level ('share'|'direct'); it is stamped
        as com.jkali.share_level at creation and recorded in state.db so
        reconcile only re-PUTs it when it actually changes. An unrecognized
        level degrades to 'share' — under-promise: the master console then
        labels its affordance "Propose", never "Send".
        """
        cfg = self.cfg
        if not self.active_link_for_dispatch() or self.archive_level(local_room_id) not in reconcile.SHARE_LEVELS:
            return None
        level = level if level in reconcile.SHARE_LEVELS else "share"
        existing = self.mirror_for(local_room_id)
        if existing:
            self.sync_room(local_room_id)
            return existing[0]
        intent = self.db.execute("SELECT generation,status FROM mirror_lifecycle WHERE local_room_id=?", (local_room_id,)).fetchone()
        generation = intent[0] if intent else __import__('uuid').uuid4().hex
        self.db.execute("INSERT OR IGNORE INTO mirror_lifecycle(local_room_id,generation,status) VALUES (?,?,'allocating')", (local_room_id, generation))
        self.db.commit()
        alias_name = "beepa_mirror_" + generation
        alias = "#" + alias_name + ":" + self._server_name(cfg.master_user)
        adopted = None
        if intent:
            try:
                adopted = self.master("GET", "/_matrix/client/v3/directory/room/" + urllib.parse.quote(alias, safe=""))["room_id"]
                marker = self.master("GET", "/_matrix/client/v3/rooms/" + urllib.parse.quote(adopted, safe="") + "/state/com.beepa.mirror_generation")
                if marker != {"generation": generation, "owner": cfg.master_user, "source_room": local_room_id}:
                    raise ValueError("mirror allocation marker mismatch")
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
        initial_state = [
            {"type": "com.beepa.mirror_generation", "state_key": "", "content": {
                "generation": generation, "owner": cfg.master_user, "source_room": local_room_id}},
            {"type": SOURCE_TAG_TYPE, "state_key": "", "content": {"source": source or "unknown"}},
            {"type": SHARE_LEVEL_TYPE, "state_key": "", "content": {"level": level}},
            {"type": "m.space.parent", "state_key": cfg.master_space,
             "content": {"via": [self._server_name(cfg.master_user)], "canonical": True}},
        ]
        if profile:
            initial_state.append({
                "type": PROFILE_TAG_TYPE, "state_key": "",
                "content": {"id": profile.get("id"),
                            "displayName": profile.get("displayName") or ""},
            })
        body = {
            "name": name or "conversation",
            "room_alias_name": alias_name,
            "preset": "private_chat",
            "invite": [cfg.manager_mxid],
            "creation_content": {"com.jkali.mirror_of": local_room_id},
            "initial_state": initial_state,
            # Read-only enforcement (§8.3): owner writes (100), events_default 50,
            # manager pinned to 0 -> manager can read, cannot send.
            "power_level_content_override": {
                "users": {cfg.master_user: 100, cfg.manager_mxid: 0},
                "events_default": 50,
                "invite": 100, "kick": 100, "ban": 100, "redact": 100,
                "state_default": 100,
            },
        }
        master_room_id = adopted or self.master("POST", "/_matrix/client/v3/createRoom", body)["room_id"]
        # Commit allocation before any space-link request can fail.
        self.db.execute("INSERT INTO mirror_rooms (local_room_id,master_room_id,source,last_synced_pos,stamped_level) VALUES (?,?,?,?,?)",
                        (local_room_id, master_room_id, source, None, level))
        self.db.execute("UPDATE mirror_lifecycle SET status='linking' WHERE local_room_id=?", (local_room_id,))
        self.db.commit()
        self.sync_room(local_room_id)
        return master_room_id

    def delete_mirror(self, local_room_id):
        """Revoke: remove the master copy from the manager's view, drop state.

        A CS-API client cannot purge a room server-side (that needs the Synapse
        admin API). It CAN revoke the manager's access and orphan the room:
        remove the space child, kick the manager, then leave. The durable copy
        stops being reachable by the manager, satisfying §9 revocation. A note is
        logged for the operator's admin-side purge if desired.
        """
        row = self.mirror_for(local_room_id)
        if not row:
            return
        master_room_id, _, _ = row
        self.mark_revoking(local_room_id)
        cfg = self.cfg
        step = self.db.execute("SELECT revoke_step FROM mirror_lifecycle WHERE local_room_id=?", (local_room_id,)).fetchone()[0]
        operations = [
            ("PUT", "/_matrix/client/v3/rooms/" + urllib.parse.quote(cfg.master_space, safe="")
             + "/state/m.space.child/" + urllib.parse.quote(master_room_id, safe=""), {}),
            ("POST", "/_matrix/client/v3/rooms/" + urllib.parse.quote(master_room_id, safe="") + "/kick",
             {"user_id": cfg.manager_mxid, "reason": "unshared"}),
            ("POST", "/_matrix/client/v3/rooms/" + urllib.parse.quote(master_room_id, safe="") + "/leave", {}),
        ]
        for index in range(step, len(operations)):
            method, path, body = operations[index]
            try:
                self.master(method, path, body)
            except urllib.error.HTTPError as exc:
                # Kicking an already-departed manager is an idempotent success,
                # but an arbitrary 403/404 is NOT evidence of successful cleanup.
                if index == 2 and exc.code in (403, 404):
                    joined = self.master("GET", "/_matrix/client/v3/joined_rooms").get("joined_rooms", [])
                    if master_room_id in joined:
                        raise
                    self.db.execute("UPDATE mirror_lifecycle SET revoke_step=3 WHERE local_room_id=?", (local_room_id,))
                    self.db.commit()
                    continue
                if index != 1 or exc.code not in (403, 404):
                    raise
                state = self.master("GET", "/_matrix/client/v3/rooms/" + urllib.parse.quote(master_room_id, safe="")
                                    + "/state/m.room.member/" + urllib.parse.quote(cfg.manager_mxid, safe=""))
                if state.get("membership") not in ("leave", "ban"):
                    raise
            self.db.execute("UPDATE mirror_lifecycle SET revoke_step=? WHERE local_room_id=?", (index + 1, local_room_id))
            self.db.commit()
        self.db.execute("DELETE FROM mirror_rooms WHERE local_room_id=?", (local_room_id,))
        self.db.execute("DELETE FROM mirror_lifecycle WHERE local_room_id=?", (local_room_id,))
        self.db.execute("DELETE FROM legacy_mirrors WHERE master_room_id=?", (master_room_id,))
        self.db.execute("DELETE FROM meta WHERE k=?", ("mname:" + local_room_id,))
        self.db.commit()
        log.info("mirror access revoked; historical copies may remain on the master")

    # -- backfill + tail ----------------------------------------------------
    def backfill(self, local_room_id, master_room_id):
        """Schedule all retained history; discovery/delivery are restartable."""
        self.schedule_history(local_room_id, master_room_id)

    def sync_room(self, local_room_id):
        row = self.mirror_for(local_room_id)
        if not row or self.mirror_status(local_room_id) == "revoking":
            return
        if self.mirror_status(local_room_id) == "linking":
            self.master("PUT", "/_matrix/client/v3/rooms/" + urllib.parse.quote(self.cfg.master_space, safe="")
                        + "/state/m.space.child/" + urllib.parse.quote(row[0], safe=""),
                        {"via": [self._server_name(self.cfg.master_user)]})
            self.db.execute("UPDATE mirror_lifecycle SET status='history' WHERE local_room_id=?", (local_room_id,))
            self.db.commit()
        self.backfill(local_room_id, row[0])

    def _set_watermark(self, local_room_id, pos):
        self.db.execute("UPDATE mirror_rooms SET last_synced_pos=? WHERE local_room_id=?",
                        (pos, local_room_id))
        self.db.commit()

    def forward_events(self, local_room_id, master_room_id, events):
        """Forward a list of local timeline events to the mirror room, in order.

        Idempotent: events already in event_map are skipped (no dup on replay).
        Preserves com.jkali.from_me, com.jkali.origin_ts, source, and the origin
        sender display name. Returns the count actually posted. Raises
        MasterUnreachable (via self.master) without advancing anything on a
        transport failure, so the caller buffers + retries.
        """
        row = self.mirror_for(local_room_id)
        source = row[1] if row else None
        if self.mirror_status(local_room_id) == "revoking" or self.meta_get("link_disabled") == "1":
            return 0
        mapped = {e.get("event_id") for e in events if isinstance(e, dict)
                  and self.delivery_for(master_room_id, e.get("event_id"))}
        order = [e.get("event_id") for e in events if isinstance(e, dict)]
        todo = set(reconcile.select_new_events(order, mapped))
        posted = 0
        for e in events:
            if not isinstance(e, dict):
                continue
            eid = e.get("event_id")
            if eid not in todo:
                continue
            # Fresh point-read before EACH event dispatch, not just before a
            # potentially long history page. The resolver remains authoritative.
            if not self.active_link_for_dispatch():
                break
            if self.archive_level(local_room_id) not in ("share", "direct"):
                self.mark_revoking(local_room_id)
                break
            etype = e.get("type")
            if etype == "m.room.message":
                self._forward_message(local_room_id, master_room_id, source, e)
                posted += 1
            elif etype == "m.room.redaction":
                self._forward_redaction(master_room_id, e)
                posted += 1
            todo.discard(eid)
        return posted

    def _member_profile(self, local_room_id, sender):
        """(displayname, avatar_url) from local member state; (sender, None) on failure."""
        try:
            res = self.local("GET", "/_matrix/client/v3/rooms/"
                             + urllib.parse.quote(local_room_id, safe="")
                             + "/state/m.room.member/" + urllib.parse.quote(sender, safe=""))
            name = res.get("displayname") or sender
            avatar = res.get("avatar_url")
            return name, (avatar if isinstance(avatar, str) and MXC_RE.match(avatar) else None)
        except urllib.error.HTTPError:
            return sender, None

    def _display_name(self, local_room_id, sender):
        """Best-effort origin sender display name from local room member state."""
        return self._member_profile(local_room_id, sender)[0]

    def _master_avatar_for(self, local_mxc, local_room_id):
        """Re-upload an avatar once per local mxc (meta-cached) -> master mxc or None.

        F13b: failures are cached too (sentinel "-"), so an unfetchable or
        oversized avatar costs ONE attempt per mxc, not one per message. A new
        avatar is a new mxc and therefore a new key.
        """
        key = "avatar:" + local_mxc
        cached = self.meta_get(key)
        if cached == "-":
            return None
        if cached:
            return cached
        new_uri = self._reupload_media({"url": local_mxc, "msgtype": "m.image"}, local_room_id)
        self.meta_set(key, new_uri or "-")
        return new_uri

    # -- media re-upload (v1.5) ---------------------------------------------
    @staticmethod
    def _http_bytes(base, token, method, path, query=None, data=None,
                    content_type=None, timeout=180, max_bytes=None):
        """A raw (non-JSON) client-server call for the media API.

        Returns (body_bytes, response_content_type). When max_bytes is set and the
        response body exceeds it, raises ValueError so the caller falls back to a
        placeholder instead of buffering an oversized blob into memory.
        """
        url = base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, method=method, data=data)
        req.add_header("Authorization", "Bearer " + token)
        if content_type:
            req.add_header("Content-Type", content_type)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if max_bytes is not None:
                body = r.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise ValueError("media body exceeds %d bytes" % max_bytes)
            else:
                body = r.read()
            return body, r.headers.get("Content-Type")

    def _reupload_media(self, content, local_room_id=None):
        """Download the media in `content` from LOCAL, re-upload to MASTER.

        Returns a NEW master mxc string on success, or None to signal the caller
        to fall back to the v1 placeholder. Any failure (bad/missing/encrypted
        mxc, over the size cap, download or upload error, or the master being
        unreachable) returns None; on a true master outage the subsequent message
        PUT will independently raise MasterUnreachable and roll the whole forward
        back, so a placeholder is never durably committed in that case.
        """
        self._media_retryable = False
        url = content.get("url")
        if not isinstance(url, str):
            return None                      # encrypted media carries `file`, not `url`
        m = MXC_RE.match(url)
        if not m:
            return None
        server, media_id = m.group(1), m.group(2)
        info = content.get("info") if isinstance(content.get("info"), dict) else {}
        declared = info.get("size")
        if isinstance(declared, int) and declared > self.cfg.media_max:
            return None                      # size guard by declared size: skip download
        try:
            dl_path = ("/_matrix/client/v1/media/download/"
                       + urllib.parse.quote(server, safe="")
                       + "/" + urllib.parse.quote(media_id, safe=""))
            data, ctype = self._http_bytes(
                self.cfg.local_hs, self.cfg.local_token, "GET", dl_path,
                timeout=15, max_bytes=self.cfg.media_max)
            if not data:
                return None
            up_ctype = (info.get("mimetype") if isinstance(info.get("mimetype"), str)
                        else None) or ctype or "application/octet-stream"
            filename = content.get("body") if isinstance(content.get("body"), str) else "file"
            if local_room_id and (not self.active_link_for_dispatch() or self.archive_level(local_room_id) not in ("share", "direct")):
                return None
            body, _ = self._http_bytes(
                self.cfg.master_hs, self.cfg.master_token, "POST",
                "/_matrix/media/v3/upload", query={"filename": filename},
                data=data, content_type=up_ctype, timeout=15)
            res = json.loads(body) if body else {}
            new_uri = res.get("content_uri")
            if isinstance(new_uri, str) and MXC_RE.match(new_uri):
                return new_uri
            return None
        except Exception as e:                # noqa: BLE001 — any failure -> placeholder
            self._media_retryable = (not isinstance(e, (ValueError, urllib.error.HTTPError))
                                     or isinstance(e, urllib.error.HTTPError) and (e.code == 429 or e.code >= 500))
            log.warning("media re-upload failed (%s); placeholder with tracked retry=%s", type(e).__name__, self._media_retryable)
            return None

    def timestamp_event(self, local_room_id, source, ev):
        """Overlay an authorized local history repair; never alter send gates."""
        content = ev.get('content') or {}
        if source != 'imessage' or (content.get(TS_SOURCE) == 'imessage' and valid_ts(content.get(ORIGIN_TS))):
            return ev
        try:
            correction = self.local('GET', '/_matrix/client/v3/rooms/' + urllib.parse.quote(local_room_id, safe='')
                + '/state/' + CORRECTION_TYPE + '/' + urllib.parse.quote(ev.get('event_id') or '', safe=''))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            return ev
        if (correction.get('version') == 1 and correction.get('source') == 'imessage'
                and valid_ts(correction.get('origin_ts'))):
            return dict(ev, content=dict(content, **{ORIGIN_TS: correction['origin_ts'], TS_SOURCE: 'imessage'}))
        return ev

    def _forward_message(self, local_room_id, master_room_id, source, ev):
        ev = self.timestamp_event(local_room_id, source, ev)
        content = dict(ev.get("content") or {})
        sender = ev.get("sender") or ""
        rel = content.get("m.relates_to") or {}
        replacement_target = None
        # Edit: an m.replace targeting a mapped local event -> edit the mirror.
        if rel.get("rel_type") == "m.replace":
            target_local = rel.get("event_id")
            master_target = self.delivery_for(master_room_id, target_local)
            if master_target:
                replacement_target = master_target
                replacement = content.get("m.new_content")
                content = dict(replacement) if isinstance(replacement, dict) else dict(content)
                content["m.relates_to"] = {"rel_type": "m.replace", "event_id": master_target}
        content.pop("m.new_content", None)
        # Metadata the master app renders by (§8.2). from_me: the teammate's
        # own account OR one of their attested bridge ghosts (see
        # SELF_IDENTITIES_TYPE above) — phone-sent messages carry the ghost.
        content[FROM_ME_KEY] = (sender == self.cfg.local_user
                                or sender in self.self_mxids
                                or (source == "imessage" and sender == getattr(self.cfg, "imessage_bot", None)
                                    and content.get(FROM_ME_KEY) is True))
        # F12: provenance stamps are OURS. A remote party / bridge can put these
        # keys in their own content; strip anything we did not stamp ourselves,
        # and keep the teammate-authored ones only on a message the from_me gate
        # owns.
        content.pop(ORIGIN_AVATAR_KEY, None)
        # F0 hop stamp (read-only diagnostics): when the local hs accepted the
        # event and when this daemon forwarded it; the master adds its own
        # origin_server_ts. Ours alone — any inbound copy is replaced.
        content[HOPS_KEY] = {"local_ts": ev.get("origin_server_ts"), "uplink_ts": int(time.time() * 1000)}
        if content.get(FROM_ME_KEY) is not True:
            content.pop(FROM_PROPOSAL_KEY, None)
            content.pop(AUTO_SENT_FROM_PROPOSAL_KEY, None)
        stamp_timestamp(content, ev)
        content[SOURCE_KEY] = source or "unknown"
        name, avatar = self._member_profile(local_room_id, sender)
        content[ORIGIN_SENDER_KEY] = name
        # F13d: this _reupload_media call MUST stay before the media block below —
        # that block resets _media_retryable on entry, so the media_retry insert
        # reads the media call's flag, not this one's. Do not reorder.
        if avatar:
            master_avatar = self._master_avatar_for(avatar, local_room_id)
            if master_avatar:
                content[ORIGIN_AVATAR_KEY] = master_avatar
        # Media (v1.5): re-upload the blob from LOCAL to the MASTER media store and
        # post the NEW master mxc + preserved info/filename metadata. On ANY failure
        # (bad/encrypted mxc, over UPLINK_MEDIA_MAX, download/upload error) fall back
        # to the v1 placeholder — never drop or block the message.
        mt = content.get("msgtype")
        if mt in MEDIA_MSGTYPES:
            new_uri = self._reupload_media(content, local_room_id)
            if new_uri:
                content["url"] = new_uri            # swap local mxc -> master mxc
                content.pop("file", None)           # never carry a local encrypted ref
                content[MEDIA_PLACEHOLDER_KEY] = False
                # body / info / filename preserved as-is (metadata the renderer reads).
            else:
                content = {k: v for k, v in content.items() if k not in ("url", "file", "info")}
                content["body"] = MEDIA_LABELS[mt]
                content[MEDIA_PLACEHOLDER_KEY] = True
                if getattr(self, "_media_retryable", False):
                    self.db.execute("INSERT OR IGNORE INTO media_retry(master_room_id,local_room_id,local_event_id) VALUES (?,?,?)",
                                    (master_room_id, local_room_id, ev.get("event_id")))
                    self.db.commit()
        if replacement_target:
            # Clients render m.new_content after an edit. It must carry the
            # same trusted metadata and re-uploaded media as the outer event.
            content["m.new_content"] = {k: v for k, v in content.items() if k != "m.relates_to"}
        if not self.active_link_for_dispatch():
            return
        if self.archive_level(local_room_id) not in ("share", "direct"):
            self.mark_revoking(local_room_id)
            return
        self.claim_delivery(master_room_id, ev.get("event_id"))
        txn = urllib.parse.quote(ev.get("event_id"), safe="")
        res = self.master("PUT", "/_matrix/client/v3/rooms/"
                          + urllib.parse.quote(master_room_id, safe="")
                          + "/send/m.room.message/uplink_" + txn, content)
        self.finish_delivery(master_room_id, ev.get("event_id"), res.get("event_id"))

    def _forward_redaction(self, master_room_id, ev):
        target_local = ev.get("redacts") or (ev.get("content") or {}).get("redacts")
        master_target = self.delivery_for(master_room_id, target_local)
        if not master_target:
            return
        self.claim_delivery(master_room_id, ev.get("event_id"))
        txn = urllib.parse.quote(ev.get("event_id"), safe="")
        res = self.master("PUT", "/_matrix/client/v3/rooms/"
                          + urllib.parse.quote(master_room_id, safe="")
                          + "/redact/" + urllib.parse.quote(master_target, safe="")
                          + "/uplinkr_" + txn, {})
        self.finish_delivery(master_room_id, ev.get("event_id"), res.get("event_id"))

    @staticmethod
    def _server_name(mxid):
        return mxid.split(":", 1)[1] if ":" in mxid else mxid

    # -- proposal channel (V2, master -> user, PLAN §2 v2 / §7) -------------
    # Direction is still teammate-initiated outbound: the uplink /syncs the
    # MASTER (as its own scoped account) for manager-authored com.jkali.proposal
    # events and writes each new one DOWN into a DEDICATED LOCAL proposals room.
    # HARD LIMITS enforced here:
    #   - the ONLY local write target is the recorded local proposals room;
    #     a mirror/conversation room is NEVER a target (checked before every PUT);
    #   - the ONLY event type written is com.jkali.proposal — NEVER m.room.message,
    #     so nothing here can ever look like, or become, an outgoing message;
    #   - a proposal is written into the local proposals room as an ordinary
    #     draft the teammate reviews and sends themselves, with ONE exception:
    #     a conversation the teammate has explicitly set to the 'direct' level
    #     auto-sends it (D2) behind _direct_send_gate()'s eleven checks, and
    #     the artifact filed here is then a NON-ACTIONABLE record of that send.
    #     Person-targeted proposals are never auto-sent, and any gate failure
    #     falls back to the ordinary draft.
    def ensure_proposal_rooms(self):
        """Idempotently ensure both proposals rooms exist; record their ids.

        Master proposals room: created as the teammate's own scoped account,
        linked under the teammate's master space, marked com.jkali.proposals, and
        power-leveled so the manager may send ONLY com.jkali.proposal (an
        m.room.message would need events_default 100 the manager does not have) —
        defense in depth mirroring the read-only mirror-room power levels (§8.3).

        Local proposals room: created as the teammate's LOCAL account, marked
        com.jkali.proposals. It is NOT under any bridge source space, so the
        one-way mirror-up never considers it (desired_shared skips sourceless
        rooms) and it is never tailed for forwarding (not in mirror_rooms)."""
        cfg = self.cfg
        # D2-11 FIRST: a master-identity rebinding invalidates the recorded
        # master proposals room (and the watermark + dedup map) before anything
        # below reads them, so a new master/manager gets a fresh room and a
        # cold-start batch rather than inheriting the old identity's state.
        self._direct_suspended = self.refresh_direct_send_binding()
        # Trust the recorded ids once created (no per-loop aliveness probe — that
        # is needless master/local request load every cycle). Rooms are durable;
        # a purged room would surface as a 404 on the next write and be handled.
        mpr = self.meta_get("master_proposals_room")
        if not mpr:
            body = {
                "name": "Proposals",
                "topic": MASTER_PROPOSALS_TOPIC,
                "preset": "private_chat",
                "invite": [cfg.manager_mxid],
                "initial_state": [
                    {"type": PROPOSALS_MARKER, "state_key": "", "content": {}},
                    {"type": "m.space.parent", "state_key": cfg.master_space,
                     "content": {"via": [self._server_name(cfg.master_user)], "canonical": True}},
                ],
                # Manager (PL 50) may send ONLY com.jkali.proposal (required 50).
                # events_default 100 => the manager cannot send m.room.message or
                # any other type. state_default 100 => cannot alter room state.
                "power_level_content_override": {
                    "users": {cfg.master_user: 100, cfg.manager_mxid: 50},
                    "events_default": 100,
                    "events": {PROPOSAL_TYPE: 50},
                    "state_default": 100,
                    "invite": 100, "kick": 100, "ban": 100, "redact": 100,
                },
            }
            res = self.master("POST", "/_matrix/client/v3/createRoom", body)
            mpr = res["room_id"]
            self.master("PUT", "/_matrix/client/v3/rooms/"
                        + urllib.parse.quote(cfg.master_space, safe="")
                        + "/state/m.space.child/" + urllib.parse.quote(mpr, safe=""),
                        {"via": [self._server_name(cfg.master_user)]})
            self.meta_set("master_proposals_room", mpr)
            # A fresh master room invalidates any old proposal watermark.
            self.db.execute("DELETE FROM meta WHERE k='proposal_sync_since'")
            self.db.commit()
            log.info("created master proposals room %s under space %s", mpr, cfg.master_space)

        lpr = self.meta_get("local_proposals_room")
        if not lpr:
            res = self.local("POST", "/_matrix/client/v3/createRoom", {
                "name": "Proposals from manager",
                "topic": LOCAL_PROPOSALS_TOPIC,
                "preset": "private_chat",
                "initial_state": [{"type": PROPOSALS_MARKER, "state_key": "", "content": {}}],
            })
            lpr = res["room_id"]
            self.meta_set("local_proposals_room", lpr)
            log.info("created local proposals room %s", lpr)

        self.refresh_proposal_topics(mpr, lpr)

    def refresh_proposal_topics(self, master_room, local_room):
        """One-time re-PUT of both proposals-room topics after the D2 copy change.

        Topics are only written at createRoom, so an install whose rooms already
        exist would keep asserting the pre-D2 absolute ("nothing here is sent
        automatically") while auto-send is live — the room's own description
        would be lying to the teammate. Guarded by a state.db flag so it happens
        exactly once, and a no-op for freshly created rooms (which already carry
        the new copy).

        An HTTPError is logged and does NOT block the flag: a permission/API
        refusal must not re-attempt forever. MasterUnreachable propagates, so a
        transport outage leaves the flag unset and retries on a later pass.
        """
        if self.meta_get(TOPIC_COPY_FLAG) == "1":
            return
        try:
            self.master("PUT", "/_matrix/client/v3/rooms/"
                        + urllib.parse.quote(master_room, safe="")
                        + "/state/m.room.topic", {"topic": MASTER_PROPOSALS_TOPIC})
        except urllib.error.HTTPError as e:
            log.warning("master proposals topic update failed: %s", e)
        try:
            self.local("PUT", "/_matrix/client/v3/rooms/"
                       + urllib.parse.quote(local_room, safe="")
                       + "/state/m.room.topic", {"topic": LOCAL_PROPOSALS_TOPIC})
        except urllib.error.HTTPError as e:
            log.warning("local proposals topic update failed: %s", e)
        self.meta_set(TOPIC_COPY_FLAG, "1")

    def _sanitize_proposal(self, ev):
        """Whitelist a master proposal event into the local proposal content.

        Thin ev-shaped wrapper around the pure sanitize_proposal_content() so the
        validation logic stays unit-testable without an event envelope. Returns
        None for a malformed proposal (see the helper) so it is recorded as
        handled and never retried."""
        c = ev.get("content") if isinstance(ev.get("content"), dict) else {}
        return sanitize_proposal_content(
            c,
            sender=(ev.get("sender") or ""),
            event_id=ev.get("event_id"),
            origin_ts=ev.get("origin_server_ts"),
        )

    # -- D2: the auto-send exception (direct-share-level plan) ---------------
    # Every gate below is a REFUSAL point: failing any one of them does not drop
    # the proposal, it routes it to the teammate's inbox as the ordinary
    # actionable draft it has always been. The gates are applied in the plan's
    # order (D2.1 .. D2.6, with D2.11's suspension first) so the cheapest and
    # most fundamental identity check runs before any network read.
    IDENTITY_META = "proposal_identity"          # meta: the bound master identity
    SUSPENDED_META = "direct_send_suspended_ts"  # meta: set => auto-send suspended
    # Gates whose failure is the ORDINARY case (a share-level room, a
    # person-targeted proposal, a cold start, a suspended or disabled
    # auto-send). They log at DEBUG; every other gate is a would-be auto-send
    # actively refused and logs at WARNING + writes a durable audit row.
    QUIET_GATES = ("suspended", "disabled", "cold_start", "target", "consent")

    @staticmethod
    def _room_hash(room_id):
        """Pseudonymous room identifier for logs + the rate/audit tables.

        The rate cap and the audit trail must be per-room, but a room id names
        a conversation; state.db and the log therefore only ever hold this
        hash. Never log or store the room id itself on this path.
        """
        return hashlib.sha256((room_id or "").encode("utf-8")).hexdigest()

    def direct_send_identity(self):
        """D2-11: the master identity the proposal state is bound to."""
        return (self.cfg.master_hs or "", self.cfg.master_user or "",
                self.cfg.manager_mxid or "")

    def _write_suspension(self, identity, ts):
        """Write com.jkali.direct_send_suspended into LOCAL user account-data.

        This is the event apps/user's suspensionAffordance() renders and whose
        four fields ackDirectSendSuspension() echoes back verbatim. A failed
        write is logged, not raised: the suspension itself lives in state.db
        (meta), so auto-send stays off whether or not the UI could be told.
        """
        content = {"master_hs": identity[0], "master_user": identity[1],
                   "manager_mxid": identity[2], "ts": ts}
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + DIRECT_SEND_SUSPENDED_TYPE)
        try:
            self.local("PUT", path, content)
        except Exception as e:                    # noqa: BLE001 — never blocks the suspension
            log.warning("could not surface the auto-send suspension to the app: %s", e)

    def _direct_send_ack_matches(self, identity, ts):
        """True iff com.jkali.direct_send_ack matches the CURRENT identity+ts.

        All four fields must match the suspension this daemon currently holds —
        an ack for a previous (or attacker-chosen) identity must not resume
        auto-send for a different one. Any read error, malformed content, or
        mismatch => False (stay suspended).
        """
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + DIRECT_SEND_ACK_TYPE)
        try:
            data = self.local("GET", path)
        except Exception:                         # noqa: BLE001 — fail closed
            return False
        if not isinstance(data, dict):
            return False
        return (data.get("master_hs") == identity[0]
                and data.get("master_user") == identity[1]
                and data.get("manager_mxid") == identity[2]
                and data.get("ts") == ts)

    def refresh_direct_send_binding(self):
        """D2-11: bind proposal state to the master identity; return "suspended?".

        master_proposals_room / proposal_sync_since / proposal_map are only
        meaningful for ONE (master_hs, master_user, manager_mxid) tuple: a
        different master or a different manager mxid is a different authority,
        and reusing the watermark/dedup state across a rebinding would let a
        replacement identity inherit the old one's trust. So any change:
          - invalidates that state (the room id, the watermark and the dedup
            map are dropped, which puts the next pull under D2.3's cold-start
            rule -> the whole first batch routes to the inbox), and
          - SUSPENDS auto-send, writing com.jkali.direct_send_suspended for
            apps/user to surface. Auto-send resumes only once the teammate's
            com.jkali.direct_send_ack matches this exact tuple.
        The FIRST bind on an already-running install (no stored identity) is
        adoption, not a rebinding: nothing changed, so nothing is suspended.
        """
        identity = self.direct_send_identity()
        key = "\n".join(identity)
        stored = self.meta_get(self.IDENTITY_META)
        if stored is None:
            self.meta_set(self.IDENTITY_META, key)
        elif stored != key:
            self.db.execute("DELETE FROM meta WHERE k IN "
                            "('master_proposals_room','proposal_sync_since')")
            # Outcomes are a safety ledger and must survive authority changes.
            self.db.commit()
            ts = int(time.time() * 1000)
            self.meta_set(self.IDENTITY_META, key)
            self.meta_set(self.SUSPENDED_META, str(ts))
            self._write_suspension(identity, ts)
            log.warning("master identity rebinding: proposal state invalidated and "
                        "auto-send SUSPENDED until the teammate re-confirms in the app")
        raw = self.meta_get(self.SUSPENDED_META)
        if not raw:
            return False
        try:
            ts = int(raw)
        except (TypeError, ValueError):
            return True                            # unreadable marker => stay suspended
        if self._direct_send_ack_matches(identity, ts):
            self.db.execute("DELETE FROM meta WHERE k=?", (self.SUSPENDED_META,))
            self.db.commit()
            log.info("master identity re-confirmed by the teammate; auto-send resumed")
            return False
        return True

    def read_room_level(self, local_room_id):
        """D2-5: a FRESH point-read of one room's explicit share level.

        The reconcile pass's cached view can be minutes old, and the whole
        point of `direct` is that it authorizes a send with no human in the
        loop — so the level is re-read from the teammate's own account-data at
        the moment of sending, through the SAME resolver
        (consent.resolved_level) the rest of the system uses. BOTH inputs are
        re-read here: the room override AND the account policy whose
        `default_level` applies when the room has no override.

        ANY failure — bad room id, HTTP error, transport error, junk content,
        an unreadable policy — resolves 'private', never 'direct'. That is the
        opposite of read_policy()'s propagate-on-error rule ON PURPOSE: there,
        a failed read must not REVOKE; here, a failed read must not AUTHORIZE,
        so the policy read sits INSIDE this blanket except.
        """
        if not isinstance(local_room_id, str) or not ROOMID_RE.match(local_room_id):
            return "private"
        if not self._crm_observation_ready():
            return "private"
        control = getattr(self, "_crm_control", None)
        if control is not None and control.blocks_dispatch(local_room_id):
            return "private"
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/rooms/" + urllib.parse.quote(local_room_id, safe="")
                + "/account_data/" + consent.SHARE_OVERRIDE_TYPE)
        try:
            override = self.local("GET", path)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return "private"                   # fail closed
            override = None                        # no override -> the default decides
        except Exception:                          # noqa: BLE001 — fail closed
            return "private"
        try:
            return consent.resolved_level(override, self.read_policy())
        except Exception:                          # noqa: BLE001 — fail closed
            return "private"

    def room_quiet_since(self, local_room_id, since_ts, exempt_own_scheduled=False):
        """D2-12: True iff NO m.room.message in the target room is newer than
        since_ts. The daemon-side twin of the app's draft-retirement rule: a
        proposal the conversation has moved past is never auto-sent (that is
        the double text). FAIL CLOSED — any read error, bad id or junk => False.

        An EMPTY page reads as quiet (a new room); a non-list chunk or any
        error reads as NOT quiet. Reduces the double text to the one-round-trip
        window between this read and the PUT; it cannot eliminate it.

        F7: `exempt_own_scheduled` additionally ignores THIS daemon's own
        scheduled sends (server-stamped sender == local_user AND a string
        com.jkali.from_schedule), exactly as the Direct leg already ignores its
        own auto-sends — a queue of the teammate's own scheduled messages going
        out in order is not the conversation moving on. It is OFF by default,
        and the manager-proposal evaluation NEVER passes it: a manager-timed
        send must still be superseded by anything the teammate scheduled.
        """
        if not isinstance(local_room_id, str) or not ROOMID_RE.match(local_room_id):
            return False
        if not isinstance(since_ts, int) or isinstance(since_ts, bool):
            return False
        try:
            data = self.local("GET", "/_matrix/client/v3/rooms/" + urllib.parse.quote(local_room_id, safe="")
                              + "/messages", query={"dir": "b", "limit": str(SUPERSEDED_SCAN_LIMIT),
                                                    "filter": json.dumps({"types": ["m.room.message"]})})
        except Exception:                          # noqa: BLE001 — fail closed
            return False
        chunk = data.get("chunk") if isinstance(data, dict) else None
        if not isinstance(chunk, list):
            return False
        for e in chunk:
            if not isinstance(e, dict) or e.get("type") != "m.room.message":
                continue
            # This daemon's OWN auto-sends do not mean the conversation moved
            # on — they are the manager's queued suggestions going out in
            # order. Recognised by BOTH the server-stamped sender being this
            # account AND our provenance key; a remote party cannot be
            # local_user on this homeserver, and a message typed by the
            # teammate in the app carries no provenance key, so both still count
            # as activity. Without this, a queue of three suggestions auto-sent
            # only the first (the first send superseded the rest).
            content = e.get("content") if isinstance(e.get("content"), dict) else {}
            if e.get("sender") == self.cfg.local_user and isinstance(content.get(AUTO_SENT_FROM_PROPOSAL_KEY), str):
                continue
            if (exempt_own_scheduled and e.get("sender") == self.cfg.local_user
                    and isinstance(content.get(FROM_SCHEDULE_KEY), str)):
                continue
            ts = e.get("origin_server_ts")
            if isinstance(ts, int) and not isinstance(ts, bool) and ts > since_ts:
                return False
        return True

    def direct_send_under_cap(self, room_hash, now=None):
        """D2-6: is this room under the rolling per-hour auto-send cap?

        The counter lives in state.db (direct_send_log, hash-only), so the cap
        survives KeepAlive restarts — an attacker who can crash the daemon
        cannot reset the budget. Expired ticks are pruned on read, so the table
        stays bounded by the cap itself.
        """
        now = int(time.time() if now is None else now)
        cutoff = now - DIRECT_SEND_WINDOW_S
        self.db.execute("DELETE FROM direct_send_log WHERE ts < ?", (cutoff,))
        self.db.commit()
        used = self.db.execute(
            "SELECT COUNT(*) FROM direct_send_log WHERE room_hash=? AND ts>=?",
            (room_hash, cutoff)).fetchone()[0]
        return used < self.cfg.direct_send_cap

    def _audit_direct_send(self, master_event_id, room_hash, outcome, source="direct"):
        """D2-10 / S-11: durable, hash-only audit row (no body, no room id).

        `source` discriminates WHICH homeserver master_event_id belongs to:
        'direct' = a MASTER com.jkali.proposal, 'schedule' = a LOCAL
        com.jkali.scheduled_send, 'manager_schedule' = a manager-timed proposal.
        """
        self.db.execute(
            "INSERT INTO direct_send_audit (ts, master_event_id, room_hash, outcome, source) "
            "VALUES (?,?,?,?,?)", (int(time.time()), master_event_id, room_hash, outcome, source))
        self.db.commit()

    def _direct_send_gate(self, ev, clean, cold_start, suspended, freshness_anchor_ms=None):
        """Every D2 gate, in order. Returns (body_to_send, failed_gate).

        body_to_send is the SANITIZED text and is non-None only when ALL gates
        passed; otherwise it is None and failed_gate names the first refusal
        (used for the hash-only log line and the audit row). No gate here has a
        side effect except D2-6's prune, so a refusal costs nothing.

        `freshness_anchor_ms` is F7's ONE documented delta and DEFAULTS to the
        event's own origin_server_ts, which makes the ordinary Direct path
        byte-identical to before. A manager-TIMED proposal passes its `send_at`
        instead, so D2-3 bounds the FIRE instant (send_at <= now <
        send_at+10min) rather than the authoring instant. D2-12 is NOT affected:
        it keeps comparing against min(the proposal's own origin_server_ts,
        now_ms), so everything said in the conversation while the suggestion sat
        waiting still supersedes it.
        """
        # D2-11 first, before anything is read: a rebound (or never
        # re-confirmed) master identity cannot send, whatever else is true.
        if suspended:
            return None, "suspended"
        cfg = self.cfg
        if cfg.direct_send_cap <= 0:
            return None, "disabled"               # cap 0 = auto-send switched off
        # D2-1: SERVER-STAMPED sender only. The manager mxid must be configured
        # and must be exactly who the homeserver says authored the event.
        # cfg.master_user — the teammate's OWN scoped master account, which
        # holds PL 100 in that room and could therefore author a proposal — is
        # explicitly refused: it is a mirroring credential, never a send oracle.
        # content's created_by plays no part here (it is pinned cosmetic, F16).
        sender = ev.get("sender")
        if not isinstance(cfg.manager_mxid, str) or not cfg.manager_mxid:
            return None, "sender"
        if not isinstance(sender, str) or sender != cfg.manager_mxid:
            return None, "sender"
        # Reachable only if manager_mxid were ever configured AS the teammate's
        # own master account — a misconfiguration that would otherwise turn the
        # mirroring credential into a send oracle. Refuse it explicitly rather
        # than relying on the check above to be the only thing standing there.
        if cfg.master_user and sender == cfg.master_user:
            return None, "sender"
        # D2-2: send-grade sanitization on top of the field whitelist.
        body = sanitize_send_body(clean.get("body"))
        if body is None:
            return None, "sanitize"
        # D2-3: freshness / replay bound. A cold start (no watermark, or an
        # empty dedup map — e.g. a restored or lost state.db) would otherwise
        # replay up to 100 historical proposals as real sends, so the WHOLE
        # first batch goes to the inbox.
        if cold_start:
            return None, "cold_start"
        ots = ev.get("origin_server_ts")
        if not isinstance(ots, int) or isinstance(ots, bool):
            return None, "freshness"
        now_ms = int(time.time() * 1000)
        if freshness_anchor_ms is None:
            if ots > now_ms + 60000 or (now_ms - ots) > DIRECT_SEND_FRESH_MS:
                return None, "freshness"          # stale, or implausibly future-dated
        else:
            if not isinstance(freshness_anchor_ms, int) or isinstance(freshness_anchor_ms, bool):
                return None, "freshness"
            # F7: no early fire and no late silent fire — the window opens AT
            # send_at (no +60s tolerance) and closes 10 minutes later.
            if not (freshness_anchor_ms <= now_ms
                    < freshness_anchor_ms + DIRECT_SEND_FRESH_MS):
                return None, "freshness"
        # D2-4: POSITIVE target check — the proposal must be room-targeted AND
        # that room must be a member of the mirrored set. A person-targeted
        # (start-new-chat) proposal has no target_room and is NEVER auto-sent;
        # a room outside mirror_rooms (a bridge management room, a random room
        # id from a hostile master) fails membership rather than a denylist.
        target = clean.get("target_room")
        if not isinstance(target, str) or not target:
            return None, "target"
        if not self.mirror_for(target):
            return None, "target"
        # D2-5: fresh consent point-read at send time.
        if self.read_room_level(target) != "direct":
            return None, "consent"
        # D2-6: persisted rolling per-room cap.
        if not self.direct_send_under_cap(self._room_hash(target)):
            return None, "cap"
        # D2-12: conversation quiet since the proposal was made. Any message
        # from anyone (the teammate's own phone reply included) after the
        # proposal supersedes it. F3: this is the only network read among the
        # gates, so it runs LAST — a hostile master cannot amplify local reads
        # past the cheap identity/consent/cap refusals. F5: compare against the
        # proposal time CLAMPED TO NOW — D2-3 tolerates +60s of future-dating,
        # and a future ots would otherwise hide real activity in that window
        # from this gate.
        # F7: D2-12 KEEPS its own anchor — min(ots, now_ms), the proposal's own
        # server stamp clamped to now — even when D2-3's anchor moved to
        # send_at. Freshness is the only documented delta. Using send_at here
        # would make every message between "the manager wrote it" and "it was
        # due" invisible to this gate, which is precisely the double text the
        # gate exists to stop (integration scenario 23).
        if not self.room_quiet_since(target, min(ots, now_ms)):
            return None, "superseded"
        return body, None

    def _auto_send(self, master_event_id, local_room_id, body):
        """D2-7/9/10: send one proposal into the conversation. (outcome, event_id).

        Ordering is the safety property: the 'attempted' outcome and the rate-cap
        tick are COMMITTED BEFORE the PUT, so a crash anywhere after this point
        is recoverable as "may already have been sent" instead of replayable as
        a second send. The transaction id is deterministic
        (autosend_<master_event_id>), so even a retry the homeserver did receive
        is de-duplicated server-side.

        Outcomes:
          'sent'      — the homeserver confirmed; caller files the auto_sent record.
          'ambiguous' — dispatched, result unknown (transport failure, or a 5xx
                        that may have been applied): caller files the labelled
                        "may already have been sent" record, never a plain draft.
          'fallback'  — the homeserver answered 4xx: it refused, nothing was
                        sent, so the caller files the ordinary actionable draft.
        """
        crm = getattr(self, "_crm_batch", None)
        if crm is not None:
            crm.before_send(master_event_id, local_room_id, body)
        room_hash = self._room_hash(local_room_id)
        self.db.execute("INSERT OR REPLACE INTO proposal_map "
                        "(master_event_id, local_event_id, outcome) VALUES (?,?,?)",
                        (master_event_id, None, "attempted"))
        self.db.execute("INSERT INTO direct_send_log (ts, room_hash) VALUES (?,?)",
                        (int(time.time()), room_hash))
        self.db.commit()
        txn = "autosend_" + urllib.parse.quote(master_event_id, safe="")
        content = {"msgtype": "m.text", "body": body,
                   # cosmetic provenance only (F14) — never read by trust logic
                   AUTO_SENT_FROM_PROPOSAL_KEY: master_event_id}
        try:
            res = self.local("PUT", "/_matrix/client/v3/rooms/"
                             + urllib.parse.quote(local_room_id, safe="")
                             + "/send/m.room.message/" + txn, content)
        except urllib.error.HTTPError as e:
            if isinstance(e.code, int) and 400 <= e.code < 500:
                self._audit_direct_send(master_event_id, room_hash, "failed")
                log.warning("direct send refused by the local hs (HTTP %s) room=%s",
                            e.code, room_hash)
                if crm is not None:
                    crm.record_send(master_event_id, "fallback", None, local_room_id)
                return "fallback", None
            self._audit_direct_send(master_event_id, room_hash, "ambiguous")
            log.warning("direct send outcome UNKNOWN (HTTP %s) room=%s", e.code, room_hash)
            if crm is not None:
                crm.record_send(master_event_id, "ambiguous", None, local_room_id)
            return "ambiguous", None
        except Exception as e:                     # noqa: BLE001 — dispatched, unknown
            self._audit_direct_send(master_event_id, room_hash, "ambiguous")
            log.warning("direct send outcome UNKNOWN (%s) room=%s", type(e).__name__, room_hash)
            if crm is not None:
                crm.record_send(master_event_id, "ambiguous", None, local_room_id)
            return "ambiguous", None
        self._audit_direct_send(master_event_id, room_hash, "sent")
        log.info("direct send: 1 proposal auto-sent room=%s", room_hash)
        sent_id = res.get("event_id") if isinstance(res, dict) else None
        if crm is not None:
            crm.record_send(master_event_id, "sent", sent_id, local_room_id)
        return "sent", (sent_id if isinstance(sent_id, str) and sent_id else None)

    def _file_proposal_record(self, local_proposals_room, master_event_id, content, outcome):
        """Write THE one inbox artifact for a proposal and record its outcome.

        Exactly one of these runs per proposal on every path (ordinary draft,
        auto-sent record, ambiguous record), which is what makes "exactly one
        inbox artifact per proposal" true. The event type is still the hardcoded
        com.jkali.proposal literal and the target is still the recorded local
        proposals room — an auto-sent MESSAGE goes to the conversation, never
        here, and this record is never an m.room.message. The txn id is
        unchanged (proposal_<master_event_id>) so a replay is HS-idempotent.
        """
        content = dict(content)
        crm = getattr(self, "_crm_batch", None)
        row = crm.item_for_event(master_event_id) if crm is not None else None
        direct = content.get("com.jkali.send_mode") == "direct" or (row is not None and json.loads(row["item_json"])["route"]["mode"] == "direct_existing")
        if direct:
            content["com.jkali.send_mode"] = "direct"
            if outcome == "fallback":
                outcome = "refused"
                content["com.jkali.direct_refused"] = True
        if crm is not None:
            content = crm.record_artifact(master_event_id, content, outcome)
        res = self.local("PUT", "/_matrix/client/v3/rooms/"
                         + urllib.parse.quote(local_proposals_room, safe="")
                         + "/send/" + PROPOSAL_TYPE + "/proposal_"
                         + urllib.parse.quote(master_event_id, safe=""), content)
        self.db.execute("INSERT OR REPLACE INTO proposal_map "
                        "(master_event_id, local_event_id, outcome) VALUES (?,?,?)",
                        (master_event_id, (res or {}).get("event_id"), outcome))
        self.db.commit()
        if crm is not None:
            crm.record_artifact(master_event_id, content, outcome, (res or {}).get("event_id"))

    def forward_proposals(self, master_room_id, local_proposals_room, events,
                          cold_start=True, suspended=True):
        """Write each NEW master proposal into the local proposals room, once.

        SAFETY: the write target is asserted to be exactly the recorded local
        proposals room (never a mirror/conversation room), and the event type is
        hardcoded com.jkali.proposal (never m.room.message). Idempotent via
        proposal_map. Returns the count of inbox artifacts written.

        D2: a proposal whose target conversation is at the 'direct' level and
        that passes every gate is ALSO auto-sent into that conversation first
        (_direct_send_gate + _auto_send); the artifact filed here is then the
        non-actionable record of that send, not a draft. cold_start and
        suspended default to True — fail closed, so any caller that has not
        established D2.3's freshness precondition and D2.11's identity binding
        gets the pre-D2 behavior (inbox only).
        """
        recorded = self.meta_get("local_proposals_room")
        if not local_proposals_room or local_proposals_room != recorded:
            return 0
        # Never let the proposals target collide with a mirror room id.
        if self.db.execute("SELECT 1 FROM mirror_rooms WHERE master_room_id=?",
                            (local_proposals_room,)).fetchone():
            return 0
        handled = {}
        for event in events:
            if isinstance(event, dict) and event.get("event_id"):
                row = self.db.execute("SELECT outcome FROM proposal_map WHERE master_event_id=?", (event["event_id"],)).fetchone()
                if row:
                    handled[event["event_id"]] = row[0]
        posted = 0
        for ev in events:
            if not self.active_link_for_dispatch():
                return posted
            if isinstance(ev, dict) and ev.get('type') == native_read.MASTER_REQUEST:
                native_read.forward(self, master_room_id, ev,
                                    suspended=suspended or not self.meta_get('proposal_sync_since'))
                continue
            if not isinstance(ev, dict) or ev.get("type") != PROPOSAL_TYPE:
                continue
            if isinstance(ev.get('content'), dict) and native_read.KEY in ev['content']:
                continue  # read controls never enter suggestions or sending
            if isinstance(ev.get("content"), dict) and "com.jkali.crm.item" in ev["content"]:
                # Staged CRM proposals are inert until their source-owned child
                # queue has verified the immutable review and granted one call.
                crm = getattr(self, "_crm_batch", None)
                if crm is None or not crm.authorized(ev):
                    continue
            meid = ev.get("event_id")
            if not meid:
                continue
            if meid in handled:
                if handled[meid] != "attempted":
                    continue                       # already has its one artifact
                # D2-9 crash recovery: intent was recorded, the dispatch result
                # is unknown, and no artifact exists yet. Never re-send — file
                # the labelled "may already have been sent" record instead.
                clean = self._sanitize_proposal(ev)
                if clean is None:
                    self.db.execute("UPDATE proposal_map SET outcome='fallback' "
                                    "WHERE master_event_id=?", (meid,))
                    self.db.commit()
                    handled[meid] = "fallback"
                    continue
                content = dict(clean)
                content[SEND_AMBIGUOUS_KEY] = True
                self._file_proposal_record(local_proposals_room, meid, content, "ambiguous")
                self._audit_direct_send(meid, self._room_hash(clean.get("target_room")),
                                        "ambiguous_recovered")
                log.warning("recovered an interrupted direct send as AMBIGUOUS "
                            "(no re-send): %s", meid)
                handled[meid] = "ambiguous"
                posted += 1
                continue
            clean = self._sanitize_proposal(ev)
            if clean is None:
                # Record as handled so a malformed proposal is not retried forever.
                self.db.execute("INSERT OR REPLACE INTO proposal_map "
                                "(master_event_id, local_event_id, outcome) VALUES (?,?,?)",
                                (meid, None, "fallback"))
                self.db.commit()
                handled[meid] = "fallback"
                continue
            if clean.get("com.jkali.send_mode") == "suggest":
                self._file_proposal_record(local_proposals_room, meid, clean, "fallback")
                posted += 1
                continue
            # F7 manager-timed: a proposal carrying send_at for a `direct` room
            # is PARKED (no artifact yet) and evaluated at send_at by
            # scheduled_manager_once() through these same twelve gates. Anything
            # else about it — a share-level room, a cold start, a suspended
            # identity, a bad horizon — files the ordinary draft right now, and
            # the teammate's app offers "Accept schedule" on it instead.
            if isinstance(clean.get("send_at"), int) and not isinstance(clean.get("send_at"), bool):
                if self._arm_manager_schedule(meid, ev, clean, cold_start, suspended):
                    handled[meid] = "scheduled"
                    continue
                self._file_proposal_record(local_proposals_room, meid, clean, "fallback")
                handled[meid] = "fallback"
                posted += 1
                continue
            body, gate = self._direct_send_gate(ev, clean, cold_start, suspended)
            if body is None:
                crm = getattr(self, "_crm_batch", None)
                if crm is not None:
                    crm.record_gate(meid, gate)
                # Refused: the ordinary actionable draft the teammate sends
                # themselves. Log/audit hash-only, naming the gate, never the
                # body — loudly when a would-be auto-send was actively refused.
                if gate in self.QUIET_GATES:
                    log.debug("proposal not auto-sent (%s)", gate)
                else:
                    room_hash = self._room_hash(clean.get("target_room"))
                    log.warning("direct send REFUSED at gate '%s' room=%s", gate, room_hash)
                    self._audit_direct_send(meid, room_hash, "refused:" + gate)
                self._file_proposal_record(local_proposals_room, meid, clean, "fallback")
                handled[meid] = "fallback"
                posted += 1
                continue
            outcome, sent_id = self._auto_send(meid, clean["target_room"], body)
            content = dict(clean)
            if outcome == "sent":
                content[AUTO_SENT_KEY] = True
                if sent_id:
                    content[SENT_EVENT_ID_KEY] = sent_id
            elif outcome == "ambiguous":
                content[SEND_AMBIGUOUS_KEY] = True
            # 'fallback' (the hs refused): the plain actionable draft, unflagged.
            self._file_proposal_record(local_proposals_room, meid, content, outcome)
            handled[meid] = outcome
            posted += 1
        return posted

    def sync_wait_ms(self, stream):
        # Each stream gets one nonblocking poll after proven archive progress.
        # Independent hints let both sides keep ingesting while catch-up runs.
        ready = getattr(self, '_wake_streams', None)
        if ready and stream in ready:
            ready.remove(stream)
            return 0
        return self.cfg.sync_timeout

    def pull_proposals(self):
        """One non-blocking master /sync of the proposals room; forward new ones.

        Reads the MASTER as the teammate's own account (outbound-only preserved).
        The proposal watermark (proposal_sync_since) advances only after the batch
        is forwarded; a master transport failure raises MasterUnreachable and the
        watermark is left untouched (buffer + retry, like the mirror-up path).

        This is also where D2.3's two auto-send preconditions are established:
        whether this batch arrived on an INCREMENTAL sync with a populated dedup
        map (otherwise the whole batch is a cold start and goes to the inbox),
        and whether auto-send is currently suspended by D2.11's identity
        binding. Both default to the refusing value if anything is unclear."""
        mpr = self.meta_get("master_proposals_room")
        lpr = self.meta_get("local_proposals_room")
        if not mpr or not lpr:
            return
        since = self.meta_get("proposal_sync_since")
        # D2-3 cold start: no watermark, or an empty dedup map (a fresh, lost or
        # restored state.db). Either way this batch may be historical, so the
        # WHOLE of it routes to the inbox — auto-send needs an INCREMENTAL sync.
        cold_start = not since or not self.db.execute(
            "SELECT 1 FROM proposal_map LIMIT 1").fetchone()
        # Fail closed if ensure_proposal_rooms() has not resolved the binding.
        suspended = getattr(self, "_direct_suspended", True)
        flt = json.dumps({
            "room": {"rooms": [mpr], "timeline": {"limit": 100},
                     "state": {"types": []}, "ephemeral": {"types": []},
                     "account_data": {"types": []}},
            "presence": {"types": []}, "account_data": {"types": []},
        })
        # Long-poll (not timeout=0): a manager proposal arriving mid-poll returns
        # immediately, so down-direction latency is ~the LOCAL tail's poll, not
        # a full loop period. Same duration as the local tail (see module doc).
        query = {"timeout": str(self.sync_wait_ms("master")), "filter": flt}
        if since:
            query["since"] = since
        data = self.master("GET", "/_matrix/client/v3/sync", query=query,
                           timeout=(self.cfg.sync_timeout // 1000) + 30)
        room = (((data.get("rooms") or {}).get("join")) or {}).get(mpr) or {}
        timeline = room.get("timeline") or {}
        if timeline.get("limited"):
            self.schedule_history(lpr, mpr, timeline.get("prev_batch"),
                                  self.meta_get("last_proposal_event"), direction="down",
                                  boundary="gap:" + (data.get("next_batch") or "initial"))
        events = ((room.get("timeline") or {}).get("events")) or []
        posted = self.forward_proposals(mpr, lpr, events,
                                        cold_start=bool(cold_start), suspended=suspended)
        if events and events[-1].get("event_id"):
            self.meta_set("last_proposal_event", events[-1]["event_id"])
        # Advance the watermark only after forward_proposals returned (no local
        # write raised); proposal_map still guards against any replayed overlap.
        self.meta_set("proposal_sync_since", data.get("next_batch") or since or "")
        if posted:
            log.info("proposals: pulled %d new -> local room %s", posted, lpr)

    # -- F7: the SECOND send path — the teammate's own scheduled send --------
    #
    # This is a DELIBERATELY SEPARATE gate and dispatcher, not a branch in the
    # Direct ones. The two capabilities are different in kind and must not share
    # a code path whose conditions could be loosened for one and silently widen
    # the other: Direct is bounded by a LIVE manager identity plus a live
    # consent read, while a scheduled send is bounded by a DURABLE RECORD OF THE
    # TEAMMATE'S OWN INTENT that every later check can only weaken. Only pure
    # leaves are shared (sanitize_send_body, room_quiet_since,
    # direct_send_under_cap, _room_hash, _audit_direct_send).
    #
    # Gates, cheap first, network last (S-1..S-8 below; S-9..S-11 live in
    # _scheduled_dispatch). What is deliberately ABSENT, and why:
    #   D2-1 manager identity — S-1 replaces it: the author must be the teammate
    #        themselves, server-stamped, on a fresh re-read.
    #   D2-5 consent point-read — this is the teammate's OWN message, so consent
    #        to share it with a manager is not the question. S-6 (an attributed,
    #        non-space conversation room) is the boundary instead.
    #   D2-3 cold start — the arming rows live ONLY in state.db, so losing state
    #        CANCELS every schedule. The queue is never reconstructed by
    #        rescanning the room; a lost db cannot replay history as real sends.
    #   D2-4 mirrored-target membership — replaced by S-6; a scheduled send must
    #        work in a conversation the teammate never shared.
    #   D2-11 suspension — that binds the MASTER identity, which has no part in
    #        a message the teammate scheduled for themselves.
    def _file_scheduled_outcome(self, event_id, target_room, state, reason, send_at,
                                sent_event_id=None):
        """Write THE one com.jkali.scheduled_outcome for a terminal transition.

        Shaped like _file_proposal_record: a deterministic txn id
        (schedout_<event_id>_<state>) so a replay is homeserver-idempotent, the
        hardcoded event TYPE literal, the recorded local proposals room as the
        only target, and the state.db row updated ONLY after the 2xx (a failed
        write leaves the row non-terminal and the next pass retries it — it
        never re-sends, because the send's own outcome is already recorded).
        No body is ever in this record; the app re-reads the teammate's own
        scheduled_send event for that.
        """
        lpr = self.meta_get("local_proposals_room")
        if not lpr:
            return
        content = {
            "scheduled_event_id": event_id,
            "target_room": target_room,
            "state": state,
            "reason": reason or "",
            "send_at": send_at if isinstance(send_at, int) and not isinstance(send_at, bool) else 0,
            "outcome_ts": int(time.time() * 1000),
        }
        if sent_event_id:
            content["sent_event_id"] = sent_event_id
        self.local("PUT", "/_matrix/client/v3/rooms/" + urllib.parse.quote(lpr, safe="")
                   + "/send/" + SCHEDULED_OUTCOME_TYPE + "/schedout_"
                   + urllib.parse.quote(event_id, safe="") + "_" + state, content)
        self.db.execute("UPDATE scheduled_sends SET state=?, reason=?, outcome_ts=? WHERE event_id=?",
                        (state, reason, int(time.time() * 1000), event_id))
        self.db.commit()

    def _arm_scheduled(self, local_proposals_room, events):
        """Arm (or cancel) teammate schedules from tail_once's own /sync.

        tail_once already streams the LOCAL proposals room unfiltered, so there
        is no second local sync cursor to keep: rows are inserted here, BEFORE
        meta sync_since advances, which is what makes a schedule impossible to
        miss. Every check here is repeated at fire time against a FRESH re-read,
        which is the authority — arming is bookkeeping, never authorization.
        A cancel state event seen here marks the row, but S-2's point-read is
        still what decides.
        """
        now_ms = int(time.time() * 1000)
        for e in events:
            if not isinstance(e, dict):
                continue
            etype = e.get("type")
            if etype == SCHEDULED_CANCEL_TYPE:
                key = e.get("state_key")
                if isinstance(key, str) and key:
                    self.db.execute(
                        "UPDATE scheduled_sends SET state='cancel_pending', reason='cancelled' "
                        "WHERE event_id=? AND state IN ('armed','refuse_pending')", (key,))
                continue
            if etype != SCHEDULED_SEND_TYPE:
                continue
            eid = e.get("event_id")
            if not isinstance(eid, str) or not eid:
                continue
            if e.get("sender") != self.cfg.local_user:
                continue           # only the teammate can schedule their own send
            c = e.get("content") if isinstance(e.get("content"), dict) else {}
            ots = e.get("origin_server_ts")
            ots = ots if isinstance(ots, int) and not isinstance(ots, bool) else now_ms
            send_at = c.get("send_at")
            target = c.get("target_room")
            reason = None
            if not isinstance(send_at, int) or isinstance(send_at, bool) or send_at <= 0:
                reason = "send_at"
            elif send_at - ots > SCHEDULED_HORIZON_MS:
                reason = "horizon"
            elif not isinstance(target, str) or not ROOMID_RE.match(target):
                reason = "target"
            self.db.execute(
                "INSERT OR IGNORE INTO scheduled_sends (event_id, room_hash, send_at, origin_ts, "
                "state, reason, authorship) VALUES (?,?,?,?,?,?,'teammate')",
                (eid, self._room_hash(target if isinstance(target, str) else ""),
                 send_at if isinstance(send_at, int) and not isinstance(send_at, bool) else 0,
                 ots, "refuse_pending" if reason else "armed", reason))
        self.db.commit()

    def _scheduled_send_gate(self, event_id, now_ms):
        """S-1..S-8 for ONE teammate-scheduled send.

        Returns (body, target_room, send_at, outcome). `outcome` is None when
        every gate passed; otherwise it is (state, reason) with state in
        ('held', 'refused', 'cancelled'), or the sentinel ('wait', None) for a
        row that is simply not due yet (no state change, no record, no log).
        `target_room` is carried for the OUTCOME RECORD only and is never a
        decision input before S-6 validates it.
        """
        lpr = self.meta_get("local_proposals_room")
        # -- S-1 authorship, from a FRESH re-read of the teammate's own event.
        # The server-stamped sender, the event type and the room are checked
        # together; content.created_by is cosmetic and feeds nothing. A 4xx
        # (gone, redacted, not ours) is a refusal; anything else RAISES so
        # run_stage backs the stage off — a transient blip must neither fire
        # nor silently drop a schedule.
        try:
            ev = self.local("GET", "/_matrix/client/v3/rooms/" + urllib.parse.quote(lpr, safe="")
                            + "/event/" + urllib.parse.quote(event_id, safe=""))
        except urllib.error.HTTPError as e:
            if isinstance(e.code, int) and 400 <= e.code < 500 and e.code != 429:
                return None, None, None, ("refused", "authorship")
            raise
        if (not isinstance(ev, dict)
                or ev.get("sender") != self.cfg.local_user
                or ev.get("type") != SCHEDULED_SEND_TYPE
                or ev.get("room_id") != lpr):
            return None, None, None, ("refused", "authorship")
        content = ev.get("content") if isinstance(ev.get("content"), dict) else {}
        raw_target = content.get("target_room")
        record_target = (raw_target if isinstance(raw_target, str) and ROOMID_RE.match(raw_target)
                         else None)
        send_at = content.get("send_at")
        send_at = send_at if isinstance(send_at, int) and not isinstance(send_at, bool) else None
        # -- S-2 not cancelled. A STATE event keyed by the scheduled event id;
        # 404 is the only "not cancelled" answer and ANY other failure HOLDS.
        try:
            self.local("GET", "/_matrix/client/v3/rooms/" + urllib.parse.quote(lpr, safe="")
                       + "/state/" + SCHEDULED_CANCEL_TYPE + "/"
                       + urllib.parse.quote(event_id, safe=""))
            return None, record_target, send_at, ("cancelled", "cancelled")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return None, record_target, send_at, ("held", "cancel_unreadable")
        except Exception:                          # noqa: BLE001 — fail closed to a HOLD
            return None, record_target, send_at, ("held", "cancel_unreadable")
        # -- S-3 send-grade sanitization, verbatim (leading '!' refused).
        body = sanitize_send_body(content.get("body"))
        if body is None:
            return None, record_target, send_at, ("held", "sanitize")
        # -- S-4 fire window: no early fire, and never a late SILENT fire.
        if send_at is None:
            return None, record_target, None, ("refused", "send_at")
        if now_ms < send_at:
            return None, record_target, send_at, ("wait", None)
        if now_ms >= send_at + SCHEDULED_FIRE_WINDOW_MS:
            return None, record_target, send_at, ("held", "late")
        # -- S-5 horizon, against the SERVER stamp (checked at arm time too).
        ots = ev.get("origin_server_ts")
        if not isinstance(ots, int) or isinstance(ots, bool):
            return None, record_target, send_at, ("refused", "horizon")
        if send_at - ots > SCHEDULED_HORIZON_MS:
            return None, record_target, send_at, ("refused", "horizon")
        # -- S-6 target. The attributed set is this install's own last reconcile
        # pass (non-space only), so a bridge MANAGEMENT room, a source space,
        # the proposals room itself and any master mirror room all fail here.
        # There is no consent gate: this is the teammate's own message.
        if record_target is None or record_target == lpr:
            return None, record_target, send_at, ("refused", "target")
        if not self.room_is_attributed(record_target):
            return None, record_target, send_at, ("refused", "target")
        if self.db.execute("SELECT 1 FROM mirror_rooms WHERE master_room_id=?",
                           (record_target,)).fetchone():
            return None, record_target, send_at, ("refused", "target")
        # -- S-7 the SHARED persisted rolling per-room cap.
        if not self.direct_send_under_cap(self._room_hash(record_target)):
            return None, record_target, send_at, ("held", "cap")
        # -- S-8 superseded, anchored on the SERVER stamp of the scheduling
        # event (never content.created_ts). Only this daemon's own scheduled
        # sends are exempt; anything the teammate typed, and anything remote,
        # holds the message instead of double-texting.
        if not self.room_quiet_since(record_target, ots, exempt_own_scheduled=True):
            return None, record_target, send_at, ("held", "superseded")
        return body, record_target, send_at, None

    def _scheduled_dispatch(self, event_id, local_room_id, body, *, crm_provenance=None):
        """S-9/10/11: send ONE scheduled message. (state, reason, sent_event_id).

        Sibling of _auto_send, never a caller of it. Same ordering property: the
        'attempted' state and the rate-cap tick are COMMITTED BEFORE the PUT, so
        a crash after this point recovers as "may already have been sent" and is
        never replayed as a second send. The txn id is deterministic
        (sched_<event_id>) so even a retry the homeserver did receive dedups.
        """
        room_hash = self._room_hash(local_room_id)
        self.db.execute("UPDATE scheduled_sends SET state='attempted' WHERE event_id=?",
                        (event_id,))
        self.db.execute("INSERT INTO direct_send_log (ts, room_hash) VALUES (?,?)",
                        (int(time.time()), room_hash))
        self.db.commit()
        txn = "sched_" + urllib.parse.quote(event_id, safe="")
        content = {"msgtype": "m.text", "body": body, FROM_SCHEDULE_KEY: event_id}
        if crm_provenance is not None:
            if (not isinstance(crm_provenance, dict) or set(crm_provenance) != {"local_proposal_event_id", "annotation"}
                    or not isinstance(crm_provenance["local_proposal_event_id"], str)
                    or not crm_provenance["local_proposal_event_id"].startswith("$")
                    or not isinstance(crm_provenance["annotation"], dict)):
                raise ValueError("invalid-crm-provenance")
            content[FROM_PROPOSAL_KEY] = crm_provenance["local_proposal_event_id"]
            content["com.jkali.crm.item"] = crm_provenance["annotation"]
        try:
            res = self.local("PUT", "/_matrix/client/v3/rooms/"
                             + urllib.parse.quote(local_room_id, safe="")
                             + "/send/m.room.message/" + txn, content)
        except urllib.error.HTTPError as e:
            if isinstance(e.code, int) and 400 <= e.code < 500:
                self._audit_direct_send(event_id, room_hash, "sched:refused", source="schedule")
                log.warning("scheduled send refused by the local hs (HTTP %s) room=%s",
                            e.code, room_hash)
                return "refused", "local_http_%s" % e.code, None
            self._audit_direct_send(event_id, room_hash, "sched:ambiguous", source="schedule")
            log.warning("scheduled send outcome UNKNOWN (HTTP %s) room=%s", e.code, room_hash)
            return "ambiguous", "dispatched", None
        except Exception as e:                     # noqa: BLE001 — dispatched, unknown
            self._audit_direct_send(event_id, room_hash, "sched:ambiguous", source="schedule")
            log.warning("scheduled send outcome UNKNOWN (%s) room=%s", type(e).__name__, room_hash)
            return "ambiguous", "dispatched", None
        self._audit_direct_send(event_id, room_hash, "sched:sent", source="schedule")
        log.info("scheduled send: 1 message sent room=%s", room_hash)
        sent = res.get("event_id") if isinstance(res, dict) else None
        return "sent", None, (sent if isinstance(sent, str) and sent else None)

    def scheduled_once(self):
        """One pass of the TEAMMATE-scheduled queue (run() stage 'scheduled').

        Runs ABOVE the connectivity and link_disabled gates: a message the
        teammate scheduled on their own account has nothing to do with the
        master being reachable, or with the organization link being on.
        Bounded like deliver_pending: at most one DISPATCH per pass, a bounded
        number of record writes, and a 5s wall budget.
        """
        if not self.meta_get("local_proposals_room"):
            return
        started = time.monotonic()
        # S-10 crash recovery FIRST: intent was recorded, the result is unknown,
        # no record exists yet. Never re-sent.
        for eid, send_at in self.db.execute(
                "SELECT event_id, send_at FROM scheduled_sends WHERE state='attempted' "
                "AND authorship='teammate' ORDER BY send_at LIMIT ?",
                (SCHEDULED_BATCH,)).fetchall():
            self._file_scheduled_outcome(eid, None, "ambiguous", "interrupted", send_at)
            log.warning("recovered an interrupted scheduled send as AMBIGUOUS (no re-send)")
        # Arm-time refusals and cancellations noticed by tail_once get their one
        # record here, in the stage that owns those writes.
        for eid, state, reason, send_at in self.db.execute(
                "SELECT event_id, state, reason, send_at FROM scheduled_sends "
                "WHERE state IN ('refuse_pending','cancel_pending') AND authorship='teammate' "
                "ORDER BY rowid LIMIT ?", (SCHEDULED_BATCH,)).fetchall():
            if time.monotonic() - started >= SCHEDULED_BUDGET_S:
                return
            self._file_scheduled_outcome(
                eid, None, "refused" if state == "refuse_pending" else "cancelled",
                reason, send_at)
        due = self.db.execute(
            "SELECT event_id FROM scheduled_sends WHERE state='armed' AND authorship='teammate' "
            "AND send_at<=? ORDER BY send_at LIMIT ?",
            (int(time.time() * 1000), SCHEDULED_BATCH)).fetchall()
        for (eid,) in due:
            if time.monotonic() - started >= SCHEDULED_BUDGET_S:
                return
            body, target, send_at, outcome = self._scheduled_send_gate(
                eid, int(time.time() * 1000))
            if outcome is not None:
                state, reason = outcome
                if state == "wait":
                    continue                       # not due after all; no record, no noise
                self._audit_direct_send(eid, self._room_hash(target) if target else None,
                                        "sched:" + state + (":" + reason if reason else ""),
                                        source="schedule")
                self._file_scheduled_outcome(eid, target, state, reason, send_at)
                continue
            state, reason, sent_id = self._scheduled_dispatch(eid, target, body)
            self._file_scheduled_outcome(eid, target, state, reason, send_at, sent_id)
            return                                 # one dispatch per pass

    # -- F7: manager-TIMED proposals (the Direct path, deferred to send_at) --
    # Nothing about D2 changes here. The proposal is parked, and at send_at the
    # SAME _direct_send_gate() runs on a FRESH re-read of the master event with
    # all twelve gates, plus the three preconditions below. The only delta is
    # D2-3's anchor (send_at instead of the authoring time), passed as
    # freshness_anchor_ms. Any gate failure files the ordinary draft — a manager
    # never gets a "held, send it anyway" affordance.
    def _mark_schedule(self, event_id, state, reason):
        self.db.execute("UPDATE scheduled_sends SET state=?, reason=?, outcome_ts=? "
                        "WHERE event_id=?", (state, reason, int(time.time() * 1000), event_id))
        self.db.commit()

    def _arm_manager_schedule(self, master_event_id, ev, clean, cold_start, suspended):
        """Park a manager-timed proposal; True when armed (no artifact yet)."""
        if cold_start or suspended:
            return False
        send_at = clean.get("send_at")
        ots = ev.get("origin_server_ts")
        if not isinstance(send_at, int) or isinstance(send_at, bool):
            return False
        if not isinstance(ots, int) or isinstance(ots, bool):
            return False
        # 24h horizon for manager-timed, and never a "schedule" that is really
        # an immediate send wearing a timestamp.
        if send_at <= ots or send_at - ots > SCHEDULED_MANAGER_HORIZON_MS:
            return False
        target = clean.get("target_room")
        if not isinstance(target, str) or not ROOMID_RE.match(target):
            return False
        if not self.mirror_for(target):
            return False
        if self.read_room_level(target) != "direct":
            return False       # share/private: the ordinary draft, timed in the app
        self.db.execute(
            "INSERT OR REPLACE INTO scheduled_sends (event_id, room_hash, send_at, origin_ts, "
            "state, reason, authorship) VALUES (?,?,?,?,'armed',NULL,'manager')",
            (master_event_id, self._room_hash(target), send_at, ots))
        self.db.execute("INSERT OR REPLACE INTO proposal_map "
                        "(master_event_id, local_event_id, outcome) VALUES (?,?,'scheduled')",
                        (master_event_id, None))
        self.db.commit()
        self._audit_direct_send(master_event_id, self._room_hash(target), "sched:armed",
                                source="manager_schedule")
        return True

    def scheduled_manager_once(self):
        """One pass of the manager-TIMED queue (runs with the proposals stage)."""
        mpr = self.meta_get("master_proposals_room")
        lpr = self.meta_get("local_proposals_room")
        if not mpr or not lpr:
            return
        due = self.db.execute(
            "SELECT event_id, send_at FROM scheduled_sends WHERE state='armed' "
            "AND authorship='manager' AND send_at<=? ORDER BY send_at LIMIT ?",
            (int(time.time() * 1000), SCHEDULED_BATCH)).fetchall()
        recover = self.db.execute(
            "SELECT event_id, send_at FROM scheduled_sends WHERE state='attempted' "
            "AND authorship='manager' ORDER BY send_at LIMIT ?", (SCHEDULED_BATCH,)).fetchall()
        if not due and not recover:
            return
        # P-a: the organization link must be live for this dispatch, exactly as
        # it must be for an immediate one. P-b: a rebound (or never re-confirmed)
        # master identity suspends it, whatever the schedule says.
        if not self.active_link_for_dispatch():
            return
        if self.refresh_direct_send_binding():
            self._direct_suspended = True
            return
        started = time.monotonic()
        for meid, send_at in recover + due:
            if time.monotonic() - started >= SCHEDULED_BUDGET_S:
                return
            row = self.db.execute("SELECT outcome FROM proposal_map WHERE master_event_id=?",
                                  (meid,)).fetchone()
            prior = row[0] if row else None
            # P-c: a proposal that already reached a terminal outcome (it was
            # auto-sent, drafted or withdrawn by another path) never fires.
            if prior not in ("scheduled", "attempted"):
                self._mark_schedule(meid, "refused", "already_handled")
                continue
            try:
                ev = self.master("GET", "/_matrix/client/v3/rooms/"
                                 + urllib.parse.quote(mpr, safe="")
                                 + "/event/" + urllib.parse.quote(meid, safe=""))
            except urllib.error.HTTPError as e:
                if isinstance(e.code, int) and 400 <= e.code < 500 and e.code != 429:
                    self._mark_schedule(meid, "refused", "gone")
                    continue
                raise
            clean = self._sanitize_proposal(ev)
            if clean is None:
                self._mark_schedule(meid, "refused", "malformed")
                continue
            room_hash = self._room_hash(clean.get("target_room"))
            if prior == "attempted":
                # D2-9 crash recovery for a scheduled dispatch: never re-sent.
                content = dict(clean)
                content[SEND_AMBIGUOUS_KEY] = True
                self._file_proposal_record(lpr, meid, content, "ambiguous")
                self._audit_direct_send(meid, room_hash, "sched:ambiguous_recovered",
                                        source="manager_schedule")
                self._mark_schedule(meid, "ambiguous", "interrupted")
                log.warning("recovered an interrupted scheduled direct send as AMBIGUOUS "
                            "(no re-send): %s", meid)
                continue
            body, gate = self._direct_send_gate(ev, clean, cold_start=False, suspended=False,
                                                freshness_anchor_ms=send_at)
            if body is None:
                if gate in self.QUIET_GATES:
                    log.debug("scheduled proposal not auto-sent (%s)", gate)
                else:
                    log.warning("scheduled direct send REFUSED at gate '%s' room=%s",
                                gate, room_hash)
                self._audit_direct_send(meid, room_hash, "sched:refused:" + str(gate),
                                        source="manager_schedule")
                # The ORDINARY draft, never a hold affordance for the manager.
                self._file_proposal_record(lpr, meid, clean, "fallback")
                self._mark_schedule(meid, "refused", gate)
                continue
            outcome, sent_id = self._auto_send(meid, clean["target_room"], body)
            content = dict(clean)
            if outcome == "sent":
                content[AUTO_SENT_KEY] = True
                if sent_id:
                    content[SENT_EVENT_ID_KEY] = sent_id
            elif outcome == "ambiguous":
                content[SEND_AMBIGUOUS_KEY] = True
            self._file_proposal_record(lpr, meid, content, outcome)
            self._mark_schedule(meid, "sent" if outcome == "sent" else outcome, None)
            return                                 # one dispatch per pass

    # -- contact mirror (§12 phase 5, Task 6, LOCAL contacts.db -> MASTER) ---
    # Address-book contacts (PII) leave the machine ONLY when consent says so.
    # HARD LIMITS enforced here:
    #   - each pass is a DIFF of the desired set (rows that are live AND whose
    #     SOURCE resolves shared under consent.resolve_contact_share over
    #     com.jkali.contact_share_policy) against contact_mirror (what the master
    #     already holds), planned by the pure reconcile.plan_contact_mirror. A
    #     handle that resolves NOT shared is in neither leg of the plan and never
    #     reaches a network call; enabling a source therefore BACKFILLS its
    #     already-imported contacts, and disabling it tombstones them;
    #   - tombstones are applied BEFORE pushes: revocation is never queued
    #     behind a backfill;
    #   - a contact_mirror row is written (push) or deleted (tombstone) ONLY
    #     after the master PUT returns 2xx (self.master raises MasterUnreachable
    #     / HTTPError otherwise, before any local write) — the next pass simply
    #     re-plans the same handle: exactly-once, no loss on outage, no
    #     duplicate (the state PUT keys on sha1(source|network_id));
    #   - the contacts room is created ONCE, power-leveled so the manager can only
    #     READ (state_default 100, manager at 0 -> no com.jkali.contact write);
    #   - never log a contact value (network_id / display_name) — counts only.
    def read_contact_profiles(self):
        """The raw profiles list from com.jkali.contact_profiles.

        handle_owner() re-normalizes it, so this stays a thin read.
        Absent (404) -> [] (no groupings, relink normally).
        Any OTHER error -> None: the caller must NOT treat that as "no
        groupings" — doing so would unlink every handle and version-bump the
        whole address book on a transient local-homeserver blip, then re-link
        and bump it all again once the read recovers (a double full re-push)."""
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + CONTACT_PROFILES_TYPE)
        try:
            data = self.local("GET", path)
        except urllib.error.HTTPError as e:
            return [] if e.code == 404 else None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError):
            return None
        profiles = data.get("profiles") if isinstance(data, dict) else None
        return profiles if isinstance(profiles, list) else []

    def read_contact_policy(self):
        """Normalized contact-share policy from com.jkali.contact_share_policy.

        404/ABSENT -> the safe default (global 'private', no sources): nothing
        shared unless a level explicitly says so.
        ANY OTHER ERROR -> None, and the caller SKIPS the whole pass (P3
        alignment with read_contact_profiles). Collapsing a 500 into
        global-private used to look identical to "the teammate revoked
        everything" and stormed a full tombstone sweep on a transient local
        blip; a read we could not perform is not a revocation."""
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + consent.CONTACT_SHARE_POLICY_TYPE)
        try:
            data = self.local("GET", path)
        except urllib.error.HTTPError as e:
            return {"global": "private", "sources": {}} if e.code == 404 else None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            return None
        return consent.normalize_contact_policy(data)

    # The last successfully-read overrides map, cached in state.db's generic
    # meta table (no schema change). P3: used FOR THE TOMBSTONE LEG ONLY while a
    # read is failing, so a transient error neither leaks (pushes stay skipped)
    # nor flaps tombstone/re-push churn against the master.
    CONTACT_OVERRIDES_CACHE = "contact_overrides_cache"
    # F10: how many pushes may go out between two samples of the overrides map.
    OVERRIDE_RECHECK = 50

    def read_contact_overrides(self):
        """Per-contact overrides from com.jkali.contact_overrides.

        404/ABSENT -> {} (no overrides; per-source/global decide alone).
        ANY OTHER ERROR (HTTP non-404, URLError/timeout, malformed body, a
        stored map the model reads as a failure) -> None. The caller then SKIPS
        the push leg entirely and runs tombstones off the cached map: a
        transient read failure must never let a 'private'-overridden contact
        fall back to a share-all source and push its PII (F5/C2).

        F9: override keys ARE phone numbers/emails. Never log one — counts only.
        """
        path = ("/_matrix/client/v3/user/" + urllib.parse.quote(self.cfg.local_user, safe="")
                + "/account_data/" + consent.CONTACT_OVERRIDES_TYPE)
        try:
            data = self.local("GET", path)
        except urllib.error.HTTPError as e:
            return {} if e.code == 404 else None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            return None
        return consent.normalize_contact_overrides(data)

    def _cached_contact_overrides(self):
        """The last successfully-read overrides map, or {} if none/corrupt."""
        raw = self.meta_get(self.CONTACT_OVERRIDES_CACHE)
        if not raw:
            return {}
        try:
            cached = consent.normalize_contact_overrides({"overrides": json.loads(raw)})
        except ValueError:
            return {}
        return cached or {}

    def _store_contact_overrides(self, overrides):
        """Persist the freshly-read map for the tombstone-leg cache (P3)."""
        try:
            self.meta_set(self.CONTACT_OVERRIDES_CACHE,
                          json.dumps(overrides, sort_keys=True))
        except (TypeError, ValueError):
            pass  # never let a cache write break a mirror pass

    def ensure_contacts_room(self):
        """Idempotently ensure the per-teammate master contacts room; cache its id.

        Created as the teammate's own scoped account, linked under the teammate's
        master space, marked com.jkali.contacts, and power-leveled so the manager
        can only READ: state_default 100 with the manager pinned to 0 means the
        manager cannot write a com.jkali.contact state event (there is no
        per-event lower power for it), and events_default 50 keeps the manager
        from posting timeline events too. Mirrors the read-only PL-pinning of
        create_mirror() / ensure_proposal_rooms() (§8.3)."""
        cfg = self.cfg
        mcr = self.meta_get("master_contacts_room")
        if mcr:
            return mcr
        body = {
            "name": "Contacts",
            "topic": "Shared address-book contacts for this teammate. Read-only — "
                     "only contacts the teammate has consented to share appear here.",
            "preset": "private_chat",
            "invite": [cfg.manager_mxid],
            "initial_state": [
                {"type": CONTACTS_MARKER, "state_key": "", "content": {}},
                # F2 (per-contact-share plan): a tombstone does NOT retract what
                # was already mirrored — state history stays readable to joined
                # members. Pinning history_visibility to `joined` on NEWLY
                # created contacts rooms is the partial mitigation: a manager
                # who has not joined yet cannot read the pre-join history.
                # Existing rooms are deliberately left as they are (changing it
                # later would not retract anything either); the residual is
                # documented in the UI copy the teammate actually reads.
                {"type": "m.room.history_visibility", "state_key": "",
                 "content": {"history_visibility": "joined"}},
                {"type": "m.space.parent", "state_key": cfg.master_space,
                 "content": {"via": [self._server_name(cfg.master_user)], "canonical": True}},
            ],
            # Read-only enforcement: owner 100, manager 0, state_default 100 =>
            # the manager cannot write com.jkali.contact (or any state); no entry
            # in `events` lowers com.jkali.contact's required power below that.
            "power_level_content_override": {
                "users": {cfg.master_user: 100, cfg.manager_mxid: 0},
                "events_default": 50,
                "state_default": 100,
                "invite": 100, "kick": 100, "ban": 100, "redact": 100,
            },
        }
        res = self.master("POST", "/_matrix/client/v3/createRoom", body)
        mcr = res["room_id"]
        self.master("PUT", "/_matrix/client/v3/rooms/"
                    + urllib.parse.quote(cfg.master_space, safe="")
                    + "/state/m.space.child/" + urllib.parse.quote(mcr, safe=""),
                    {"via": [self._server_name(cfg.master_user)]})
        self.meta_set("master_contacts_room", mcr)
        # A fresh master room means nothing is mirrored yet: clear the per-handle
        # mirror record so the next pass's diff re-pushes everything shared into
        # the new room. (contact_cursor is a legacy meta key from the old
        # forward-only mirror; deleting it is intentional cleanup, nothing reads it.)
        self.db.execute("DELETE FROM meta WHERE k='contact_cursor'")
        self.db.execute("DELETE FROM contact_mirror")
        self.db.commit()
        log.info("created master contacts room %s under space %s", mcr, cfg.master_space)
        return mcr

    def _put_contact(self, room, row, id_to_dn):
        """Upsert one com.jkali.contact STATE event; return its state_key.

        state_key = sha1(source + '|' + network_id): re-PUTting the same handle
        overwrites its own state event, so a replay is idempotent. A soft-deleted
        (deleted=1) row pushes a tombstone ({deleted: true}) so the master drops
        it; otherwise the grouping fields ride along (person_id/person_display are
        null when the handle is unlinked). Raises MasterUnreachable (via
        self.master) on a master outage WITHOUT recording anything, so the caller
        leaves the cursor unadvanced and retries next pass."""
        source = row["source"]
        network_id = row["network_id"]
        state_key = hashlib.sha1((source + "|" + network_id).encode("utf-8")).hexdigest()
        if row["deleted"]:
            content = {"deleted": True}
        else:
            pid = row.get("person_id")
            content = {
                "source": source,
                "network_id": network_id,
                "kind": row.get("kind"),
                "display_name": row.get("display_name"),
                "person_id": pid,
                "person_display": id_to_dn.get(pid) if pid else None,
                # Exact local store version is review evidence, not a timestamp
                # or display label. Rebuilds may restart version numbering.
                "contact_version": str(row["version"]),
                "deleted": False,
            }
        self.master("PUT", "/_matrix/client/v3/rooms/"
                    + urllib.parse.quote(room, safe="")
                    + "/state/" + CONTACT_STATE_TYPE + "/"
                    + urllib.parse.quote(state_key, safe=""), content)
        return state_key

    def mirror_contacts(self):
        """Mirror shared address-book contacts up to the master as a per-pass
        DIFF of desired-shared-and-live vs mirrored (pm_mng-q5u.2).

        Called each reconcile pass AFTER the conversation reconcile.
          (a) Recompute contacts.db's derived person_id cache from the
              authoritative account-data grouping (com.jkali.contact_profiles via
              handle_owner). A re-link becomes a version bump that then flows to
              the master as a normal update; set_person_id only bumps when the
              link actually changed. If the profiles read fails for any reason
              other than "absent", this step AND the push leg are skipped this
              pass (a push without profiles would stamp person_display null and
              never be corrected); tombstones still run.
          (a2) Read the per-contact overrides (com.jkali.contact_overrides) and
              the contact-share policy. A non-404 POLICY read aborts the whole
              pass (a policy we could not read is not a revocation). A non-404
              OVERRIDES read skips the PUSH leg and runs tombstones off the
              last successfully-read map cached in state.db, so a transient
              blip neither leaks an overridden-private contact nor flaps
              tombstone/re-push churn.
          (b) Plan: reconcile.plan_contact_mirror over every row of every known
              source (SOURCE_ID_TO_LABEL) against the COMPLETE contact_mirror
              table, resolving per-contact override > per-source > global.
              A row that resolves NOT shared is in neither leg
              and never leaves the machine. A mirrored handle that is no longer
              live-and-shared (source flipped private, row soft-deleted, source
              renamed/removed) is tombstoned. A live-and-shared row that is not
              mirrored, or is mirrored at a DIFFERENT version, is pushed — so
              enabling a source backfills its already-imported contacts, and a
              rebuilt contacts.db (versions restart at 1) re-syncs rather than
              leaving stale PII on the master. Pushes are capped per pass
              (reconcile.PUSH_CAP); the remainder is re-planned next pass.
          (c) Apply tombstones FIRST (revocation never waits behind a backfill),
              then pushes. Each contact_mirror write happens only after the
              master's 2xx; MasterUnreachable / HTTPError propagate before it,
              so the next pass re-plans the same handle — no loss, no
              duplicate (state_key = sha1(source|network_id))."""
        room = self.ensure_contacts_room()
        if not room:
            return
        if self.meta_get("crm_contact_versions") != "1":
            # Refresh existing shared snapshots with their authoritative store
            # version; preserve rows so revocation/tombstones still have memory.
            with self.db:
                self.db.execute("UPDATE contact_mirror SET mirrored_version=-1")
                self.db.execute("INSERT INTO meta(k,v) VALUES ('crm_contact_versions','1') ON CONFLICT(k) DO UPDATE SET v=excluded.v")
        if not os.path.exists(self.cfg.contacts_db):
            return  # the importer has not produced a store yet -> nothing to mirror
        profiles = self.read_contact_profiles()
        profiles_ok = profiles is not None
        if not profiles_ok:
            log.warning("contacts: profiles read failed (not 404) — skipping relink "
                        "and pushes this pass; tombstones still apply")
            profiles = []
        id_to_dn = {p["id"]: p["displayName"] for p in _normalize_profiles_handles(profiles)}
        policy = self.read_contact_policy()
        if policy is None:
            log.warning("contacts: policy read failed (not 404) — skipping this pass "
                        "entirely; a policy we could not read is not a revocation")
            return
        # (a2) Overrides. F9: counts only — an override key is a phone/email.
        overrides = self.read_contact_overrides()
        overrides_ok = overrides is not None
        if overrides_ok:
            self._store_contact_overrides(overrides)
        else:
            log.warning("contacts: overrides read failed (not 404) — skipping pushes "
                        "this pass; tombstones run off the cached map")
            overrides = self._cached_contact_overrides()
        conn = contacts_store.open_store(self.cfg.contacts_db)
        try:
            # (a) Recompute the derived person_id cache for every known-source row.
            # Only touch the store when the link actually changed (keeps the
            # two-writer contacts.db writes short).
            relinked = 0
            if profiles_ok:
                for source in SOURCE_ID_TO_LABEL:
                    for row in contacts_store.shared_since(conn, source, 0):
                        owner = handle_owner(profiles, source, row["network_id"])
                        if row["person_id"] != owner:
                            if contacts_store.set_person_id(conn, source, row["network_id"], owner):
                                relinked += 1
            # (b) Plan the diff over fresh rows (relink may have bumped versions)
            # and the complete mirror table.
            rows = []
            for source in SOURCE_ID_TO_LABEL:
                rows.extend(contacts_store.shared_since(conn, source, 0))
            mirrored = {(r[0], r[1]): r[2] for r in self.db.execute(
                "SELECT source, network_id, mirrored_version FROM contact_mirror").fetchall()}
            plan = reconcile.plan_contact_mirror(rows, mirrored, policy,
                                                 SOURCE_ID_TO_LABEL.keys(), overrides)
            # (c) Tombstones first. _put_contact's deleted branch raises before
            # returning on an outage, so the mirror row is dropped ONLY after
            # the master's 2xx; a dropped row leaves `mirrored` and is never
            # re-tombstoned, and a later re-share simply re-pushes it.
            tombstoned = pushed = 0
            for (source, network_id) in plan["tombstone"]:
                self._put_contact(room, {"source": source, "network_id": network_id,
                                         "deleted": 1}, id_to_dn)
                self.db.execute(
                    "DELETE FROM contact_mirror WHERE source=? AND network_id=?",
                    (source, network_id))
                self.db.commit()
                tombstoned += 1
            pending = plan["pending"]
            dropped = 0
            if profiles_ok and overrides_ok:
                # F10: the push leg samples consent once per plan, and a first
                # backfill can run for minutes. Re-read the overrides map every
                # OVERRIDE_RECHECK pushes and drop any remaining row the
                # teammate has flipped to 'private' mid-pass. A failed re-read
                # keeps the map we already have (never widens); the residual
                # sub-chunk window — up to OVERRIDE_RECHECK pushes between
                # samples — is ACCEPTED and documented.
                for i, row in enumerate(plan["push"]):
                    if not self.active_link_for_dispatch():
                        break
                    if i and i % self.OVERRIDE_RECHECK == 0:
                        fresh = self.read_contact_overrides()
                        if fresh is not None:
                            overrides = fresh
                            self._store_contact_overrides(overrides)
                    key = consent.contact_override_key(row.get("source"),
                                                       row.get("network_id"))
                    if key is not None and overrides.get(key) == "private":
                        dropped += 1
                        continue
                    sk = self._put_contact(room, row, id_to_dn)
                    self.db.execute(
                        "INSERT OR REPLACE INTO contact_mirror "
                        "(source, network_id, mirrored_version, master_state_key) "
                        "VALUES (?,?,?,?)",
                        (row["source"], row["network_id"], row["version"], sk))
                    self.db.commit()
                    pushed += 1
            else:
                pending += len(plan["push"])
            if relinked or pushed or tombstoned or plan["not_shared"] or pending or dropped:
                # F9: counts only — never a network_id, display name, or an
                # override KEY (which is itself a phone number / email).
                log.info("contacts: relinked=%d pushed=%d tombstoned=%d not_shared=%d "
                         "pending=%d dropped=%d", relinked, pushed, tombstoned,
                         plan["not_shared"], pending, dropped)
        finally:
            conn.close()

    # -- main loop ----------------------------------------------------------
    def queue_message_receipts(self, room, master, section):
        message_receipts.queue(self, room, master, section)

    def _queue_read_state(self, local_room_id, master_room_id, state):
        """Persist coalesced receipt positions before advancing local /sync.

        There is at most one row per shared room, with no bodies or credentials.
        Positions advance independently; a replacement mirror starts afresh.
        """
        teammate = max(0, int(state.get("teammate_read_ts") or 0))
        remote = max(0, int(state.get("remote_read_ts") or 0))
        unread = state.get("unread_count")
        if not (teammate or remote) and unread is None:
            return
        old_unread = self.db.execute('SELECT master_room_id,unread_count FROM room_unread WHERE local_room_id=?',
                                     (local_room_id,)).fetchone()
        unread_changed = bool(state.get('_native_changed')) or (unread is not None and old_unread != (master_room_id, unread))
        if unread is not None and old_unread != (master_room_id, unread):
            self.db.execute('INSERT OR REPLACE INTO room_unread VALUES (?,?,?)', (local_room_id, master_room_id, unread))
        self.db.execute('''INSERT INTO receipt_outbox (local_room_id,master_room_id,teammate_read_ts,remote_read_ts,dirty) VALUES (?,?,?,?,1)
            ON CONFLICT(local_room_id) DO UPDATE SET
              teammate_read_ts=CASE WHEN master_room_id=excluded.master_room_id
                THEN max(teammate_read_ts,excluded.teammate_read_ts) ELSE excluded.teammate_read_ts END,
              remote_read_ts=CASE WHEN master_room_id=excluded.master_room_id
                THEN max(remote_read_ts,excluded.remote_read_ts) ELSE excluded.remote_read_ts END,
              dirty=1, master_room_id=excluded.master_room_id
              WHERE master_room_id!=excluded.master_room_id OR ?
                OR excluded.teammate_read_ts>teammate_read_ts OR excluded.remote_read_ts>remote_read_ts''',
            (local_room_id, master_room_id, teammate, remote, int(unread_changed)))
        self.db.commit()

    def flush_read_state(self):
        """Retry persisted receipts independently of message ingestion/delivery."""
        for local_room_id, master_room_id, teammate, remote, unread in self.db.execute(
                'SELECT r.local_room_id,r.master_room_id,r.teammate_read_ts,r.remote_read_ts,u.unread_count '
                'FROM receipt_outbox r LEFT JOIN room_unread u ON r.local_room_id=u.local_room_id AND r.master_room_id=u.master_room_id '
                'WHERE r.dirty=1 ORDER BY r.rowid LIMIT 16').fetchall():
            row = self.mirror_for(local_room_id)
            if not row or row[0] != master_room_id or self.mirror_status(local_room_id) == 'revoking':
                self.db.execute('DELETE FROM receipt_outbox WHERE local_room_id=?', (local_room_id,))
                self.db.commit()
                continue
            if not self.active_link_for_dispatch():
                return
            if self.archive_level(local_room_id) not in ('share', 'direct'):
                self.db.execute('DELETE FROM receipt_outbox WHERE local_room_id=?', (local_room_id,))
                self.db.commit()
                continue
            payload = {"teammate_read_ts": teammate, "remote_read_ts": remote,
                       "updated_ts": int(time.time() * 1000)}
            if unread is not None:
                payload["unread_count"] = unread
            native = self.meta_get('native_read:' + master_room_id)
            if native:
                projected = native_read.validated(json.loads(native))
                if projected:
                    payload['native'] = projected
                    payload['unread_count'] = projected['unread_count']
            # Failure leaves the row dirty; run_stage backs off (including 429).
            self.master("PUT", "/_matrix/client/v3/rooms/" + urllib.parse.quote(master_room_id, safe="")
                        + "/state/" + READ_STATE_TYPE + "/", payload, timeout=15)
            if native and payload.get('native'):
                self.meta_set('native_read_delivered:' + master_room_id, native)
            self.db.execute('UPDATE receipt_outbox SET dirty=0 WHERE local_room_id=? AND master_room_id=? '
                            'AND teammate_read_ts=? AND remote_read_ts=?',
                            (local_room_id, master_room_id, teammate, remote))
            self.db.commit()

    def conversation_tracking_once(self):
        from conversation_tracking import ConversationTracking
        if not hasattr(self, '_conversation_tracking'):
            self._conversation_tracking = ConversationTracking(self)
        self._conversation_tracking.update()

    def tail_once(self):
        """One /sync of the LOCAL hs; forward new events in shared mirror rooms."""
        since = self.meta_get("sync_since")
        query = {"timeout": str(self.sync_wait_ms("local"))}
        if since:
            query["since"] = since
        data = self.local("GET", "/_matrix/client/v3/sync", query=query,
                          timeout=(self.cfg.sync_timeout // 1000) + 30)
        # Apply account-data privacy changes before staging any batch event.
        join = (((data or {}).get("rooms") or {}).get("join")) or {}
        self.observe_imessage_health(data)
        # F7 fix 10: arm teammate schedules from THIS unfiltered local /sync,
        # BEFORE meta sync_since can advance below — no second local cursor, and
        # no batch that advances the cursor without the schedules in it. First,
        # because the link-disabled check below can return early and a schedule
        # is the teammate's own message, unrelated to the organization link.
        lpr = self.meta_get("local_proposals_room")
        if lpr and lpr in join:
            section = join[lpr] or {}
            self._arm_scheduled(lpr, list(((section.get("state") or {}).get("events")) or [])
                                + list(((section.get("timeline") or {}).get("events")) or []))
        # ONE policy read for this whole tail: an override CHANGE below is
        # resolved against the CURRENT account default, so clearing an override
        # under a 'direct' default is not a revocation (and a per-room read
        # would let the default change mid-tail and flap rooms in and out).
        # A non-404 policy failure raises out of here: pause, never revoke.
        policy = self.pass_policy()
        for event in (data.get("account_data") or {}).get("events", []):
            if event.get("type") == self.MASTER_LINK_TYPE:
                link = event.get("content")
                if not isinstance(link, dict) or not link.get("master_token") or link.get("disabled"):
                    self.meta_set("link_disabled", "1")
                    for rid in self.existing_mirror_ids():
                        self.mark_revoking(rid)
                    return
        for local_room_id, room in join.items():
            changed = [e for e in (room.get("account_data") or {}).get("events", [])
                       if e.get("type") == consent.SHARE_OVERRIDE_TYPE]
            # New sharing decisions should not wait for the periodic snapshot.
            # Reconciliation still evaluates the explicit per-room consent.
            if changed:
                self._last_reconcile = float("-inf")
            row = self.mirror_for(local_room_id)
            if not row:
                continue
            if changed and consent.resolved_level(changed[-1].get("content"), policy) not in ("share", "direct"):
                self.mark_revoking(local_room_id)
                continue
            if self.mirror_status(local_room_id) == "revoking":
                continue
            master_room_id = row[0]
            selfs = set(self.self_mxids) | {self.cfg.local_user}
            rs = read_state_from_room(room, selfs, SOURCE_BOT_MXIDS)
            rs = native_read.observe(self, local_room_id, master_room_id, room, rs)
            # Local persistence only. A storage failure must prevent advancing
            # sync_since; remote failures cannot stall ingestion. Consent is
            # re-read immediately before the eventual master state write.
            self._queue_read_state(local_room_id, master_room_id, rs)
            self.queue_message_receipts(local_room_id, master_room_id, room)
            timeline = room.get("timeline") or {}
            events = timeline.get("events") or []
            if timeline.get("limited"):
                cursor = timeline.get("prev_batch")
                self.schedule_history(local_room_id, master_room_id, cursor,
                                      self.meta_get("last_event:" + local_room_id),
                                      boundary="gap:" + (data.get("next_batch") or cursor or "initial"))
            self.enqueue_events(local_room_id, master_room_id, events)
            if events and events[-1].get("event_id"):
                self.meta_set("last_event:" + local_room_id, events[-1]["event_id"])
        # Ingestion can advance: every event/gap reference is now durable. The
        # delivery ledger is separate and is only committed after a master's 2xx.
        self.meta_set("sync_since", data.get("next_batch") or since or "")
        self.meta_set("last_ingestion_success", str(int(time.time())))

    MASTER_LINK_TYPE = "com.jkali.master_link"  # local hub account-data (set by the user app)

    def refresh_master_config(self):
        """Resolve the effective MASTER_* config. The local hub account-data
        com.jkali.master_link (written by the user app's Settings > Connect to
        organization, after it redeems an enrollment code) overrides the env
        fallback. Read outbound-only from the LOCAL hub with LOCAL_TOKEN.
        Returns True when a complete master config is available (connected)."""
        try:
            data = self.local("GET", "/_matrix/client/v3/user/%s/account_data/%s"
                              % (urllib.parse.quote(self.cfg.local_user), self.MASTER_LINK_TYPE))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                return False  # an unreadable consent/control state fails closed
            data = None       # legacy installs may adopt env only when absent
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError):
            return False
        if data is not None:
            if not isinstance(data, dict) or (data.get("disabled") or data.get("enabled") is False) or not all(data.get(k) for k in
                    ("master_hs_url", "master_user", "master_token", "manager_mxid", "master_space")):
                self.meta_set("link_disabled", "1")
                cleanup = self.meta_get("cleanup_connection")
                if cleanup:
                    previous = json.loads(cleanup)
                    for key, value in previous.items():
                        setattr(self.cfg, key, value)
                for rid in self.existing_mirror_ids():
                    self.mark_revoking(rid)
                return False
            self.meta_set("link_disabled", "0")
            src = data
        else:
            if self.meta_get("link_disabled") == "1":
                return False
            src = {}
        self._control_fingerprint = self.control_fingerprint(data)
        runtime = self.meta_get("master_runtime")
        if runtime:
            overlay = json.loads(runtime)
            if overlay.get("control_fingerprint") == self._control_fingerprint:
                src = overlay["link"]
        em = self.cfg.env_master
        prior_identity = (self.cfg.master_hs, self.cfg.master_user, self.cfg.manager_mxid)
        self.cfg.master_hs = (src.get("master_hs_url") or em["master_hs"] or "").rstrip("/")
        self.cfg.master_user = src.get("master_user") or em["master_user"] or ""
        self.cfg.master_token = src.get("master_token") or em["master_token"] or ""
        self.cfg.manager_mxid = src.get("manager_mxid") or em["manager_mxid"] or ""
        self.cfg.master_space = src.get("master_space") or em["master_space"] or ""
        connected = bool(self.cfg.master_hs and self.cfg.master_user and self.cfg.master_token and self.cfg.master_space)
        if connected:
            if prior_identity != (self.cfg.master_hs, self.cfg.master_user, self.cfg.manager_mxid):
                self.cfg.master_enroll_url = ""
                self.cfg.master_authority_id = ""
                self.cfg.master_data_epoch = ""
            self.cfg.master_enroll_url = (src.get("master_enroll_url") or em.get("master_enroll_url") or "").rstrip("/")
            self.cfg.master_authority_id = src.get("master_authority_id") or em.get("master_authority_id") or ""
            self.cfg.master_data_epoch = src.get("master_data_epoch") or em.get("master_data_epoch") or ""
            self.destination_binding(self.cfg.master_authority_id, self.cfg.master_data_epoch)
            self.meta_set("cleanup_connection", json.dumps({key: getattr(self.cfg, key) for key in
                ("master_hs", "master_user", "master_token", "manager_mxid", "master_space")}))
        return connected

    @staticmethod
    def retry_delay(error, attempt=0):
        """Honor Matrix/server rate limits; jitter ordinary transient backoff."""
        import random
        delay = None
        if isinstance(error, urllib.error.HTTPError) and error.code == 429:
            try:
                delay = float((error.headers or {}).get("Retry-After"))
            except (TypeError, ValueError):
                try:
                    delay = float(json.loads(error.read()).get("retry_after_ms")) / 1000
                except (ValueError, TypeError, AttributeError):
                    pass
        if delay is not None:
            return max(0.1, delay)  # never shorten an explicit server limit
        return min(60.0, 2 ** min(attempt, 6)) * random.uniform(0.8, 1.0)

    def run_stage(self, name, action):
        """Failure isolation: contacts/archive failures cannot stop ingestion."""
        schedules = getattr(self, "_stage_retry", {})
        self._stage_retry = schedules
        until, attempt = schedules.get(name, (0, 0))
        if time.monotonic() < until:
            return False
        # One consent-policy read per stage pass, never reused across passes:
        # the account default decides rooms, so a stale cached copy would keep
        # mirroring (or keep refusing) after the holder changed it.
        self._pass_policy = None
        try:
            action()
            schedules.pop(name, None)
            self.db.execute("DELETE FROM meta WHERE k=?", ("stage_error:" + name,))
            self.db.commit()
            return True
        except (MasterUnreachable, urllib.error.HTTPError, urllib.error.URLError,
                OSError, ValueError, sqlite3.Error) as exc:
            delay = self.retry_delay(exc, attempt)
            schedules[name] = (time.monotonic() + delay, attempt + 1)
            # No exception text: database/network messages can contain PII.
            try:
                self.meta_set("stage_error:" + name, type(exc).__name__)
            except sqlite3.Error:
                log.error("unable to persist sync health; uplink state storage needs attention")
            log.warning("sync stage %s failed (%s); retry in %.1fs", name, type(exc).__name__, delay)
            return False

    def retired_request(self, connection, method, path, body):
        return _mx(connection["master_hs"], connection["master_token"], method, path, body, timeout=15)

    def retry_revocations(self):
        row = self.db.execute("SELECT local_room_id,attempts FROM mirror_lifecycle "
                              "WHERE status='revoking' AND next_attempt<=? "
                              "ORDER BY next_attempt,rowid LIMIT 1", (time.time(),)).fetchone()
        if row:
            self.run_cleanup("mirror_lifecycle", "local_room_id=?", (row[0],), row[1],
                             lambda: self.delete_mirror(row[0]))

    def run_cleanup(self, table, where, keys, attempt, action):
        """One bounded room per stage turn; failed rooms cannot starve others.

        Only internal fixed table/column names reach this helper. Room failures
        carry their own durable deadline instead of suspending the whole stage.
        Database failures still escape to run_stage's storage-error handling.
        """
        try:
            action()
        except (MasterUnreachable, urllib.error.HTTPError, urllib.error.URLError,
                OSError, ValueError) as exc:
            delay = self.retry_delay(exc, attempt)
            self.db.execute("UPDATE " + table + " SET next_attempt=?,attempts=?,error=? WHERE " + where,
                            (time.time() + delay, attempt + 1, type(exc).__name__) + keys)
            self.db.commit()
            log.warning("room cleanup failed (%s); retry in %.1fs", type(exc).__name__, delay)

    def run(self):
        log.info("uplink starting: local=%s (master resolved per-loop from env or "
                 "com.jkali.master_link account-data)", self.cfg.local_hs)
        while True:
            try:
                resolved = []
                config_ok = self.run_stage("configuration", lambda: resolved.append(self.refresh_master_config()))
                connected = config_ok and bool(resolved and resolved[0])
                self._conn_state = connected
                self.run_stage("policy_control", self.crm_local_once)
                # Cleanup retains the last known credential on explicit unlink;
                # no fresh messages or proposals are dispatched while disabled.
                self.run_stage("revocation", self.retry_revocations)
                self.run_stage("retired_revocation", self.retry_retired_mirrors)
                # F7: the teammate's OWN scheduled sends are local-only work and
                # must fire whether or not the master is reachable or the
                # organization link is on — hence above both gates below.
                self.run_stage("scheduled", self.scheduled_once)
                if time.monotonic() - getattr(self, "_last_health", float("-inf")) >= 30:
                    self._last_health = time.monotonic()
                    self.run_stage("health", self.publish_health)
                if not connected:
                    time.sleep(5)
                    continue
                if self.meta_get(MIGRATED_FLAG) != "1":
                    self.run_stage("migration", self.migrate_explicit_levels)
                    if self.meta_get(MIGRATED_FLAG) != "1":
                        time.sleep(1)
                        continue  # D0 barrier before ANY archive/Direct dispatch
                now = time.monotonic()
                if now - self._last_reconcile >= self.cfg.reconcile_ms / 1000.0:
                    self._last_reconcile = now  # throttle even on failed reconcile
                    self.run_stage("reconcile", self.reconcile)
                    # Right after reconcile, on the same cadence: it consumes
                    # that pass's rooms.invite (see join_invites). If reconcile
                    # failed before its /sync there is nothing to consume and
                    # this is a no-op; if it failed after, the invites are still
                    # good — a mirroring failure is no reason to refuse a join.
                    self.run_stage("invites", self.join_invites)
                if now - getattr(self, "_last_recovery", float("-inf")) >= 60:
                    self._last_recovery = now
                    self.run_stage("recovery", self.refresh_recovery)
                self.run_stage("ingestion", self.tail_once)
                if self.meta_get("link_disabled") == "1":
                    continue
                self.run_stage("delivery", self.deliver_pending)
                self.run_stage("receipts", self.flush_read_state)
                self.run_stage("message_receipts", lambda: message_receipts.flush(self))
                def proposals():
                    self.ensure_proposal_rooms()
                    self.pull_proposals()
                    self.deliver_proposal_pending()
                    self.scheduled_manager_once()   # F7 manager-timed, below the connectivity gate
                self.run_stage("proposals", proposals)
                from proposal_status import relay as relay_proposal_status
                self.run_stage("proposal_status", lambda: relay_proposal_status(self))
                self.run_stage("crm_control", self.crm_master_once)
                self.run_stage("history", self.history_slice)
                self.run_stage("receipt_recovery", lambda: message_receipts.recover_target(self))
                self.run_stage("conversation_tracking", self.conversation_tracking_once)
                self.run_stage("media", self.retry_media_slice)
                last_contacts = getattr(self, "_last_contacts", float("-inf"))
                if now - last_contacts >= self.cfg.reconcile_ms / 1000.0:
                    self._last_contacts = now
                    self.run_stage("contacts", self.mirror_contacts)
                time.sleep(0.1)
            except KeyboardInterrupt:
                log.info("uplink stopping")
                return


def main():
    cfg = Config(os.environ)
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    Uplink(cfg).run()


if __name__ == "__main__":
    main()
