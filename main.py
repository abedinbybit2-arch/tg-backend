import os, json, uuid, asyncio
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import PhoneCodeInvalidError, PhoneCodeExpiredError, SessionPasswordNeededError
import firebase_admin
from firebase_admin import credentials, firestore
import uvicorn

# ── Firebase init ──────────────────────────────────────────────
cred = credentials.Certificate(json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"]))
firebase_admin.initialize_app(cred)
db = firestore.client()

# ── Telegram credentials ───────────────────────────────────────
API_ID   = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# pending OTP sessions (in-memory, short-lived)
pending = {}

# ── Helpers ────────────────────────────────────────────────────
def save_session(phone, string):
    db.collection("sessions").document(phone).set({"s": string})

def load_session(phone):
    d = db.collection("sessions").document(phone).get()
    return d.to_dict()["s"] if d.exists else None

async def get_client(phone) -> TelegramClient:
    s = load_session(phone)
    c = TelegramClient(StringSession(s or ""), API_ID, API_HASH)
    await c.connect()
    return c

# ── Models ─────────────────────────────────────────────────────
class Phone(BaseModel):
    phone: str

class Verify(BaseModel):
    phone: str
    code: str
    password: str | None = None

class CommentNow(BaseModel):
    phone: str
    channel_id: int
    message_id: int
    comment: str

class CommentSchedule(BaseModel):
    phone: str
    channel_id: int
    message_id: int
    comment: str
    scheduled_time: str   # ISO string

# ── Auth ───────────────────────────────────────────────────────
@app.post("/send-code")
async def send_code(r: Phone):
    phone = r.phone if r.phone.startswith("+") else "+" + r.phone
    try:
        c = await get_client(phone)
        if await c.is_user_authorized():
            save_session(phone, c.session.save())
            await c.disconnect()
            return {"status": "already_logged_in"}
        res = await c.send_code_request(phone)
        pending[phone] = {"hash": res.phone_code_hash, "client": c}
        return {"status": "code_sent"}
    except Exception as e:
        raise HTTPException(400, str(e))

@app.post("/verify-code")
async def verify_code(r: Verify):
    phone = r.phone if r.phone.startswith("+") else "+" + r.phone
    if phone not in pending:
        raise HTTPException(400, "আগে OTP পাঠাও")
    c = pending[phone]["client"]
    try:
        await c.sign_in(phone=phone, code=r.code, phone_code_hash=pending[phone]["hash"])
    except SessionPasswordNeededError:
        if not r.password:
            raise HTTPException(401, "2FA_NEEDED")
        await c.sign_in(password=r.password)
    except PhoneCodeInvalidError:
        raise HTTPException(400, "Code ভুল")
    except PhoneCodeExpiredError:
        raise HTTPException(400, "Code মেয়াদ শেষ")
    save_session(phone, c.session.save())
    await c.disconnect()
    del pending[phone]
    return {"status": "logged_in"}

@app.post("/logout")
async def do_logout(r: Phone):
    phone = r.phone if r.phone.startswith("+") else "+" + r.phone
    try:
        c = await get_client(phone)
        await c.log_out()
        await c.disconnect()
    except: pass
    db.collection("sessions").document(phone).delete()
    return {"status": "ok"}

# ── Channels ───────────────────────────────────────────────────
@app.post("/channels")
async def list_channels(r: Phone):
    phone = r.phone if r.phone.startswith("+") else "+" + r.phone
    c = await get_client(phone)
    if not await c.is_user_authorized():
        await c.disconnect()
        raise HTTPException(401, "Login করো আগে")
    from telethon.tl.types import Channel, Chat
    dialogs = await c.get_dialogs()
    result = []
    for d in dialogs:
        e = d.entity
        if isinstance(e, (Channel, Chat)):
            result.append({
                "id": e.id,
                "title": d.name,
                "username": getattr(e, "username", None),
                "type": "channel" if isinstance(e, Channel) else "group"
            })
    await c.disconnect()
    return {"channels": result}

@app.post("/posts")
async def list_posts(r: dict):
    phone = r["phone"] if r["phone"].startswith("+") else "+" + r["phone"]
    c = await get_client(phone)
    if not await c.is_user_authorized():
        await c.disconnect()
        raise HTTPException(401, "Login করো আগে")
    entity = await c.get_entity(int(r["channel_id"]))
    msgs = await c.get_messages(entity, limit=15)
    posts = [{"id": m.id, "text": m.text or "[media]", "date": m.date.isoformat()} for m in msgs if m.text or m.media]
    await c.disconnect()
    return {"posts": posts}

# ── Comment ────────────────────────────────────────────────────
@app.post("/comment")
async def comment_now(r: CommentNow):
    phone = r.phone if r.phone.startswith("+") else "+" + r.phone
    c = await get_client(phone)
    if not await c.is_user_authorized():
        await c.disconnect()
        raise HTTPException(401, "Login করো আগে")
    entity = await c.get_entity(r.channel_id)
    await c.send_message(entity, r.comment, comment_to=r.message_id)
    await c.disconnect()
    return {"status": "sent"}

@app.post("/schedule")
async def schedule(r: CommentSchedule):
    phone = r.phone if r.phone.startswith("+") else "+" + r.phone
    t = datetime.fromisoformat(r.scheduled_time)
    if t.tzinfo is None: t = t.replace(tzinfo=timezone.utc)
    if t <= datetime.now(timezone.utc):
        raise HTTPException(400, "ভবিষ্যতের সময় দাও")
    job = {"phone": phone, "channel_id": r.channel_id, "message_id": r.message_id,
           "comment": r.comment, "scheduled_time": r.scheduled_time, "status": "pending"}
    db.collection("jobs").add(job)
    return {"status": "scheduled"}

@app.get("/jobs/{phone}")
async def get_jobs(phone: str):
    docs = db.collection("jobs").where("phone", "==", phone).stream()
    return {"jobs": [{"id": d.id, **d.to_dict()} for d in docs]}

# ── Cron: run pending jobs ─────────────────────────────────────
@app.get("/cron")
async def run_cron():
    now = datetime.now(timezone.utc)
    docs = db.collection("jobs").where("status", "==", "pending").stream()
    ran = 0
    for doc in docs:
        job = doc.to_dict()
        t = datetime.fromisoformat(job["scheduled_time"])
        if t.tzinfo is None: t = t.replace(tzinfo=timezone.utc)
        if t <= now:
            try:
                c = await get_client(job["phone"])
                entity = await c.get_entity(job["channel_id"])
                await c.send_message(entity, job["comment"], comment_to=job["message_id"])
                await c.disconnect()
                doc.reference.update({"status": "done"})
                ran += 1
            except Exception as e:
                doc.reference.update({"status": "failed", "error": str(e)})
    return {"ran": ran}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
