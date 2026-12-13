import asyncio
import logging
import os
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from fastapi import HTTPException
from supabase import Client

from models import next_bid_increment

logger = logging.getLogger("auction_engine")

ALL_TEAMS = ["CSK", "MI", "RCB", "KKR", "DC", "SRH", "RR", "PBKS", "GT", "LSG"]

RET_PLANS: Dict[str, List[float]] = {
    "18_14_11_18_14_8": [18.0, 14.0, 11.0, 18.0, 14.0, 8.0],
    "18_14_11": [18.0, 14.0, 11.0],
    "18_14_8": [18.0, 14.0, 8.0],
}


def get_slabs(room: Optional[Dict[str, Any]]) -> List[float]:
    plan = (room or {}).get("ret_plan") or "18_14_11_18_14_8"
    return RET_PLANS.get(plan, RET_PLANS["18_14_11_18_14_8"])


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat()


def parse_ts(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    return datetime.fromisoformat(val.replace("Z", "+00:00"))


class AuctionEngine:
    def __init__(self, sb: Client):
        self.sb = sb
        self._locks: Dict[str, asyncio.Lock] = {}
        self._closed_lots: Dict[str, Set[int]] = {}
        self._known_human_teams: Dict[str, Set[str]] = {}
        self._players_cache: Dict[int, Dict[str, Any]] = {}
        self._task: Optional[asyncio.Task] = None
        self.ai_enabled = os.getenv("AI_ENABLED", "false").lower() == "true"

    def lock_for(self, code: str) -> asyncio.Lock:
        if code not in self._locks:
            self._locks[code] = asyncio.Lock()
        return self._locks[code]

    async def start(self):
        await self._load_players_cache()
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task:
            self._task.cancel()

    async def _load_players_cache(self):
        res = await asyncio.to_thread(
            lambda: self.sb.table("players").select("*").limit(1000).execute()
        )
        self._players_cache = {p["id"]: p for p in (res.data or [])}

    async def _get_player(self, pid: int) -> Optional[Dict[str, Any]]:
        if pid not in self._players_cache:
            await self._load_players_cache()
        return self._players_cache.get(pid)

    def _get_room(self, code: str) -> Optional[Dict[str, Any]]:
        res = self.sb.table("rooms").select("*").eq("code", code).execute()
        return res.data[0] if res.data else None

    def _is_ai_room(self, room: Optional[Dict[str, Any]]) -> bool:
        if not room:
            return False
        mode = (room.get("mode") or "").strip().lower()
        return self.ai_enabled or bool(room.get("ai_enabled")) or mode == "ai"

    def _active_teams(self, code: str) -> Set[str]:
        mem_res = (
            self.sb.table("members")
            .select("team")
            .eq("room", code)
            .eq("removed", False)
            .execute()
        )
        return {m["team"] for m in (mem_res.data or []) if m.get("team")}

    def _detect_ai_handover_sync(self, room: Dict[str, Any]) -> None:
        """
        Detects when a friend joins mid-auction and claims an AI-controlled franchise,
        posting a live handover alert to the room chat.
        """
        code = room["code"]
        current_humans = self._active_teams(code)
        prev_humans = self._known_human_teams.get(code)
        if prev_humans is None:
            self._known_human_teams[code] = set(current_humans)
            return

        newly_claimed = current_humans - prev_humans
        self._known_human_teams[code] = set(current_humans)

        for team in sorted(newly_claimed):
            try:
                mem_res = (
                    self.sb.table("members")
                    .select("name")
                    .eq("room", code)
                    .eq("team", team)
                    .eq("removed", False)
                    .limit(1)
                    .execute()
                )
                m_name = mem_res.data[0]["name"] if mem_res.data else "A player"
                self.sb.table("chat").insert(
                    {
                        "room": code,
                        "name": "🤖 AI HANDOVER",
                        "msg": f"{m_name} joined mid-auction and took control of {team} from AI!",
                    }
                ).execute()
            except Exception as exc:
                logger.warning("AI handover chat notice skipped for %s/%s: %s", code, team, exc)

    async def _ensure_room_seeded(self, room: Dict[str, Any], apply_retentions: bool = False):
        """
        Ensures:
        1) Every retained player in Mode 2 is marked 'sold' (removed from auction pool).
        2) Every non-retained player across all teams is in room_players as 'pending' so they enter the auction.
        """
        code = room["code"]
        mode = (room.get("mode") or "m1").strip().lower()
        slabs = get_slabs(room)
        max_ret = len(slabs)

        if not self._players_cache:
            await self._load_players_cache()

        def _seed_sync():
            rt_res = self.sb.table("room_teams").select("*").eq("room", code).execute()
            existing_rt = {r["team"]: r for r in (rt_res.data or [])}
            missing_teams = [
                {"room": code, "team": t, "purse": 120.0, "rtm": 0 if mode != "m2" else None}
                for t in ALL_TEAMS
                if t not in existing_rt
            ]
            if missing_teams:
                self.sb.table("room_teams").insert(missing_teams).execute()

            retained_by_team: Dict[str, list] = {t: [] for t in ALL_TEAMS}
            retained_owner_slab: Dict[int, tuple] = {}
            if mode == "m2":
                ret_res = (
                    self.sb.table("retention")
                    .select("*")
                    .eq("room", code)
                    .eq("choice", "retain")
                    .order("id")
                    .execute()
                )
                for row in ret_res.data or []:
                    tm = row.get("team")
                    pid = row.get("pid")
                    if tm in retained_by_team and pid and len(retained_by_team[tm]) < max_ret:
                        idx = len(retained_by_team[tm])
                        slab = slabs[idx] if idx < len(slabs) else slabs[-1]
                        retained_by_team[tm].append(pid)
                        retained_owner_slab[pid] = (tm, slab)

            all_players = list(self._players_cache.values())
            pool_players = [p for p in all_players if p.get("pool") == "v2"] or all_players

            rp_res = self.sb.table("room_players").select("pid,status").eq("room", code).execute()
            existing_rp = {r["pid"]: r["status"] for r in (rp_res.data or [])}

            to_insert = []
            for p in pool_players:
                pid = p["id"]
                if pid in retained_owner_slab:
                    owner, slab = retained_owner_slab[pid]
                    if pid not in existing_rp:
                        to_insert.append({
                            "room": code,
                            "pid": pid,
                            "status": "sold",
                            "team": owner,
                            "price": slab,
                            "sold_at": iso(utc_now()),
                        })
                    elif existing_rp[pid] == "pending":
                        self.sb.table("room_players").update({
                            "status": "sold",
                            "team": owner,
                            "price": slab,
                            "sold_at": iso(utc_now()),
                        }).eq("room", code).eq("pid", pid).execute()
                else:
                    if pid not in existing_rp:
                        to_insert.append({"room": code, "pid": pid, "status": "pending"})

            if to_insert:
                for i in range(0, len(to_insert), 100):
                    self.sb.table("room_players").insert(to_insert[i : i + 100]).execute()

            if mode != "m2":
                self.sb.table("room_teams").update({"rtm": 0}).eq("room", code).execute()

            if apply_retentions and mode == "m2":
                for t in ALL_TEAMS:
                    plist = retained_by_team.get(t, [])
                    cost = sum(slabs[i] for i in range(len(plist)))
                    rtm_cards = max(0, 6 - len(plist))
                    cur_rt = existing_rt.get(t, {})
                    if cur_rt.get("rtm") is None or float(cur_rt.get("purse", 120.0)) == 120.0:
                        self.sb.table("room_teams").update({
                            "purse": round(max(0.0, 120.0 - cost), 2),
                            "rtm": rtm_cards,
                        }).eq("room", code).eq("team", t).execute()

        await asyncio.to_thread(_seed_sync)

    def _team_stats(self, code: str, team: str) -> Dict[str, Any]:
        rt_res = (
            self.sb.table("room_teams")
            .select("*")
            .eq("room", code)
            .eq("team", team)
            .execute()
        )
        rt = rt_res.data[0] if rt_res.data else {"purse": 120.0, "rtm": None}
        purse = float(rt["purse"]) if rt.get("purse") is not None else 120.0

        sold_res = (
            self.sb.table("room_players")
            .select("pid")
            .eq("room", code)
            .eq("team", team)
            .eq("status", "sold")
            .execute()
        )
        sold_pids = [r["pid"] for r in (sold_res.data or [])]
        squad_count = len(sold_pids)
        overseas_count = sum(
            1
            for pid in sold_pids
            if self._players_cache.get(pid, {}).get("country", "India") != "India"
        )

        ret_res = (
            self.sb.table("retention")
            .select("id")
            .eq("room", code)
            .eq("team", team)
            .eq("choice", "retain")
            .execute()
        )
        ret_count = len(ret_res.data or [])
        rtm_cards = (
            int(rt["rtm"])
            if rt.get("rtm") is not None and rt.get("rtm") != 1
            else max(0, 6 - ret_count)
        )
        return {
            "purse": purse,
            "squad": squad_count,
            "overseas": overseas_count,
            "rtm": rtm_cards,
        }

    def _can_acquire(
        self, room: Dict[str, Any], team: str, player: Dict[str, Any], price: float
    ) -> Optional[str]:
        stats = self._team_stats(room["code"], team)
        if stats["purse"] < price:
            return f"Insufficient purse (₹{stats['purse']:.2f} Cr left)"
        if stats["squad"] >= 25:
            return "Squad full (25/25)"
        if player.get("country", "India") != "India" and stats["overseas"] >= 8:
            return "Overseas limit reached (8/8)"
        return None

    # -------------------- PUBLIC API ACTIONS --------------------

    async def place_bid(
        self,
        code: str,
        uid: str,
        expected_cur: Optional[int] = None,
        expected_bid: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        First-team-wins per-room serialized bidding:
        - If multiple teams click BID at the exact same moment for the same price,
          ONLY the first team to acquire the room lock is accepted.
        - Later simultaneous requests receive 409 with the latest authoritative room state
          so they never accidentally auto-bid a higher price or bid on the next player.
        - Always resets countdown cleanly to full room.bid_sec.
        """
        async with self.lock_for(code):
            def _exec_bid() -> Dict[str, Any]:
                mem_res = (
                    self.sb.table("members")
                    .select("team,removed")
                    .eq("room", code)
                    .eq("uid", uid)
                    .execute()
                )
                mem = mem_res.data[0] if mem_res.data else None
                if not mem or mem.get("removed") or not mem.get("team"):
                    raise HTTPException(403, "Pick a franchise before bidding")
                team = mem["team"]

                room = self._get_room(code)
                if not room:
                    raise HTTPException(404, "Room not found")

                now = utc_now()
                now_ms = int(now.timestamp() * 1000)

                if room.get("status") != "live" or not room.get("cur"):
                    raise HTTPException(
                        409,
                        {"message": "Lot closed — moving to next player", "room": room, "server_ms": now_ms},
                    )
                if room.get("rtm_on"):
                    raise HTTPException(
                        400,
                        {"message": "RTM decision in progress", "room": room, "server_ms": now_ms},
                    )

                if expected_cur is not None and int(expected_cur) != int(room["cur"]):
                    raise HTTPException(
                        409,
                        {"message": "Player already changed", "room": room, "server_ms": now_ms},
                    )

                ends_at_cur = parse_ts(room.get("ends_at"))
                if ends_at_cur and now > (ends_at_cur + timedelta(milliseconds=250)):
                    raise HTTPException(
                        409,
                        {"message": "Time expired — hammer down!", "room": room, "server_ms": now_ms},
                    )

                prev_bidder = room.get("bidder") or None
                if prev_bidder == team:
                    raise HTTPException(
                        409,
                        {"message": "Your franchise already leads", "room": room, "server_ms": now_ms},
                    )

                player = self._players_cache.get(room["cur"])
                if not player:
                    res = self.sb.table("players").select("*").limit(1000).execute()
                    self._players_cache = {p["id"]: p for p in (res.data or [])}
                    player = self._players_cache.get(room["cur"])
                if not player:
                    raise HTTPException(404, "Player not found")

                cur_bid = float(room.get("bid") or 0)
                base_price = float(player.get("base") or 0.2)
                new_bid = (
                    round(cur_bid + next_bid_increment(cur_bid), 2)
                    if prev_bidder
                    else round(base_price, 2)
                )

                if expected_bid is not None and abs(round(float(expected_bid), 2) - new_bid) > 0.001:
                    raise HTTPException(
                        409,
                        {
                            "message": f"{prev_bidder} bid ₹{cur_bid:.2f} Cr first — tap again for ₹{new_bid:.2f} Cr",
                            "room": room,
                            "server_ms": now_ms,
                        },
                    )

                max_bid = float(room.get("max_bid") or 0)
                if max_bid > 0 and new_bid > max_bid:
                    raise HTTPException(400, f"Exceeds host max bid cap (₹{max_bid:.2f} Cr)")

                err = self._can_acquire(room, team, player, new_bid)
                if err:
                    raise HTTPException(400, err)

                bid_sec = max(3, min(30, int(room.get("bid_sec") or 6)))
                stamp_now = utc_now()
                new_ends_at = stamp_now + timedelta(seconds=bid_sec)

                q = (
                    self.sb.table("rooms")
                    .update(
                        {
                            "bid": new_bid,
                            "bidder": team,
                            "rtm_on": False,
                            "ends_at": iso(new_ends_at),
                            "left_ms": None,
                        }
                    )
                    .eq("code", code)
                    .eq("cur", room["cur"])
                    .eq("status", "live")
                )
                if prev_bidder is None:
                    q = q.is_("bidder", "null")
                else:
                    q = q.eq("bidder", prev_bidder)

                upd = q.execute()
                if upd.data:
                    return {
                        "ok": True,
                        "bid": new_bid,
                        "bidder": team,
                        "room": upd.data[0],
                        "server_ms": int(stamp_now.timestamp() * 1000),
                    }

                fresh = self._get_room(code)
                raise HTTPException(
                    409,
                    {
                        "message": "Another team bid first — tap again",
                        "room": fresh,
                        "server_ms": int(utc_now().timestamp() * 1000),
                    },
                )

            return await asyncio.to_thread(_exec_bid)

    async def handle_rtm(
        self, code: str, uid: str, action: str, amt: Optional[float], match: Optional[bool]
    ) -> Dict[str, Any]:
        async with self.lock_for(code):
            def _exec_rtm() -> Dict[str, Any]:
                room = self._get_room(code)
                if not room or not room.get("rtm_on") or not room.get("cur"):
                    raise HTTPException(400, "No active RTM window")

                mem_res = (
                    self.sb.table("members")
                    .select("team,removed")
                    .eq("room", code)
                    .eq("uid", uid)
                    .execute()
                )
                mem = mem_res.data[0] if mem_res.data else None
                team = mem["team"] if mem and not mem.get("removed") else None
                if not team:
                    raise HTTPException(403, "No active franchise")

                stage = int(room.get("rtm_stage") or 1)
                cur_bid = float(room.get("bid") or 0)
                player = self._players_cache.get(room["cur"])
                if not player:
                    raise HTTPException(404, "Player not found")

                if stage == 1:
                    if team != room.get("rtm_team"):
                        raise HTTPException(403, f"Only {room.get('rtm_team')} can act in RTM Stage 1")
                    if action == "respond" and match is False:
                        self._finalize_sale_sync(room, player, room["bidder"], cur_bid, use_rtm=False)
                    elif action == "raise":
                        if amt is None or round(amt, 2) < cur_bid:
                            raise HTTPException(400, f"RTM counter-offer must be at least ₹{cur_bid:.2f} Cr")
                        raised = round(amt, 2)
                        err = self._can_acquire(room, team, player, raised)
                        if err:
                            raise HTTPException(400, err)
                        now = utc_now()
                        ends_at = now + timedelta(seconds=7)
                        self.sb.table("rooms").update(
                            {
                                "bid": raised,
                                "rtm_stage": 2,
                                "ends_at": iso(ends_at),
                            }
                        ).eq("code", code).eq("cur", room["cur"]).execute()
                    else:
                        raise HTTPException(400, "Invalid RTM Stage 1 action")

                elif stage == 2:
                    if team != room.get("bidder"):
                        raise HTTPException(403, f"Only {room.get('bidder')} can decide in RTM Stage 2")
                    if action == "respond" and match is True:
                        err = self._can_acquire(room, team, player, cur_bid)
                        if err:
                            raise HTTPException(400, err)
                        self._finalize_sale_sync(room, player, room["bidder"], cur_bid, use_rtm=False)
                    elif action == "respond" and match is False:
                        self._finalize_sale_sync(room, player, room["rtm_team"], cur_bid, use_rtm=True)
                    else:
                        raise HTTPException(400, "Invalid RTM Stage 2 action")
                else:
                    raise HTTPException(400, "Invalid RTM state")

                return {
                    "ok": True,
                    "room": self._get_room(code),
                    "server_ms": int(utc_now().timestamp() * 1000),
                }

            return await asyncio.to_thread(_exec_rtm)

    async def host_control(self, code: str, uid: str, act: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        async with self.lock_for(code):
            room = await asyncio.to_thread(self._get_room, code)
            if not room:
                raise HTTPException(404, "Room not found")
            if str(room.get("admin")) != str(uid):
                raise HTTPException(403, "Only the room host can perform this action")

            if act in ("start", "finish_retention"):
                mode = (room.get("mode") or "m1").strip().lower()
                apply_ret = mode == "m2" and (act == "finish_retention" or room.get("phase") == "retention")
                await self._ensure_room_seeded(room, apply_retentions=apply_ret)

            def _exec_ctrl() -> Dict[str, Any]:
                r = self._get_room(code)
                now = utc_now()
                if act in ("start", "finish_retention"):
                    if r.get("status") == "live" and r.get("phase") == "auction" and r.get("cur"):
                        return {
                            "ok": True,
                            "room": r,
                            "server_ms": int(now.timestamp() * 1000),
                        }
                    self._closed_lots[code] = set()
                    self._known_human_teams[code] = self._active_teams(code)
                    sec = max(3, min(30, int(r.get("bid_sec") or 6)))
                    is_ai_mode = (r.get("mode") or "").strip().lower() == "ai"
                    upd_start: Dict[str, Any] = {
                        "status": "live",
                        "phase": "auction",
                        "late_join": True,
                        "rtm_on": False,
                        "bid_sec": sec,
                        "cur": None,
                        "bid": 0,
                        "bidder": None,
                        "res_kind": None,
                        "res_pid": None,
                        "next_at": iso(now),
                    }
                    if is_ai_mode:
                        upd_start["ai_enabled"] = True

                    try:
                        self.sb.table("rooms").update(upd_start).eq("code", code).execute()
                    except Exception:
                        upd_start.pop("ai_enabled", None)
                        self.sb.table("rooms").update(upd_start).eq("code", code).execute()

                    self._advance_next_lot_sync(self._get_room(code), extra_sec=1.0)

                elif act == "settings" and payload:
                    upd_fields: Dict[str, Any] = {}
                    if "bid_sec" in payload:
                        new_sec = max(3, min(30, int(payload["bid_sec"])))
                        upd_fields["bid_sec"] = new_sec
                        if r.get("status") == "live" and r.get("cur"):
                            upd_fields["ends_at"] = iso(now + timedelta(seconds=new_sec))
                    if "max_bid" in payload:
                        upd_fields["max_bid"] = float(payload["max_bid"] or 0)
                    if "ret_plan" in payload and payload["ret_plan"] in RET_PLANS:
                        upd_fields["ret_plan"] = payload["ret_plan"]
                    if "late_join" in payload:
                        upd_fields["late_join"] = bool(payload["late_join"])
                    if "spectators" in payload:
                        upd_fields["spectators"] = bool(payload["spectators"])
                    if "ret_visible" in payload:
                        upd_fields["ret_visible"] = bool(payload["ret_visible"])
                    if "listed" in payload:
                        upd_fields["listed"] = bool(payload["listed"])
                    if "ai_enabled" in payload:
                        upd_fields["ai_enabled"] = bool(payload["ai_enabled"])
                    if upd_fields:
                        try:
                            self.sb.table("rooms").update(upd_fields).eq("code", code).execute()
                        except Exception:
                            upd_fields.pop("ret_plan", None)
                            upd_fields.pop("ai_enabled", None)
                            if upd_fields:
                                self.sb.table("rooms").update(upd_fields).eq("code", code).execute()

                elif act == "pause" and r.get("status") == "live":
                    ends_at = parse_ts(r.get("ends_at"))
                    left_ms = max(1000, int((ends_at - now).total_seconds() * 1000)) if ends_at else 5000
                    self.sb.table("rooms").update(
                        {"status": "paused", "left_ms": left_ms}
                    ).eq("code", code).execute()

                elif act == "resume" and r.get("status") == "paused":
                    left_ms = int(r.get("left_ms") or 5000)
                    ends_at = now + timedelta(milliseconds=left_ms)
                    self.sb.table("rooms").update(
                        {"status": "live", "ends_at": iso(ends_at), "left_ms": None}
                    ).eq("code", code).execute()

                elif act == "skip" and r.get("cur"):
                    player = self._players_cache.get(r["cur"])
                    if player:
                        self._mark_unsold_sync(r, player)

                elif act == "end":
                    self._known_human_teams.pop(code, None)
                    self.sb.table("rooms").update(
                        {"status": "ended", "cur": None, "rtm_on": False}
                    ).eq("code", code).execute()

                return {
                    "ok": True,
                    "room": self._get_room(code),
                    "server_ms": int(utc_now().timestamp() * 1000),
                }

            return await asyncio.to_thread(_exec_ctrl)

    # -------------------- BACKGROUND ENGINE LOOP --------------------

    async def _loop(self):
        while True:
            try:
                res = await asyncio.to_thread(
                    lambda: (
                        self.sb.table("rooms")
                        .select("code")
                        .eq("status", "live")
                        .neq("phase", "retention")
                        .execute()
                    )
                )
                for row in res.data or []:
                    await self._tick_room(row["code"])
            except Exception as exc:
                logger.exception("Auction loop error: %s", exc)
            await asyncio.sleep(0.08)

    async def _tick_room(self, code: str):
        async with self.lock_for(code):
            def _tick_sync():
                room = self._get_room(code)
                if not room or room.get("status") != "live" or room.get("phase") == "retention":
                    return

                is_ai_active = self._is_ai_room(room)
                if is_ai_active:
                    self._detect_ai_handover_sync(room)

                now = utc_now()
                cur_pid = room.get("cur")

                if not cur_pid:
                    target = parse_ts(room.get("next_at")) or parse_ts(room.get("res_until"))
                    if not target or now >= target:
                        self._advance_next_lot_sync(room)
                    return

                rp_cur = (
                    self.sb.table("room_players")
                    .select("status")
                    .eq("room", code)
                    .eq("pid", cur_pid)
                    .execute()
                )
                if rp_cur.data and rp_cur.data[0].get("status") != "pending":
                    self.sb.table("rooms").update({"cur": None}).eq("code", code).eq("cur", cur_pid).execute()
                    self._advance_next_lot_sync(self._get_room(code))
                    return

                player = self._players_cache.get(cur_pid)
                if not player:
                    self.sb.table("rooms").update({"cur": None}).eq("code", code).eq("cur", cur_pid).execute()
                    self._advance_next_lot_sync(self._get_room(code))
                    return

                ends_at = parse_ts(room.get("ends_at"))
                if not ends_at:
                    return

                if now >= ends_at:
                    if room.get("rtm_on"):
                        stage = int(room.get("rtm_stage") or 1)
                        cur_bid = float(room.get("bid") or 0)
                        if stage == 1:
                            self._finalize_sale_sync(room, player, room["bidder"], cur_bid, use_rtm=False)
                        else:
                            self._finalize_sale_sync(room, player, room["rtm_team"], cur_bid, use_rtm=True)
                    else:
                        if not room.get("bidder"):
                            self._mark_unsold_sync(room, player)
                        else:
                            self._handle_hammer_down_sync(room, player)
                    return

                if is_ai_active and not room.get("rtm_on"):
                    remaining_s = (ends_at - now).total_seconds()
                    bid_sec = int(room.get("bid_sec") or 6)
                    if 0.6 <= remaining_s <= max(1.2, bid_sec - 0.8) and random.random() < 0.22:
                        self._try_ai_bid_sync(room, player)

            await asyncio.to_thread(_tick_sync)

    def _handle_hammer_down_sync(self, room: Dict[str, Any], player: Dict[str, Any]):
        bidder = room["bidder"]
        cur_bid = float(room["bid"])
        orig_team = player.get("team26") or player.get("cur_team")
        active = self._active_teams(room["code"])

        if (
            (room.get("mode") or "").strip().lower() == "m2"
            and orig_team
            and orig_team != bidder
            and orig_team in active
        ):
            stats = self._team_stats(room["code"], orig_team)
            can_buy = self._can_acquire(room, orig_team, player, cur_bid) is None
            if stats["rtm"] > 0 and can_buy:
                ends_at = utc_now() + timedelta(seconds=7)
                self.sb.table("rooms").update(
                    {
                        "rtm_on": True,
                        "rtm_team": orig_team,
                        "rtm_stage": 1,
                        "rtm_orig_bid": cur_bid,
                        "ends_at": iso(ends_at),
                    }
                ).eq("code", room["code"]).eq("cur", player["id"]).execute()
                return

        self._finalize_sale_sync(room, player, bidder, cur_bid, use_rtm=False)

    def _is_set_done(self, code: str, player: Dict[str, Any]) -> bool:
        set_order = player.get("set_order") or 1
        pend = (
            self.sb.table("room_players")
            .select("pid")
            .eq("room", code)
            .eq("status", "pending")
            .neq("pid", player["id"])
            .execute()
        )
        for row in pend.data or []:
            p = self._players_cache.get(row["pid"])
            if p and (p.get("set_order") or 1) == set_order:
                return False
        return True

    def _finalize_sale_sync(
        self,
        room: Dict[str, Any],
        player: Dict[str, Any],
        winner_team: str,
        price: float,
        use_rtm: bool,
    ):
        code = room["code"]
        pid = int(player["id"])
        closed = self._closed_lots.setdefault(code, set())
        if pid in closed:
            return

        chk = (
            self.sb.table("room_players")
            .select("status")
            .eq("room", code)
            .eq("pid", pid)
            .execute()
        )
        if not chk.data or chk.data[0].get("status") != "pending":
            closed.add(pid)
            return

        closed.add(pid)
        set_done = self._is_set_done(code, player)
        self.sb.rpc(
            "commit_lot_sale",
            {
                "p_code": code,
                "p_pid": pid,
                "p_team": winner_team,
                "p_price": price,
                "p_use_rtm": use_rtm,
                "p_set_done": set_done,
            },
        ).execute()

    def _mark_unsold_sync(self, room: Dict[str, Any], player: Dict[str, Any]):
        code = room["code"]
        pid = int(player["id"])
        closed = self._closed_lots.setdefault(code, set())
        if pid in closed:
            return

        now = utc_now()
        set_done = self._is_set_done(code, player)
        wait = timedelta(seconds=1.1)

        upd_rp = (
            self.sb.table("room_players")
            .update({"status": "unsold"})
            .eq("room", code)
            .eq("pid", pid)
            .eq("status", "pending")
            .execute()
        )
        closed.add(pid)
        if not upd_rp.data:
            return

        self.sb.table("rooms").update(
            {
                "cur": None,
                "bid": 0,
                "bidder": None,
                "rtm_on": False,
                "rtm_team": None,
                "rtm_stage": 1,
                "res_kind": "unsold",
                "res_pid": pid,
                "res_team": None,
                "res_price": 0,
                "res_setdone": set_done,
                "res_until": iso(now + wait),
                "next_at": iso(now + wait),
            }
        ).eq("code", code).eq("cur", pid).execute()

    def _advance_next_lot_sync(self, room: Optional[Dict[str, Any]], extra_sec: float = 0.0):
        if not room:
            return
        code = room["code"]
        pend_res = (
            self.sb.table("room_players")
            .select("pid")
            .eq("room", code)
            .eq("status", "pending")
            .execute()
        )
        pending_pids = [r["pid"] for r in (pend_res.data or [])]
        if not pending_pids:
            self._known_human_teams.pop(code, None)
            self.sb.table("rooms").update(
                {"status": "ended", "cur": None, "rtm_on": False}
            ).eq("code", code).execute()
            return

        if not self._players_cache:
            res = self.sb.table("players").select("*").limit(1000).execute()
            self._players_cache = {p["id"]: p for p in (res.data or [])}

        candidates = [
            self._players_cache[pid] for pid in pending_pids if pid in self._players_cache
        ]
        candidates.sort(key=lambda p: (p.get("set_order") or 99, p["id"]))
        nxt = candidates[0]

        bid_sec = float(room.get("bid_sec") or 6) + extra_sec
        ends_at = utc_now() + timedelta(seconds=bid_sec)
        self.sb.table("rooms").update(
            {
                "cur": nxt["id"],
                "bid": float(nxt.get("base") or 0.2),
                "bidder": None,
                "rtm_on": False,
                "rtm_team": None,
                "rtm_stage": 1,
                "rtm_orig_bid": None,
                "res_kind": None,
                "res_pid": None,
                "res_team": None,
                "res_price": None,
                "res_until": None,
                "next_at": None,
                "ends_at": iso(ends_at),
            }
        ).eq("code", code).is_("cur", "null").execute()

    def _try_ai_bid_sync(self, room: Dict[str, Any], player: Dict[str, Any]):
        code = room["code"]
        human_teams = self._active_teams(code)
        ai_teams = [t for t in ALL_TEAMS if t not in human_teams and t != room.get("bidder")]
        if not ai_teams:
            return

        cur_bid = float(room.get("bid") or 0)
        base_price = float(player.get("base") or 0.2)
        new_bid = (
            round(cur_bid + next_bid_increment(cur_bid), 2)
            if room.get("bidder")
            else round(base_price, 2)
        )
        max_cap = float(room.get("max_bid") or 0)
        if max_cap > 0 and new_bid > max_cap:
            return

        set_ord = int(player.get("set_order") or 8)
        star_mult = random.uniform(4.5, 8.5) if set_ord <= 3 else random.uniform(2.5, 5.5)
        max_cap_by_set = 20.0 if set_ord <= 3 else 12.0
        ai_ceiling = min(max_cap_by_set, base_price * star_mult)
        if new_bid > ai_ceiling:
            return

        random.shuffle(ai_teams)
        latest_humans = self._active_teams(code)
        for team in ai_teams:
            if team in latest_humans:
                continue
            stats = self._team_stats(code, team)
            slots_needed = max(0, 18 - stats["squad"] - 1)
            safe_purse = stats["purse"] - (slots_needed * 0.30)
            if safe_purse < new_bid:
                continue
            if self._can_acquire(room, team, player, new_bid) is None:
                # Final takeover guard right before writing the bid
                if team in self._active_teams(code):
                    continue
                bid_sec = max(3, min(30, int(room.get("bid_sec") or 6)))
                q = (
                    self.sb.table("rooms")
                    .update(
                        {
                            "bid": new_bid,
                            "bidder": team,
                            "rtm_on": False,
                            "ends_at": iso(utc_now() + timedelta(seconds=bid_sec)),
                        }
                    )
                    .eq("code", code)
                    .eq("cur", room["cur"])
                    .eq("status", "live")
                )
                if room.get("bidder") is None:
                    q = q.is_("bidder", "null")
                else:
                    q = q.eq("bidder", room["bidder"])
                q.execute()
                break
