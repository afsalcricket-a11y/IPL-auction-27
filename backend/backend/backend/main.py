import os
import time
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from supabase import Client, create_client

from auction_engine import AuctionEngine
from models import ControlRequest, RtmRequest

load_dotenv()

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_ROLE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]

sb: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
engine = AuctionEngine(sb)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await engine.start()
    yield
    await engine.stop()


app = FastAPI(title="IPL-auction-27 Engine", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://afsalcricket-a11y.github.io",
        "http://localhost:5173",
        "http://127.0.0.1:5500",
        "*",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_current_uid(authorization: str = Header(default="")) -> str:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing Bearer token")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(401, "Empty token")
    try:
        user_resp = sb.auth.get_user(token)
        if not user_resp or not user_resp.user:
            raise HTTPException(401, "Invalid session token")
        return str(user_resp.user.id)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Session verification failed")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/time")
def server_time():
    return {"server_ms": int(time.time() * 1000)}


@app.post("/rooms/{code}/bid")
async def place_bid(code: str, uid: str = Depends(get_current_uid)):
    return await engine.place_bid(code.upper(), uid)


@app.post("/rooms/{code}/rtm")
async def rtm_action(
    code: str, body: RtmRequest, uid: str = Depends(get_current_uid)
):
    return await engine.handle_rtm(code.upper(), uid, body.action, body.amt, body.m)


@app.post("/rooms/{code}/control")
async def room_control(
    code: str, body: ControlRequest, uid: str = Depends(get_current_uid)
):
    return await engine.host_control(code.upper(), uid, body.act)
