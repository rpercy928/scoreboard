# review_api.py
#
# Pickleball Eye — referee review requests (Referee Review spec, step 3).
#
# A replay station asks for a ruling on a clip it already has (by clip ID).
# Referee iPads check every 2 seconds for requests on the courts they cover,
# claim one (first referee wins), review the clip, and send IN / OUT / UNKNOWN.
# The replay station checks its own request every 2 seconds and sees the
# ruling. No push and no event streams: every device simply asks.
#
#   Replay station
#     POST /api/review/requests                 ask for a ruling
#     GET  /api/review/requests/{id}            status check (every 2 s)
#     POST /api/review/requests/{id}/cancel     players cancel
#
#   Referee
#     GET  /api/review/requests?courts=1-3,5&referee=Mike   open requests (every 2 s)
#     POST /api/review/requests/{id}/claim      first referee wins
#     POST /api/review/requests/{id}/release    back to the open list
#     POST /api/review/requests/{id}/ruling     in | out | unknown
#
# Rules (spec Rev 7):
#   - One open request per court. A second one is refused (409 court_busy)
#     unless the body says "replace": true, which cancels the open one first.
#   - Claim: first referee wins; another referee gets 409 with claimedBy.
#     Claiming again by the same referee is fine and refreshes the claim.
#   - A claim untouched for CLAIM_IDLE_SECONDS goes back to the open list.
#     "Touched" = claimed or claimed again. While a referee is reviewing, his
#     app should claim again every ~30 s to keep it.
#   - A request nobody claims for UNCLAIMED_SECONDS expires ("No referee
#     available" on the replay station).
#   - A ruling on a cancelled request is refused (410 withdrawn).
#   - Finished requests (ruled, cancelled, expired) stay readable for
#     CLOSED_KEEP_SECONDS so the replay station can pick up the result.
#
# Requests live in memory only: a server restart clears them. Acceptable for a
# live event. The clip itself is the saved replay in buffer_api's clip folder;
# open requests report their clip IDs (pinned_clip_ids) so the clip cleanup
# never deletes a clip that is being reviewed.
#
# Same shape as buffer_api / cameras_api: the rules live in ReviewStore (plain
# Python, testable with a fake clock and no server) and make_review_router()
# wraps them in endpoints.
#
import os
import re
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional, Set

from fastapi import APIRouter, Body, Header, HTTPException, Query

UNCLAIMED_SECONDS = int(os.getenv("PBE_REVIEW_UNCLAIMED_SECONDS", "300"))   # 5 min
CLAIM_IDLE_SECONDS = int(os.getenv("PBE_REVIEW_CLAIM_IDLE_SECONDS", "120")) # 2 min
CLOSED_KEEP_SECONDS = 600                                                   # 10 min
REFEREE_ON_DUTY_SECONDS = 30      # a referee is on duty if he checked in this recently

RULINGS = ("in", "out", "unknown")
OPEN = ("pending", "claimed")


# ---------------------------------------------------------------------------
# Small helpers (pure, unit-testable)
# ---------------------------------------------------------------------------
def normalize_court(value) -> str:
    """'court1' / 'Court 1' / '1' / 1  ->  'court1'. Empty string if unusable."""
    s = str(value if value is not None else "").strip().lower().replace(" ", "")
    if s.startswith("court"):
        s = s[len("court"):]
    return f"court{int(s)}" if s.isdigit() and int(s) > 0 else ""


def parse_courts(text: str) -> Optional[Set[str]]:
    """'1,3,4-6,8-10' -> {'court1','court3','court4',...}. Spaces ignored.
    Blank or nothing usable -> None, meaning all courts. Same rules as the
    app's Courts covered field: ranges over 99 courts are ignored as typos."""
    out: Set[str] = set()
    for part in (text or "").replace(" ", "").split(","):
        ends = [p for p in part.split("-")]
        if len(ends) == 1 and ends[0].isdigit() and int(ends[0]) > 0:
            out.add(f"court{int(ends[0])}")
        elif (len(ends) == 2 and ends[0].isdigit() and ends[1].isdigit()
              and 0 < int(ends[0]) <= int(ends[1]) and int(ends[1]) - int(ends[0]) < 100):
            out.update(f"court{n}" for n in range(int(ends[0]), int(ends[1]) + 1))
    return out or None


