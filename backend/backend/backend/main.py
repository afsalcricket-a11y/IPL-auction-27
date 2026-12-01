import asyncio
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from supabase import Client, create_client

from auction_engine import AuctionEngine
from models import RtmRequest

load_dotenv()

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_ROLE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "ALLOWED_ORIGINS",
        "https://afsalcricket-a11y.github.io,http://localhost:5173,http://127.0.0.1:5500",
    ).split(",")
    if o.strip()
]

sb: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
engine = AuctionEngine(sb)

# Short-lived in-memory auth token cache (5 min) so live bids verify in <1ms instead of waiting on Supabase Auth
_TOKEN_CACHE: Dict[str, Tuple[str, float]] = {}
_TOKEN_TTL_SEC = 300.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    await engine.start()
    yield
    await engine.stop()


app = FastAPI(title="IPL Auction 27 Backend", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def get_current_uid(authorization: Optional[str] = Header(None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing Bearer token")
    token = authorization.split(" ", 1)[1].strip()
    now = time.monotonic()

    cached = _TOKEN_CACHE.get(token)
    if cached and cached[1] > now:
        return cached[0]

    try:
        user_resp = await asyncio.to_thread(sb.auth.get_user, token)
        if not user_resp or not user_resp.user:
            raise HTTPException(401, "Invalid Supabase session")
        uid = str(user_resp.user.id)
        if len(_TOKEN_CACHE) > 500:
            _TOKEN_CACHE.clear()
        _TOKEN_CACHE[token] = (uid, now + _TOKEN_TTL_SEC)
        return uid
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Token verification failed")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/time")
async def server_time():
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    return {"server_ms": now_ms}


@app.post("/rooms/{code}/bid")
async def bid_endpoint(
    code: str,
    body: Optional[Dict[str, Any]] = Body(default=None),
    uid: str = Depends(get_current_uid),
):
    b = body if isinstance(body, dict) else {}
    return await engine.place_bid(
        code.upper(),
        uid,
        expected_cur=b.get("cur"),
        expected_bid=b.get("bid"),
    )


@app.post("/rooms/{code}/rtm")
async def rtm_endpoint(
    code: str, req: RtmRequest, uid: str = Depends(get_current_uid)
):
    return await engine.handle_rtm(code.upper(), uid, req.action, req.amt, req.m)


@app.post("/rooms/{code}/control")
async def control_endpoint(
    code: str,
    body: Dict[str, Any] = Body(default={}),
    uid: str = Depends(get_current_uid),
):
    act = str(body.get("act") or "")
    payload = body.get("p") if isinstance(body.get("p"), dict) else body
    return await engine.host_control(code.upper(), uid, act, payload)