def clean_name(value) -> str:
    """Referee name as shown to players. Trimmed, at most 40 characters."""
    return re.sub(r"\s+", " ", str(value or "")).strip()[:40]


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------
class ReviewError(Exception):
    """A request the rules refuse. status = HTTP code, body = JSON detail."""
    def __init__(self, status: int, body: dict):
        super().__init__(body.get("error", "error"))
        self.status = status
        self.body = body


class ReviewStore:
    def __init__(self, now_fn: Callable[[], float] = time.time,
                 unclaimed_seconds: float = UNCLAIMED_SECONDS,
                 claim_idle_seconds: float = CLAIM_IDLE_SECONDS,
                 closed_keep_seconds: float = CLOSED_KEEP_SECONDS):
        self._now = now_fn
        self.unclaimed_seconds = unclaimed_seconds
        self.claim_idle_seconds = claim_idle_seconds
        self.closed_keep_seconds = closed_keep_seconds
        self._lock = threading.Lock()
        self._requests: Dict[str, dict] = {}
        self._referees: Dict[str, dict] = {}     # name -> {"courts": set|None, "seenUnix": t}

    # -- housekeeping (run before every operation) --------------------------
    def _tidy(self, now: float) -> None:
        for r in list(self._requests.values()):
            if r["status"] == "claimed" and now - r["touchedUnix"] >= self.claim_idle_seconds:
                r.update(status="pending", claimedBy=None, claimedUnix=None)
                r["pendingSinceUnix"] = now
            if r["status"] == "pending" and now - r["pendingSinceUnix"] >= self.unclaimed_seconds:
                r.update(status="expired", closedUnix=now)
            if r["status"] not in OPEN and now - (r["closedUnix"] or now) >= self.closed_keep_seconds:
                del self._requests[r["requestId"]]

    def _get(self, request_id: str) -> dict:
        r = self._requests.get(request_id)
        if r is None:
            raise ReviewError(404, {"error": "unknown_request",
                                    "detail": "Request not found (finished long ago, or the server restarted)."})
        return r

    @staticmethod
    def _public(r: dict, now: float) -> dict:
        out = {k: v for k, v in r.items() if k not in ("touchedUnix", "pendingSinceUnix")}
        out["waitingSeconds"] = int(now - r["requestedUnix"])
        return out

    def _open_on_court(self, court: str) -> Optional[dict]:
        for r in self._requests.values():
            if r["court"] == court and r["status"] in OPEN:
                return r
        return None

    # -- replay station -------------------------------------------------------
    def create(self, clip_id: str, court, line: str, device_id: str,
               replace: bool = False) -> dict:
        court = normalize_court(court)
        if not court:
            raise ReviewError(400, {"error": "bad_court"})
        if not clip_id:
            raise ReviewError(400, {"error": "missing_clip_id"})
        with self._lock:
            now = self._now()
            self._tidy(now)
            existing = self._open_on_court(court)
            if existing is not None:
                if not replace:
                    raise ReviewError(409, {
                        "error": "court_busy",
                        "detail": f"{court} already has a request waiting.",
                        "requestId": existing["requestId"],
                        "requestedUnix": existing["requestedUnix"],
                        "status": existing["status"],
                    })
                existing.update(status="cancelled", closedUnix=now, cancelReason="replaced")
            rid = uuid.uuid4().hex[:10]
            r = {
                "requestId": rid, "clipId": clip_id, "court": court,
                "line": str(line or ""), "deviceId": str(device_id or ""),
                "status": "pending", "requestedUnix": now,
                "claimedBy": None, "claimedUnix": None,
                "ruling": None, "ruledBy": None, "ruledUnix": None,
                "closedUnix": None, "cancelReason": None,
                "touchedUnix": now, "pendingSinceUnix": now,
            }
            self._requests[rid] = r
            return self._public(r, now)

    def status(self, request_id: str) -> dict:
        with self._lock:
            now = self._now()
            self._tidy(now)
            return self._public(self._get(request_id), now)

    def cancel(self, request_id: str) -> dict:
        with self._lock:
            now = self._now()
            self._tidy(now)
            r = self._get(request_id)
            if r["status"] in OPEN:
                r.update(status="cancelled", closedUnix=now, cancelReason="players")
            return self._public(r, now)          # cancelling a finished request is harmless

    # -- referee --------------------------------------------------------------
    def list_open(self, courts_text: str = "", referee: str = "") -> dict:
        courts = parse_courts(courts_text)
        name = clean_name(referee)
        with self._lock:
            now = self._now()
            self._tidy(now)
            if name:
                self._referees[name] = {"courts": courts, "seenUnix": now}
            rows = [self._public(r, now) for r in self._requests.values()
                    if r["status"] in OPEN and (courts is None or r["court"] in courts)]
        rows.sort(key=lambda r: r["requestedUnix"])               # oldest first
        return {
            "serverUnix": now,
            "requests": [r for r in rows if r["claimedBy"] != name or not name],
            "yours": [r for r in rows if name and r["claimedBy"] == name],
        }

    def claim(self, request_id: str, referee: str) -> dict:
        name = clean_name(referee)
        if not name:
            raise ReviewError(400, {"error": "missing_referee"})
        with self._lock:
            now = self._now()
            self._tidy(now)
            r = self._get(request_id)
            if r["status"] not in OPEN:
                raise ReviewError(410, {"error": "closed", "status": r["status"],
                                        "detail": self._closed_text(r)})
            if r["status"] == "claimed" and r["claimedBy"] != name:
                raise ReviewError(409, {"error": "taken", "claimedBy": r["claimedBy"],
                                        "detail": f"Ref {r['claimedBy']} is reviewing this request."})
            if r["status"] == "pending":
                r.update(status="claimed", claimedBy=name, claimedUnix=now)
            r["touchedUnix"] = now
            return self._public(r, now)

    def release(self, request_id: str, referee: str) -> dict:
        name = clean_name(referee)
        with self._lock:
            now = self._now()
            self._tidy(now)
            r = self._get(request_id)
            if r["status"] == "claimed":
                if r["claimedBy"] != name:
                    raise ReviewError(409, {"error": "taken", "claimedBy": r["claimedBy"]})
                r.update(status="pending", claimedBy=None, claimedUnix=None)
                r["pendingSinceUnix"] = now
            return self._public(r, now)          # releasing an unclaimed request is harmless

    def rule(self, request_id: str, referee: str, ruling: str) -> dict:
        name = clean_name(referee)
        ruling = str(ruling or "").strip().lower()
        if not name:
            raise ReviewError(400, {"error": "missing_referee"})
        if ruling not in RULINGS:
            raise ReviewError(400, {"error": "bad_ruling", "detail": "ruling must be in, out or unknown"})
        with self._lock:
            now = self._now()
            self._tidy(now)
            r = self._get(request_id)
            if r["status"] == "cancelled":
                raise ReviewError(410, {"error": "withdrawn", "court": r["court"],
                                        "detail": f"Withdrawn by {r['court'].replace('court', 'Court ')}."})
            if r["status"] not in OPEN:
                raise ReviewError(410, {"error": "closed", "status": r["status"],
                                        "detail": self._closed_text(r)})
            if r["status"] == "claimed" and r["claimedBy"] != name:
                raise ReviewError(409, {"error": "taken", "claimedBy": r["claimedBy"]})
            # A pending request may be ruled directly: it happens when a long
            # review let the claim lapse and nobody else took it.
            r.update(status="ruled", ruling=ruling, ruledBy=name, ruledUnix=now,
                     claimedBy=r["claimedBy"] or name, closedUnix=now)
            return self._public(r, now)

    # -- for app.py -----------------------------------------------------------
    def pinned_clip_ids(self) -> Set[str]:
        """Clip IDs of open requests. The clip cleanup must not delete these."""
        with self._lock:
            self._tidy(self._now())
            return {r["clipId"] for r in self._requests.values() if r["status"] in OPEN}

    def referees_on_duty(self, court: str = "") -> List[str]:
        """Referees who checked in within REFEREE_ON_DUTY_SECONDS, optionally
        only those covering `court`. For later (show REF only when on duty)."""
        c = normalize_court(court) if court else ""
        with self._lock:
            now = self._now()
            return sorted(n for n, v in self._referees.items()
                          if now - v["seenUnix"] <= REFEREE_ON_DUTY_SECONDS
                          and (not c or v["courts"] is None or c in v["courts"]))

    @staticmethod
    def _closed_text(r: dict) -> str:
        if r["status"] == "ruled":
            return f"Already ruled {str(r['ruling']).upper()} by Ref {r['ruledBy']}."
        if r["status"] == "expired":
            return "Expired: no referee took it in time."
        return "Withdrawn by the players."


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
def make_review_router(store: ReviewStore,
                       clip_exists: Callable[[str], bool],
                       token: Optional[str] = None) -> APIRouter:
    """clip_exists(clip_id) -> True if the saved clip is on disk (in production:
    a check in buffer_api's clip folder). token: same PBE_API_TOKEN rule as
    /replay and /cameras."""
    tok = os.getenv("PBE_API_TOKEN", "") if token is None else token

    def check_token(authorization: Optional[str]) -> None:
        if not tok:
            return
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing bearer token")
        if authorization.split(" ", 1)[1].strip() != tok:
            raise HTTPException(status_code=403, detail="Invalid token")

    def run(fn, *args):
        try:
            return fn(*args)
        except ReviewError as e:
            raise HTTPException(status_code=e.status, detail=e.body)

    router = APIRouter()

    # -- replay station --------------------------------------------------------
    @router.post("/api/review/requests")
    def create_request(body: dict = Body(...),
                       authorization: Optional[str] = Header(default=None)):
        check_token(authorization)
        clip_id = str(body.get("clipId") or "")
        if clip_id and not clip_exists(clip_id):
            raise HTTPException(status_code=404, detail={
                "error": "unknown_clip", "detail": f"clip '{clip_id}' is not on the server"})
        return run(store.create, clip_id, body.get("court"), body.get("line", ""),
                   body.get("deviceId", ""), bool(body.get("replace", False)))

    @router.get("/api/review/requests/{request_id}")
    def request_status(request_id: str,
                       authorization: Optional[str] = Header(default=None)):
        check_token(authorization)
        return run(store.status, request_id)

    @router.post("/api/review/requests/{request_id}/cancel")
    def cancel_request(request_id: str,
                       authorization: Optional[str] = Header(default=None)):
        check_token(authorization)
        return run(store.cancel, request_id)

    # -- referee ---------------------------------------------------------------
    @router.get("/api/review/requests")
    def open_requests(courts: str = Query(default="", description="e.g. 1-3,5 ; blank = all"),
                      referee: str = Query(default="", description="referee name"),
                      authorization: Optional[str] = Header(default=None)):
        check_token(authorization)
        return store.list_open(courts, referee)

    @router.post("/api/review/requests/{request_id}/claim")
    def claim_request(request_id: str, body: dict = Body(...),
                      authorization: Optional[str] = Header(default=None)):
        check_token(authorization)
        return run(store.claim, request_id, body.get("referee", ""))

    @router.post("/api/review/requests/{request_id}/release")
    def release_request(request_id: str, body: dict = Body(...),
                        authorization: Optional[str] = Header(default=None)):
        check_token(authorization)
        return run(store.release, request_id, body.get("referee", ""))

    @router.post("/api/review/requests/{request_id}/ruling")
    def rule_request(request_id: str, body: dict = Body(...),
                     authorization: Optional[str] = Header(default=None)):
        check_token(authorization)
        return run(store.rule, request_id, body.get("referee", ""), body.get("ruling", ""))

    return router
