"""Mini App: FastAPI backend + Telegram bot, bitta jarayonda ishlaydi.

Ishga tushirish:  uvicorn main:app --host 0.0.0.0 --port $PORT
Kerakli o'zgaruvchilar: BOT_TOKEN, WEBAPP_URL, ADMIN_IDS, DATABASE_URL (env.example ga qarang).

DATABASE_URL berilsa (Neon / PostgreSQL) ma'lumotlar doimiy saqlanadi.
Berilmasa, SQLite fayli ishlatiladi (faqat sinash uchun: ko'p hostinglarda qayta
ishga tushganda o'chib ketadi).
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, contextmanager, suppress
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

log = logging.getLogger("app")
BASE = os.path.dirname(os.path.abspath(__file__))

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE, "game.db"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
AD_BLOCK_ID = os.getenv("AD_BLOCK_ID", "")  # reklama tarmog'i (masalan Adsgram) bergan blok ID
ADSGRAM_SECRET = os.getenv("ADSGRAM_SECRET", "").strip()  # Reward URL uchun maxfiy kalit
TZ_OFFSET = 5 * 3600  # Toshkent vaqti: "kun" yarim tunda almashadi

if USE_PG:
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

# ===================== IQTISODIYOT SOZLAMALARI =====================
# Hammasi shartli (placeholder). Haqiqiy reklama daromadingizga qarab o'zgartiring:
# foydalanuvchiga berilgan token qiymati DOIM reklama daromadidan kam bo'lsin.
WELCOME_BONUS = 20
REFERRAL_BONUS = 100
AD_REWARD = 30          # 1 ta reklama ko'rgani uchun token
AD_COOLDOWN = 30        # reklamalar orasidagi minimal soniya
AD_DAILY_CAP = 20       # kuniga TOKEN beradigan reklamalar (pul chiqimi shunga bog'liq)
AD_TOTAL_CAP = 60       # kuniga barcha reklamalar (token + g'ildirak + avtokliker)
# --- Tapalka ---
ENERGY_MAX = 150        # boshlang'ich energiya sig'imi
ENERGY_REGEN = 0.3      # soniyasiga energiya (0.3 = to'liq to'lishi ~8 daqiqa)
TAP_POWER = 1           # bir bosishdagi ball
# Upgradelar ball (tapalkada topilgan) evaziga olinadi. Narx = base * mult ** daraja
UPGRADES = {
    "tap":   {"field": "lvl_tap",   "max": 10, "base": 150, "mult": 1.9},                # +1 ball/bosish
    "emax":  {"field": "lvl_emax",  "max": 10, "base": 200, "mult": 1.7, "step": 50},   # +50 energiya sig'imi
    "regen": {"field": "lvl_regen", "max": 10, "base": 250, "mult": 1.8, "step": 0.1},  # +0.1 energiya/soniya
}
# Avtokliker: har AUTO_INTERVAL soniyada (daraja) ball. Darajasi REKLAMA ko'rib oshadi.
AUTO_MAX = 30
AUTO_INTERVAL = 10
AUTO_ADS_STEP = 5       # 1-5 daraja: 1 reklama, 6-10: 2 reklama, 11-15: 3 ... 26-30: 6 reklama
AUTO_RUN_SECONDS = 15 * 60  # avtokliker har yoqilganda 15 daqiqa ishlaydi, keyin 1 reklama bilan qayta yoqiladi
TAP_GOAL = 10000        # kunlik sandiq uchun kerakli BOSISHLAR soni (ball emas)
CHEST_REWARD = 300
# G'ildirak: yutuqlar katta, imkoni kichik. Og'irliklar yig'indisi 10000, ya'ni 100 = 1%.
WHEEL_SLICES  = [0,    5,    50,  0,    10,   200, 0,    20,  5,    100, 0,    1000]
WHEEL_WEIGHTS = [1600, 1000, 120, 1600, 1000, 10,  1600, 400, 1000, 40,  1629, 1]
# --- Tapalka kunlik reytingi (har kuni yarim tunda yakunlanadi) ---
TAP_TOP_MIN_PRESSES = 100   # qatnashchi hisoblanish uchun (bo'sh akkauntlardan himoya)
TAP_TOP_PRIZES = {          # g'oliblar soni -> sovrinlar
    1: [300],
    3: [300, 200, 100],
    5: [400, 250, 150, 100, 80],
    10: [500, 300, 200, 120, 100, 80, 70, 60, 50, 40],
}
# --- Olmos ovi (onlayn) ---
HUNT_SIZE = 9               # 9x9
HUNT_GEMS = 17              # toq son: durang bo'lmaydi
HUNT_TARGET = HUNT_GEMS // 2 + 1
HUNT_FEE = 15               # kirish to'lovi
HUNT_PRIZE = 100            # g'olib mukofoti
HUNT_MIN_MOVES = 12         # bundan qisqa o'yinda g'olib faqat ikkala to'lovni (30) oladi
HUNT_DAILY_GAMES = 10       # bir o'yinchi uchun kunlik o'yinlar
HUNT_PAIR_DAILY = 3         # bir xil ikki o'yinchi uchun (kelishib token yig'ishga qarshi)
DAILY_BONUS = [10, 15, 20, 25, 30, 40, 60]
LEAGUES = [0, 2000, 10000, 50000, 200000]  # jami topilgan token bo'yicha ligalar chegarasi
# --- Yangi o'yinlar (natija serverda tekshiriladi) ---
MEMORY_PAIRS = 8
MEMORY_DAILY = 3                              # kuniga mukofotli o'yinlar
MEMORY_REWARDS = [(12, 8), (18, 5), (None, 3)]  # (yurishlar <=, token)
QUIZ_QUESTIONS = 10
QUIZ_SECONDS = 60
QUIZ_DAILY = 3                                # kuniga mukofotli raundlar
QUIZ_MIN_CORRECT = 5                          # bundan kam to'g'ri javobga token yo'q
QUIZ_TOKEN_PER_CORRECT = 1
CATCH_SECONDS = 30
CATCH_DAILY = 5
CATCH_MAX_SCORE = 60                          # natija mijozdan keladi, shuning uchun cheklangan
CATCH_POINTS = 5                              # TOKEN emas, BALL beradi (pul chiqimi yo'q)
# Kunlik topshiriqlar (har kuni yangilanadi). field: daily jadvalidagi hisoblagich.
QUESTS = [
    {"id": "login", "type": "login", "field": "login", "goal": 1, "reward": 10},
    {"id": "taps", "type": "taps", "field": "taps", "goal": 300, "reward": 15},
    {"id": "taps2", "type": "taps", "field": "taps", "goal": 600, "reward": 30},
    {"id": "spin", "type": "spin", "field": "spins", "goal": 1, "reward": 10},
    {"id": "spin3", "type": "spin", "field": "spins", "goal": 3, "reward": 20},
    {"id": "upgrade", "type": "upgrade", "field": "upgrades", "goal": 1, "reward": 15},
    {"id": "ads", "type": "ads", "field": "ads", "goal": 3, "reward": 20},
    {"id": "ads8", "type": "ads", "field": "ads", "goal": 8, "reward": 40},
]
# Yutuqlar (bir marta olinadi, doimiy)
ACHIEVEMENTS = [
    {"id": "auto5", "type": "auto", "goal": 5, "reward": 30},
    {"id": "auto15", "type": "auto", "goal": 15, "reward": 80},
    {"id": "auto30", "type": "auto", "goal": 30, "reward": 200},
    {"id": "power5", "type": "power", "goal": 5, "reward": 30},
    {"id": "power10", "type": "power", "goal": 10, "reward": 80},
    {"id": "streak7", "type": "streak", "goal": 7, "reward": 100},
    {"id": "invites3", "type": "invites", "goal": 3, "reward": 100},
    {"id": "invites10", "type": "invites", "goal": 10, "reward": 300},
]
# Narxlar shartli: haqiqiy reklama daromadingizga qarab o'zgartiring.
PACKS = [
    {"id": "ff100", "game": "Free Fire", "title": "100", "unit": "gem", "cost": 25000},
    {"id": "ff310", "game": "Free Fire", "title": "310", "unit": "gem", "cost": 70000},
    {"id": "ff520", "game": "Free Fire", "title": "520", "unit": "gem", "cost": 115000},
    {"id": "ff1060", "game": "Free Fire", "title": "1060", "unit": "gem", "cost": 230000},
]
# Hamkor topshiriqlari (kanalga obuna). Bot kanalda ADMIN bo'lishi shart.
PARTNER_TASKS = [
    # {"id": "ch1", "chat": "@kanal_nomi", "url": "https://t.me/kanal_nomi", "reward": 50,
    #  "title": {"en": "Join our channel", "ru": "Подпишись на канал", "uz": "Kanalga obuna bo'ling"}},
]
# ===================================================================

LANGS = ("en", "ru", "uz")
PACK_BY_ID = {p["id"]: p for p in PACKS}
QUEST_BY_ID = {q["id"]: q for q in QUESTS}
ACH_BY_ID = {a["id"]: a for a in ACHIEVEMENTS}
rng = random.SystemRandom()
BOT_USERNAME = ""

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# Telegram ID lari 2^31 dan katta bo'lishi mumkin, shuning uchun BIGINT.
SCHEMA = """
CREATE TABLE IF NOT EXISTS weekly_paid (week TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS tap_paid (day TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS hunt_log (day TEXT, a BIGINT, b BIGINT);
CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT PRIMARY KEY, username TEXT, first_name TEXT,
    lang TEXT NOT NULL DEFAULT 'en',
    balance BIGINT NOT NULL DEFAULT 0 CHECK (balance >= 0),
    earned BIGINT NOT NULL DEFAULT 0,
    energy DOUBLE PRECISION NOT NULL DEFAULT 150, energy_ts DOUBLE PRECISION NOT NULL DEFAULT 0,
    points BIGINT NOT NULL DEFAULT 0,
    lvl_tap INTEGER NOT NULL DEFAULT 0, lvl_emax INTEGER NOT NULL DEFAULT 0, lvl_regen INTEGER NOT NULL DEFAULT 0,
    auto_level INTEGER NOT NULL DEFAULT 0, auto_ads INTEGER NOT NULL DEFAULT 0,
    auto_ts DOUBLE PRECISION NOT NULL DEFAULT 0, auto_until DOUBLE PRECISION NOT NULL DEFAULT 0,
    tap_day TEXT, tap_points INTEGER NOT NULL DEFAULT 0, chest_day TEXT,
    wheel_day TEXT, extra_spins INTEGER NOT NULL DEFAULT 0,
    last_daily_day TEXT, streak INTEGER NOT NULL DEFAULT 0,
    last_ad_ts DOUBLE PRECISION NOT NULL DEFAULT 0, invited_by BIGINT,
    created_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS daily (
    user_id BIGINT, day TEXT,
    taps INTEGER NOT NULL DEFAULT 0, spins INTEGER NOT NULL DEFAULT 0,
    ads INTEGER NOT NULL DEFAULT 0, claimed TEXT NOT NULL DEFAULT '',
    upgrades INTEGER NOT NULL DEFAULT 0, token_ads INTEGER NOT NULL DEFAULT 0,
    mem_wins INTEGER NOT NULL DEFAULT 0, quiz_rounds INTEGER NOT NULL DEFAULT 0,
    quiz_ok INTEGER NOT NULL DEFAULT 0, catch_plays INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS games (
    user_id BIGINT, game TEXT, state TEXT NOT NULL, PRIMARY KEY (user_id, game)
);
CREATE TABLE IF NOT EXISTS achv (
    user_id BIGINT, id TEXT, PRIMARY KEY (user_id, id)
);
CREATE TABLE IF NOT EXISTS ledger (
    id BIGSERIAL PRIMARY KEY, user_id BIGINT, delta INTEGER, reason TEXT, ts DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS partner_done (
    user_id BIGINT, task_id TEXT, PRIMARY KEY (user_id, task_id)
);
CREATE TABLE IF NOT EXISTS orders (
    id BIGSERIAL PRIMARY KEY, user_id BIGINT, pack_id TEXT, player_id TEXT,
    cost INTEGER, status TEXT NOT NULL DEFAULT 'pending', ts DOUBLE PRECISION
);
"""
# Eski bazalarga yangi ustunlar qo'shiladi (ma'lumotlar saqlanib qoladi).
MIGRATIONS = [
    ("daily", "wins", "INTEGER NOT NULL DEFAULT 0"),
    ("daily", "score", "BIGINT NOT NULL DEFAULT 0"),
    ("users", "banned", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "earned", "BIGINT NOT NULL DEFAULT 0"),
    ("users", "points", "BIGINT NOT NULL DEFAULT 0"),
    ("users", "lvl_tap", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "lvl_emax", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "lvl_regen", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "auto_level", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "auto_ads", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "auto_ts", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
    ("users", "auto_until", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
    ("daily", "upgrades", "INTEGER NOT NULL DEFAULT 0"),
    ("daily", "token_ads", "INTEGER NOT NULL DEFAULT 0"),
    ("daily", "mem_wins", "INTEGER NOT NULL DEFAULT 0"),
    ("daily", "quiz_rounds", "INTEGER NOT NULL DEFAULT 0"),
    ("daily", "quiz_ok", "INTEGER NOT NULL DEFAULT 0"),
    ("daily", "catch_plays", "INTEGER NOT NULL DEFAULT 0"),
]
INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_users_inv ON users(invited_by)",
    "CREATE INDEX IF NOT EXISTS idx_users_earned ON users(earned)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, id)",
]
LOCK = " FOR UPDATE" if USE_PG else ""  # PostgreSQL da qatorni parallel o'zgarishdan qulflaydi
POOL = None


# ---------------------------- DB qatlami ----------------------------
class DB:
    """sqlite3 va psycopg uchun bir xil interfeys: SQL da `?` belgisi ishlatiladi."""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s") if USE_PG else sql, params)


def schema_statements():
    sql = SCHEMA if USE_PG else SCHEMA.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
    return [s.strip() for s in sql.split(";") if s.strip()]


def init_db():
    global POOL
    if USE_PG:
        POOL = ConnectionPool(
            DATABASE_URL, min_size=1, max_size=8, open=True,
            check=ConnectionPool.check_connection,  # Neon uxlab qolgan ulanishlarni tekshiradi
            kwargs={"row_factory": dict_row, "prepare_threshold": None},
        )
        POOL.wait(timeout=60)
        with POOL.connection() as conn:
            for st in schema_statements():
                conn.execute(st)
            for tbl, col, ddl in MIGRATIONS:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {ddl}")
            for st in INDEXES:
                conn.execute(st)
        return
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    for st in schema_statements():
        conn.execute(st)
    for tbl, col, ddl in MIGRATIONS:
        if col not in [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})")]:
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
    for st in INDEXES:
        conn.execute(st)
    conn.commit()
    conn.close()


@contextmanager
def tx():
    """Bitta tranzaksiya: xatoda hammasi bekor qilinadi (balans buzilmaydi)."""
    if USE_PG:
        with POOL.connection() as conn:  # muvaffaqiyatda commit, xatoda rollback
            yield DB(conn)
        return
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield DB(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def day_str(ts=None):
    ts = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%d", time.gmtime(ts + TZ_OFFSET))


def lang_of(code):
    code = (code or "").lower()
    return "uz" if code.startswith("uz") else "ru" if code.startswith("ru") else "en"


def credit(c, uid, delta, reason):
    c.execute(
        "UPDATE users SET balance = balance + ?, earned = earned + ? WHERE user_id = ?",
        (delta, max(delta, 0), uid),
    )
    c.execute(
        "INSERT INTO ledger (user_id, delta, reason, ts) VALUES (?,?,?,?)",
        (uid, delta, reason, time.time()),
    )


def upgrade_value(key, level):
    cfg = UPGRADES[key]
    if key == "tap":
        return TAP_POWER + level
    if key == "emax":
        return ENERGY_MAX + cfg["step"] * level
    return round(ENERGY_REGEN + cfg["step"] * level, 2)


def upgrade_cost(key, level):
    """`level` darajadan `level+1` ga o'tish narxi (ball)."""
    cfg = UPGRADES[key]
    return int(round(cfg["base"] * cfg["mult"] ** level))


def stats(u):
    return {
        "power": upgrade_value("tap", u["lvl_tap"]),
        "emax": upgrade_value("emax", u["lvl_emax"]),
        "regen": upgrade_value("regen", u["lvl_regen"]),
    }


def auto_ads_needed(next_level):
    return 1 + (next_level - 1) // AUTO_ADS_STEP


def settle_auto(c, u):
    """Avtokliker yig'gan ballni hisoblab qo'shadi (server vaqti bilan).
    Faqat ishga tushirilgan oynada (auto_until gacha) ball yig'iladi."""
    lvl = u["auto_level"]
    if lvl <= 0:
        return u
    end = min(time.time(), u["auto_until"])
    if end - u["auto_ts"] < AUTO_INTERVAL:
        return u
    ticks = int((end - u["auto_ts"]) // AUTO_INTERVAL)
    c.execute("UPDATE users SET points = points + ?, auto_ts = ? WHERE user_id = ?",
              (ticks * lvl, u["auto_ts"] + ticks * AUTO_INTERVAL, u["user_id"]))
    return c.execute("SELECT * FROM users WHERE user_id = ?" + LOCK, (u["user_id"],)).fetchone()


def get_user(c, uid, settle=True):
    u = c.execute("SELECT * FROM users WHERE user_id = ?" + LOCK, (uid,)).fetchone()
    if not u:
        raise HTTPException(404, "no_user")
    return settle_auto(c, u) if settle else u


def quest_progress(q, d, u, day):
    if q["field"] == "login":
        return 1 if u["last_daily_day"] == day else 0
    return d[q["field"]]


def ach_progress(c, a, u, streak_now):
    k = a["type"]
    if k == "auto":
        return u["auto_level"]
    if k == "power":
        return u["lvl_tap"]
    if k == "streak":
        return streak_now
    return c.execute("SELECT COUNT(*) AS n FROM users WHERE invited_by = ?", (u["user_id"],)).fetchone()["n"]


def get_daily(c, uid, day):
    c.execute("INSERT INTO daily (user_id, day) VALUES (?,?) ON CONFLICT DO NOTHING", (uid, day))
    return c.execute(
        "SELECT * FROM daily WHERE user_id = ? AND day = ?" + LOCK, (uid, day)).fetchone()


def register(c, uid, username, first_name, language_code, inviter=None):
    """Yangi foydalanuvchi yaratadi. (yangimi, taklif_qilgan_id) qaytaradi."""
    valid = bool(
        inviter
        and inviter != uid
        and c.execute("SELECT 1 FROM users WHERE user_id = ?", (inviter,)).fetchone()
    )
    now = time.time()
    cur = c.execute(
        "INSERT INTO users (user_id, username, first_name, lang, energy, energy_ts,"
        " created_at, invited_by) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        (uid, username, first_name, lang_of(language_code), ENERGY_MAX, now, now,
         inviter if valid else None),
    )
    if cur.rowcount != 1:
        return False, None
    credit(c, uid, WELCOME_BONUS, "welcome")
    if valid:
        credit(c, inviter, REFERRAL_BONUS, "referral")
    return True, (inviter if valid else None)


def parse_ref(arg):
    if arg and arg.startswith("ref_") and arg[4:].isdigit():
        return int(arg[4:])
    return None


def pack_label(pid):
    p = PACK_BY_ID.get(pid)
    if not p:
        return pid
    return f"{p['game']} {p['title']}" + (" 💎" if p.get("unit") == "gem" else "")


def league_of(earned):
    idx = max(i for i, th in enumerate(LEAGUES) if earned >= th)
    nxt = LEAGUES[idx + 1] if idx + 1 < len(LEAGUES) else None
    return {"idx": idx, "from": LEAGUES[idx], "next": nxt}


# ------------------------------ Holat (state) ------------------------------
def build_state(c, uid):
    settle_week(c)
    settle_tap(c)
    u = get_user(c, uid)
    now = time.time()
    day = day_str()
    yday = day_str(now - 86400)
    d = get_daily(c, uid, day)

    st = stats(u)
    energy = min(st["emax"], u["energy"] + (now - u["energy_ts"]) * st["regen"])

    can_daily = u["last_daily_day"] != day
    streak_now = u["streak"] if u["last_daily_day"] in (day, yday) else 0
    next_amount = DAILY_BONUS[streak_now % len(DAILY_BONUS)] if can_daily else None

    claimed = d["claimed"].split(",")
    quests = [
        {"id": q["id"], "type": q["type"], "goal": q["goal"], "reward": q["reward"],
         "progress": min(quest_progress(q, d, u, day), q["goal"]), "claimed": q["id"] in claimed}
        for q in QUESTS
    ]
    achv_done = {r["id"] for r in c.execute("SELECT id FROM achv WHERE user_id = ?", (uid,)).fetchall()}
    achievements = [
        {"id": a["id"], "type": a["type"], "goal": a["goal"], "reward": a["reward"],
         "progress": min(ach_progress(c, a, u, streak_now), a["goal"]), "claimed": a["id"] in achv_done}
        for a in ACHIEVEMENTS
    ]
    upgrades = []
    for key, cfg in UPGRADES.items():
        lvl = u[cfg["field"]]
        maxed = lvl >= cfg["max"]
        upgrades.append({
            "id": key, "level": lvl, "max": cfg["max"],
            "cost": None if maxed else upgrade_cost(key, lvl),
            "now": upgrade_value(key, lvl), "next": None if maxed else upgrade_value(key, lvl + 1),
        })
    alvl = u["auto_level"]
    active = alvl > 0 and u["auto_until"] > now
    auto = {
        "level": alvl, "max": AUTO_MAX, "per_tick": alvl, "interval": AUTO_INTERVAL,
        "active": active,
        "left": int(u["auto_until"] - now) if active else 0,
        "next_in": (AUTO_INTERVAL - ((now - u["auto_ts"]) % AUTO_INTERVAL)) if active else None,
        "ads_have": u["auto_ads"],
        "ads_need": auto_ads_needed(alvl + 1) if alvl < AUTO_MAX else None,
        "run_seconds": AUTO_RUN_SECONDS,
    }
    done = {r["task_id"] for r in c.execute(
        "SELECT task_id FROM partner_done WHERE user_id = ?", (uid,)).fetchall()}
    partners = [
        {"id": p["id"], "title": p["title"], "url": p["url"], "reward": p["reward"],
         "done": p["id"] in done}
        for p in PARTNER_TASKS
    ]
    return {
        "uid": uid,
        "bot": BOT_USERNAME,
        "balance": u["balance"],
        "earned": u["earned"],
        "league": league_of(u["earned"]),
        "lang": u["lang"],
        "points": u["points"],
        "energy": energy,
        "energy_max": st["emax"],
        "energy_regen": st["regen"],
        "tap_power": st["power"],
        "upgrades": upgrades,
        "auto": auto,
        "tap_count": d["taps"],
        "hunt": {"fee": HUNT_FEE, "prize": HUNT_PRIZE, "target": HUNT_TARGET, "size": HUNT_SIZE,
                 "gems": HUNT_GEMS, "min_moves": HUNT_MIN_MOVES,
                 "left": max(0, HUNT_DAILY_GAMES - hunt_games(c, uid, day))},
        "wheel_max": max(WHEEL_SLICES),
        "tap_goal": TAP_GOAL,
        "chest_reward": CHEST_REWARD,
        "chest_claimed": u["chest_day"] == day,
        "wheel_slices": WHEEL_SLICES,
        "free_spin": u["wheel_day"] != day,
        "extra_spins": u["extra_spins"],
        "daily": {"can_claim": can_daily, "streak": streak_now, "amounts": DAILY_BONUS,
                  "next": next_amount},
        "ad": {"reward": AD_REWARD, "left": max(0, AD_DAILY_CAP - d["token_ads"]),
               "left_total": max(0, AD_TOTAL_CAP - d["ads"]),
               "cooldown": max(0, int(AD_COOLDOWN - (now - u["last_ad_ts"]))),
               "block_id": AD_BLOCK_ID},
        "ads_total": ad_count(c, uid),
        "quests": quests,
        "achievements": achievements,
        "partners": partners,
        "packs": PACKS,
        "referral_bonus": REFERRAL_BONUS,
    }


# ------------------------------ Avtorizatsiya ------------------------------
def auth(x_init_data: str = Header(default="")):
    """Telegram initData imzosini tekshiradi. Mijozga ishonib bo'lmaydi, shuning uchun
    foydalanuvchi shaxsi faqat shu yerdan olinadi."""
    data = dict(parse_qsl(x_init_data, keep_blank_values=True))
    got_hash = data.pop("hash", None)
    if not got_hash:
        raise HTTPException(401, "unauthorized")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got_hash):
        raise HTTPException(401, "unauthorized")
    try:
        if time.time() - int(data.get("auth_date", "0")) > 86400:
            raise HTTPException(401, "unauthorized")
        user = json.loads(data["user"])
        uid = int(user["id"])
    except (KeyError, ValueError, TypeError):
        raise HTTPException(401, "unauthorized")
    with tx() as c:
        if not c.execute("SELECT 1 FROM users WHERE user_id = ?", (uid,)).fetchone():
            register(c, uid, user.get("username"), user.get("first_name"),
                     user.get("language_code"), parse_ref(data.get("start_param")))
        if is_banned(c, uid):
            raise HTTPException(403, "banned")
    user["id"] = uid
    return user


# --------------------------------- API ---------------------------------
@asynccontextmanager
async def lifespan(app):
    init_db()
    refund_unfinished()
    # Veb-ilova darhol ishga tushadi; Telegram bilan bog'lanish fonda (xato bo'lsa qayta uriniladi).
    # Shunday qilib Telegram API vaqtincha javob bermasa ham sahifa o'chib qolmaydi.
    task = asyncio.create_task(run_bot())
    yield
    task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task
    await bot.session.close()
    if POOL is not None:
        POOL.close()


async def run_bot():
    global BOT_USERNAME
    while not BOT_USERNAME:
        try:
            BOT_USERNAME = (await bot.get_me()).username or ""
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("bot.get_me xato, 5 soniyadan keyin qayta uriniladi")
            await asyncio.sleep(5)
    if WEBAPP_URL:
        with suppress(Exception):
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Play", web_app=WebAppInfo(url=WEBAPP_URL)))
    for admin in ADMIN_IDS:
        with suppress(Exception):
            await bot.set_my_commands(
                [BotCommand(command=k, description=v) for k, v in (
                    ("stats", "Statistika"), ("orders", "Buyurtmalar"), ("done", "Buyurtmani yopish"),
                    ("addtoken", "Token qo'shish"), ("ban", "Bloklash"), ("unban", "Blokdan chiqarish"))],
                scope=BotCommandScopeChat(chat_id=admin))
    while True:  # deploy paytida ikki nusxa bir vaqtda ishlasa (Conflict) o'zi tiklanadi
        try:
            await dp.start_polling(bot, handle_signals=False)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("polling to'xtadi, 5 soniyadan keyin qayta ishga tushadi")
            await asyncio.sleep(5)


app = FastAPI(lifespan=lifespan)


class IdIn(BaseModel):
    id: str


class TapIn(BaseModel):
    count: int


class AdIn(BaseModel):
    purpose: str = "tokens"


class RedeemIn(BaseModel):
    pack_id: str
    player_id: str


class LangIn(BaseModel):
    lang: str


class FlipIn(BaseModel):
    index: int


class AnswerIn(BaseModel):
    n: int
    value: int


class ScoreIn(BaseModel):
    score: int


@app.get("/")
def index():
    return FileResponse(os.path.join(BASE, "index.html"), headers={"Cache-Control": "no-store"})


@app.get("/api/config")
def config():
    """Ochiq (login talab qilmaydi): Telegramdan tashqarida ochilganda ham sahifa
    reklama skriptini yuklay oladi va "Telegramda ochish" tugmasini ko'rsata oladi."""
    return {"bot": BOT_USERNAME or os.getenv("BOT_USERNAME", ""), "block_id": AD_BLOCK_ID}


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/me")
def me(user=Depends(auth)):
    with tx() as c:
        return build_state(c, user["id"])


@app.post("/api/lang")
def set_lang(body: LangIn, user=Depends(auth)):
    if body.lang not in LANGS:
        raise HTTPException(400, "generic")
    with tx() as c:
        c.execute("UPDATE users SET lang = ? WHERE user_id = ?", (body.lang, user["id"]))
        return build_state(c, user["id"])


@app.post("/api/tap")
def tap(body: TapIn, user=Depends(auth)):
    if not 1 <= body.count <= 100:
        raise HTTPException(400, "generic")
    uid = user["id"]
    with tx() as c:
        u = get_user(c, uid)
        now = time.time()
        day = day_str()
        sts = stats(u)
        energy = min(sts["emax"], u["energy"] + (now - u["energy_ts"]) * sts["regen"])
        n = min(body.count, int(energy))
        gain = n * sts["power"]
        points = (u["tap_points"] if u["tap_day"] == day else 0) + gain
        c.execute(
            "UPDATE users SET energy = ?, energy_ts = ?, tap_day = ?, tap_points = ?, points = points + ?"
            " WHERE user_id = ?",
            (energy - n, now, day, points, gain, uid),
        )
        if n:
            get_daily(c, uid, day)
            c.execute("UPDATE daily SET taps = taps + ?, score = score + ? WHERE user_id = ? AND day = ?",
                      (n, gain, uid, day))
        return build_state(c, uid)


@app.post("/api/chest")
def chest(user=Depends(auth)):
    uid = user["id"]
    with tx() as c:
        u = get_user(c, uid)
        day = day_str()
        if u["chest_day"] == day:
            raise HTTPException(400, "already")
        if get_daily(c, uid, day)["taps"] < TAP_GOAL:
            raise HTTPException(400, "not_ready")
        c.execute("UPDATE users SET chest_day = ? WHERE user_id = ?", (day, uid))
        credit(c, uid, CHEST_REWARD, "chest")
        return build_state(c, uid)


@app.post("/api/wheel/spin")
def wheel_spin(user=Depends(auth)):
    uid = user["id"]
    with tx() as c:
        u = get_user(c, uid)
        day = day_str()
        if u["wheel_day"] != day:
            c.execute("UPDATE users SET wheel_day = ? WHERE user_id = ?", (day, uid))
        elif u["extra_spins"] > 0:
            c.execute("UPDATE users SET extra_spins = extra_spins - 1 WHERE user_id = ?", (uid,))
        else:
            raise HTTPException(400, "no_spin")
        idx = rng.choices(range(len(WHEEL_SLICES)), weights=WHEEL_WEIGHTS)[0]
        prize = WHEEL_SLICES[idx]
        if prize:
            credit(c, uid, prize, "wheel")
        get_daily(c, uid, day)
        c.execute("UPDATE daily SET spins = spins + 1 WHERE user_id = ? AND day = ?", (uid, day))
        st = build_state(c, uid)
        st["spin_result"] = {"index": idx, "prize": prize}
        return st


@app.post("/api/daily")
def daily_claim(user=Depends(auth)):
    uid = user["id"]
    with tx() as c:
        u = get_user(c, uid)
        day = day_str()
        yday = day_str(time.time() - 86400)
        if u["last_daily_day"] == day:
            raise HTTPException(400, "already")
        streak = (u["streak"] if u["last_daily_day"] == yday else 0) + 1
        amount = DAILY_BONUS[(streak - 1) % len(DAILY_BONUS)]
        c.execute("UPDATE users SET last_daily_day = ?, streak = ? WHERE user_id = ?",
                  (day, streak, uid))
        credit(c, uid, amount, "daily")
        return build_state(c, uid)


@app.get("/api/adsgram/reward")
def adsgram_callback(userid: int, key: str = ""):
    """AdsGram Reward URL: reklama ko'rilganini AdsGram serveri tasdiqlaydi."""
    if not ADSGRAM_SECRET or not hmac.compare_digest(key.encode(), ADSGRAM_SECRET.encode()):
        raise HTTPException(403, "forbidden")
    with tx() as c:
        save_game(c, userid, "adcb", time.time())
    return {"ok": True}


@app.post("/api/ad/reward")
def ad_reward(body: AdIn, user=Depends(auth)):
    """ADSGRAM_SECRET berilgan bo'lsa, mukofot faqat AdsGram tasdig'idan keyin beriladi."""
    if not AD_BLOCK_ID:
        raise HTTPException(400, "ad_off")
    if body.purpose not in ("tokens", "spin", "auto", "autorun", "energy", "bonus",
                            "up_tap", "up_emax", "up_regen"):
        raise HTTPException(400, "generic")
    uid = user["id"]
    with tx() as c:
        u = get_user(c, uid)
        now = time.time()
        day = day_str()
        d = get_daily(c, uid, day)
        if d["ads"] >= AD_TOTAL_CAP:
            raise HTTPException(400, "cap")
        if body.purpose == "tokens" and d["token_ads"] >= AD_DAILY_CAP:
            raise HTTPException(400, "cap")
        if body.purpose == "auto" and u["auto_level"] >= AUTO_MAX:
            raise HTTPException(400, "max_level")
        if body.purpose == "autorun" and u["auto_level"] < 1:
            raise HTTPException(400, "no_auto")
        up = UPGRADES.get(body.purpose[3:]) if body.purpose.startswith("up_") else None
        if up and u[up["field"]] >= up["max"]:
            raise HTTPException(400, "max_level")
        if now - u["last_ad_ts"] < AD_COOLDOWN:
            raise HTTPException(400, "cooldown")
        if ADSGRAM_SECRET:
            row = c.execute("SELECT state FROM games WHERE user_id = ? AND game = 'adcb'", (uid,)).fetchone()
            if not row or now - json.loads(row["state"]) > 600:
                raise HTTPException(400, "wait_ad")
            drop_game(c, uid, "adcb")  # bitta tasdiq = bitta mukofot
        c.execute("UPDATE users SET last_ad_ts = ? WHERE user_id = ?", (now, uid))
        c.execute("UPDATE daily SET ads = ads + 1 WHERE user_id = ? AND day = ?", (uid, day))
        if body.purpose == "tokens":
            c.execute("UPDATE daily SET token_ads = token_ads + 1 WHERE user_id = ? AND day = ?", (uid, day))
            credit(c, uid, AD_REWARD, "ad")
        elif up or body.purpose == "energy":
            sts = stats(u)
            energy = min(sts["emax"], u["energy"] + (now - u["energy_ts"]) * sts["regen"])
            if body.purpose == "energy":
                energy = sts["emax"]
            c.execute("UPDATE users SET energy = ?, energy_ts = ? WHERE user_id = ?", (energy, now, uid))
            if up:
                f = up["field"]
                c.execute(f"UPDATE users SET {f} = {f} + 1 WHERE user_id = ?", (uid,))
                c.execute("UPDATE daily SET upgrades = upgrades + 1 WHERE user_id = ? AND day = ?", (uid, day))
        elif body.purpose == "bonus":  # faqat ball (pul chiqimi yo'q)
            c.execute("UPDATE users SET points = points + 300 WHERE user_id = ?", (uid,))
        elif body.purpose == "spin":
            c.execute("UPDATE users SET extra_spins = extra_spins + 1 WHERE user_id = ?", (uid,))
        elif body.purpose == "autorun":
            # to'xtab qolgan bo'lsa hisoblagich hozirdan boshlanadi; ishlab turgan bo'lsa 15 daqiqaga to'ldiriladi
            start = now if u["auto_until"] <= now else u["auto_ts"]
            c.execute("UPDATE users SET auto_ts = ?, auto_until = ? WHERE user_id = ?",
                      (start, now + AUTO_RUN_SECONDS, uid))
        else:
            have = u["auto_ads"] + 1
            if have >= auto_ads_needed(u["auto_level"] + 1):
                # daraja oshdi; 1-daraja ochilganda avtokliker o'zi 15 daqiqaga yoqiladi
                c.execute(
                    "UPDATE users SET auto_level = auto_level + 1, auto_ads = 0,"
                    " auto_ts = CASE WHEN auto_level = 0 THEN ? ELSE auto_ts END,"
                    " auto_until = CASE WHEN auto_level = 0 THEN ? ELSE auto_until END WHERE user_id = ?",
                    (now, now + AUTO_RUN_SECONDS, uid))
            else:
                c.execute("UPDATE users SET auto_ads = ? WHERE user_id = ?", (have, uid))
        return build_state(c, uid)


@app.post("/api/upgrade")
def upgrade(body: IdIn, user=Depends(auth)):
    cfg = UPGRADES.get(body.id)
    if not cfg:
        raise HTTPException(404, "generic")
    uid = user["id"]
    with tx() as c:
        u = get_user(c, uid)
        lvl = u[cfg["field"]]
        if lvl >= cfg["max"]:
            raise HTTPException(400, "max_level")
        cost = upgrade_cost(body.id, lvl)
        if u["points"] < cost:
            raise HTTPException(400, "not_enough_points")
        # energiyani ESKI ko'rsatkichlar bilan hisoblab saqlaymiz, keyin darajani oshiramiz
        sts = stats(u)
        now = time.time()
        energy = min(sts["emax"], u["energy"] + (now - u["energy_ts"]) * sts["regen"])
        f = cfg["field"]  # faqat UPGRADES dagi doimiy nom, foydalanuvchi kiritmaydi
        c.execute(f"UPDATE users SET points = points - ?, {f} = {f} + 1, energy = ?, energy_ts = ?"
                  " WHERE user_id = ?", (cost, energy, now, uid))
        day = day_str()
        get_daily(c, uid, day)
        c.execute("UPDATE daily SET upgrades = upgrades + 1 WHERE user_id = ? AND day = ?", (uid, day))
        return build_state(c, uid)


@app.post("/api/quest/claim")
def quest_claim(body: IdIn, user=Depends(auth)):
    q = QUEST_BY_ID.get(body.id)
    a = None if q else ACH_BY_ID.get(body.id)
    if not q and not a:
        raise HTTPException(404, "generic")
    uid = user["id"]
    with tx() as c:
        u = get_user(c, uid)
        day = day_str()
        if q:
            d = get_daily(c, uid, day)
            if q["id"] in d["claimed"].split(","):
                raise HTTPException(400, "already")
            if quest_progress(q, d, u, day) < q["goal"]:
                raise HTTPException(400, "not_ready")
            c.execute("UPDATE daily SET claimed = claimed || ? WHERE user_id = ? AND day = ?",
                      (q["id"] + ",", uid, day))
            credit(c, uid, q["reward"], "quest:" + q["id"])
        else:
            yday = day_str(time.time() - 86400)
            streak_now = u["streak"] if u["last_daily_day"] in (day, yday) else 0
            if ach_progress(c, a, u, streak_now) < a["goal"]:
                raise HTTPException(400, "not_ready")
            cur = c.execute("INSERT INTO achv (user_id, id) VALUES (?,?) ON CONFLICT DO NOTHING",
                            (uid, a["id"]))
            if not cur.rowcount:
                raise HTTPException(400, "already")
            credit(c, uid, a["reward"], "achv:" + a["id"])
        return build_state(c, uid)


@app.post("/api/partner/check")
async def partner_check(body: IdIn, user=Depends(auth)):
    t = next((x for x in PARTNER_TASKS if x["id"] == body.id), None)
    if not t:
        raise HTTPException(404, "generic")
    uid = user["id"]
    with tx() as c:
        if c.execute("SELECT 1 FROM partner_done WHERE user_id = ? AND task_id = ?",
                     (uid, t["id"])).fetchone():
            raise HTTPException(400, "already")
    try:
        m = await bot.get_chat_member(t["chat"], uid)
        ok = m.status in ("member", "administrator", "creator")
    except Exception:
        log.exception("get_chat_member xato (bot kanalda adminmi?)")
        ok = False
    if not ok:
        raise HTTPException(400, "not_subscribed")
    with tx() as c:
        cur = c.execute(
            "INSERT INTO partner_done (user_id, task_id) VALUES (?,?) ON CONFLICT DO NOTHING",
            (uid, t["id"]))
        if cur.rowcount:
            credit(c, uid, t["reward"], "partner:" + t["id"])
        return build_state(c, uid)


@app.post("/api/redeem")
async def redeem(body: RedeemIn, user=Depends(auth)):
    pack = PACK_BY_ID.get(body.pack_id)
    if not pack:
        raise HTTPException(404, "generic")
    pid = body.player_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{4,24}", pid):
        raise HTTPException(400, "bad_player_id")
    uid = user["id"]
    with tx() as c:
        if get_user(c, uid)["balance"] < pack["cost"]:
            raise HTTPException(400, "not_enough")
        # har 8 token narxga kamida 1 ta reklama: zarar qilmaslik sharti
        used = c.execute("SELECT COALESCE(SUM(cost),0) AS n FROM orders WHERE user_id = ?", (uid,)).fetchone()["n"]
        if ad_count(c, uid) < (int(used) + pack["cost"]) // 8:
            raise HTTPException(400, "need_ads")
        credit(c, uid, -pack["cost"], "order:" + pack["id"])
        oid = c.execute(
            "INSERT INTO orders (user_id, pack_id, player_id, cost, ts) VALUES (?,?,?,?,?) RETURNING id",
            (uid, pack["id"], pid, pack["cost"], time.time()),
        ).fetchone()["id"]
        st = build_state(c, uid)
    text = (f"🧾 Yangi buyurtma #{oid}\nFoydalanuvchi: {uid} @{user.get('username') or '-'}\n"
            f"{pack_label(pack['id'])}\nPlayer ID: {pid}\n\nBajarilgach: /done {oid}")
    for admin in ADMIN_IDS:
        with suppress(Exception):
            await bot.send_message(admin, text)
    return st


@app.get("/api/friends")
def friends(user=Depends(auth)):
    uid = user["id"]
    with tx() as c:
        mine = c.execute("SELECT COUNT(*) AS n FROM users WHERE invited_by = ?", (uid,)).fetchone()["n"]
        rank = c.execute(
            "SELECT COUNT(*) AS r FROM (SELECT COUNT(*) AS n FROM users "
            "WHERE invited_by IS NOT NULL GROUP BY invited_by) t WHERE n > ?", (mine,)).fetchone()["r"] + 1
        top = c.execute(
            "SELECT u.first_name AS name, COUNT(f.user_id) AS n FROM users f "
            "JOIN users u ON u.user_id = f.invited_by WHERE u.banned = 0 GROUP BY u.user_id "
            "ORDER BY n DESC LIMIT 10").fetchall()
    return {
        "link": f"https://t.me/{BOT_USERNAME}?start=ref_{uid}",
        "count": mine,
        "rank": rank if mine else None,
        "top": [{"name": r["name"] or "?", "n": r["n"]} for r in top],
    }


@app.get("/api/top")
def top_players(user=Depends(auth)):
    """Eng ko'p token topganlar (jami topilgan, sarflangani kamaytirmaydi)."""
    uid = user["id"]
    with tx() as c:
        rows = c.execute(
            "SELECT user_id, first_name, earned FROM users WHERE earned > 0 AND banned = 0 "
            "ORDER BY earned DESC, user_id LIMIT 20").fetchall()
        mine = c.execute("SELECT earned FROM users WHERE user_id = ?", (uid,)).fetchone()["earned"]
        rank = c.execute("SELECT COUNT(*) AS r FROM users WHERE banned = 0 AND earned > ?", (mine,)).fetchone()["r"] + 1
    return {
        "top": [{"name": r["first_name"] or "?", "earned": r["earned"], "me": r["user_id"] == uid}
                for r in rows],
        "me": {"rank": rank, "earned": mine},
    }


@app.get("/api/history")
def history(user=Depends(auth)):
    uid = user["id"]
    with tx() as c:
        ledger = c.execute(
            "SELECT delta, reason, ts FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT 30",
            (uid,)).fetchall()
        orders = c.execute(
            "SELECT id, pack_id, status FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 20",
            (uid,)).fetchall()
    return {
        "ledger": [dict(r) for r in ledger],
        "orders": [{"id": o["id"], "pack": pack_label(o["pack_id"]), "status": o["status"]}
                   for o in orders],
    }


# ------------------------------ Yangi o'yinlar ------------------------------
def save_game(c, uid, game, state):
    c.execute(
        "INSERT INTO games (user_id, game, state) VALUES (?,?,?) "
        "ON CONFLICT (user_id, game) DO UPDATE SET state = excluded.state",
        (uid, game, json.dumps(state)))


def load_game(c, uid, game):
    row = c.execute("SELECT state FROM games WHERE user_id = ? AND game = ?", (uid, game)).fetchone()
    if not row:
        raise HTTPException(400, "no_game")
    return json.loads(row["state"])


def drop_game(c, uid, game):
    c.execute("DELETE FROM games WHERE user_id = ? AND game = ?", (uid, game))


# ------------------------------ Haftalik TOP ------------------------------
# Sovrin jamg'armasi haftada ko'rilgan reklamaga bog'liq: har reklamaga 4 token.
# Paket sharti (8 token = 1 reklama) bilan birga chiqim daromaddan oshmaydi (CPM >= 0.5, 100 gem ~ $1).
TOKENS_PER_AD_POOL = 4
TOP1_MAX = 17500        # 100 gem paketining 70%
MIN_WEEK_ADS = 10       # reytingda qatnashish uchun
SHARES = {3: [60, 25, 15], 5: [50, 20, 12, 10, 8], 10: [40, 15, 10, 8, 7, 6, 5, 4, 3, 2]}


def week_days(back=0):
    now = time.time() + TZ_OFFSET
    monday = now - time.gmtime(now).tm_wday * 86400 - back * 7 * 86400
    return [time.strftime("%Y-%m-%d", time.gmtime(monday + i * 86400)) for i in (0, 6)]


def week_table(c, back=0):
    days = week_days(back)
    total = c.execute("SELECT COALESCE(SUM(ads),0) AS n FROM daily WHERE day BETWEEN ? AND ?", days).fetchone()["n"]
    rows = c.execute(
        "SELECT d.user_id, u.first_name, SUM(d.ads) * 10 + SUM(CASE WHEN d.wins > 5 THEN 5 ELSE d.wins END) * 20 AS score"
        " FROM daily d JOIN users u ON u.user_id = d.user_id WHERE u.banned = 0 AND d.day BETWEEN ? AND ?"
        " GROUP BY d.user_id, u.first_name HAVING SUM(d.ads) >= ? ORDER BY score DESC, d.user_id",
        (*days, MIN_WEEK_ADS)).fetchall()
    k = 10 if len(rows) >= 40 else 5 if len(rows) >= 20 else 3
    shares = SHARES[k]
    pool = min(total * TOKENS_PER_AD_POOL, TOP1_MAX * 100 // shares[0])
    top = [(r, pool * s // 100) for r, s in zip(rows, shares)]
    return days[0], len(rows), top


def settle_week(c):
    # Arzon tekshiruv birinchi: o'tgan hafta allaqachon to'langan bo'lsa og'ir hisob-kitob qilinmaydi
    # (bu funksiya har bir so'rovda chaqiriladi).
    if c.execute("SELECT 1 FROM weekly_paid WHERE week = ?", (week_days(1)[0],)).fetchone():
        return
    week, _, top = week_table(c, back=1)
    if c.execute("INSERT INTO weekly_paid (week) VALUES (?) ON CONFLICT DO NOTHING", (week,)).rowcount != 1:
        return
    for r, prize in top:
        if prize:
            credit(c, r["user_id"], prize, "top")


def ad_count(c, uid):
    """Ko'rilgan reklamalar + TOP sovrini (sovrin tokeniga reklama sharti qo'yilmaydi)."""
    seen = c.execute("SELECT COALESCE(SUM(ads),0) AS n FROM daily WHERE user_id = ?", (uid,)).fetchone()["n"]
    won = c.execute("SELECT COALESCE(SUM(delta),0) AS n FROM ledger WHERE user_id = ? AND reason = 'top'",
                    (uid,)).fetchone()["n"]
    return int(seen) + int(won) // 8


# ------------------------------ Tapalka kunlik reytingi ------------------------------
def tap_winners(players):
    """5-9 kishi: top 1, 10-19: top 3, 20: top 5, 20 dan ko'p: top 10."""
    if players > 20:
        return 10
    if players == 20:
        return 5
    if players >= 10:
        return 3
    return 1 if players >= 5 else 0


def tap_rows(c, day):
    return c.execute(
        "SELECT d.user_id, u.first_name, d.score FROM daily d JOIN users u ON u.user_id = d.user_id"
        " WHERE d.day = ? AND d.taps >= ? AND d.score > 0 AND u.banned = 0"
        " ORDER BY d.score DESC, d.user_id",
        (day, TAP_TOP_MIN_PRESSES)).fetchall()


def settle_tap(c):
    """Tugagan kunlar uchun sovrinlarni bir marta to'laydi (oxirgi 7 kun)."""
    now = time.time()
    days = [day_str(now - 86400 * i) for i in range(1, 8)]
    paid = {r["day"] for r in c.execute("SELECT day FROM tap_paid WHERE day >= ?", (days[-1],)).fetchall()}
    for day in days:
        if day in paid:
            continue
        if c.execute("INSERT INTO tap_paid (day) VALUES (?) ON CONFLICT DO NOTHING", (day,)).rowcount != 1:
            continue
        rows = tap_rows(c, day)
        for r, prize in zip(rows, TAP_TOP_PRIZES.get(tap_winners(len(rows)), [])):
            credit(c, r["user_id"], prize, "taptop")


@app.get("/api/taptop")
def taptop(user=Depends(auth)):
    uid, day = user["id"], day_str()
    with tx() as c:
        settle_tap(c)
        rows = tap_rows(c, day)
        d = get_daily(c, uid, day)
    k = tap_winners(len(rows))
    rank = next((i for i, r in enumerate(rows, 1) if r["user_id"] == uid), None)
    return {
        "players": len(rows), "winners": k, "prizes": TAP_TOP_PRIZES.get(k, []),
        "top": [{"name": r["first_name"] or "?", "score": int(r["score"]), "me": r["user_id"] == uid}
                for r in rows[:10]],
        "me": {"rank": rank, "score": int(d["score"]), "presses": d["taps"]},
        "min_presses": TAP_TOP_MIN_PRESSES,
        "left": int(86400 - (time.time() + TZ_OFFSET) % 86400),
    }


@app.get("/api/weekly")
def weekly(user=Depends(auth)):
    with tx() as c:
        _, n, top = week_table(c)
    return {"players": n, "top": [{"name": r["first_name"] or "?", "score": int(r["score"]), "prize": pr,
                                   "me": r["user_id"] == user["id"]} for r, pr in top]}


# --------------------------- Olmos ovi (onlayn) ---------------------------
# O'yin holati xotirada (server bitta jarayonda ishlashi kerak). Kirish to'lovi games jadvalida
# belgilanadi: server qayta ishga tushsa, tugamagan o'yinlar to'lovi qaytariladi.
TURN_SECONDS, WIN_POINTS = 30, 50
pvp_lock = threading.Lock()
waiting, matches = {}, {}  # waiting: uid -> (ism, vaqt); matches: uid -> o'yin


def hunt_games(c, uid, day):
    return c.execute("SELECT COUNT(*) AS n FROM hunt_log WHERE day = ? AND (a = ? OR b = ?)",
                     (day, uid, uid)).fetchone()["n"]


def refund(c, uid, amount):
    """To'lovni qaytaradi (earned ga qo'shilmaydi)."""
    c.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, uid))
    c.execute("INSERT INTO ledger (user_id, delta, reason, ts) VALUES (?,?,?,?)",
              (uid, amount, "huntrefund", time.time()))


def refund_unfinished():
    with tx() as c:
        for r in c.execute("SELECT user_id, state FROM games WHERE game = 'hunt'").fetchall():
            refund(c, r["user_id"], json.loads(r["state"]))
        c.execute("DELETE FROM games WHERE game = 'hunt'")


def start_match(a, b):
    """Ikkala o'yinchidan to'lov oladi. Bitta tranzaksiya: yoki ikkalasi to'laydi, yoki hech kim.
    O'yin boshlana olmasa sababini qaytaradi: (uid, xato)."""
    day = day_str()
    with tx() as c:
        for uid in (a, b):
            u = get_user(c, uid)
            if u["banned"]:
                return uid, "banned"
            if u["balance"] < HUNT_FEE:
                return uid, "not_enough"
            if hunt_games(c, uid, day) >= HUNT_DAILY_GAMES:
                return uid, "hunt_limit"
        pair = c.execute("SELECT COUNT(*) AS n FROM hunt_log WHERE day = ? AND ((a = ? AND b = ?) OR (a = ? AND b = ?))",
                         (day, a, b, b, a)).fetchone()["n"]
        if pair >= HUNT_PAIR_DAILY:
            return None, "pair"
        for uid in (a, b):
            credit(c, uid, -HUNT_FEE, "huntfee")
            save_game(c, uid, "hunt", HUNT_FEE)
        c.execute("INSERT INTO hunt_log (day, a, b) VALUES (?,?,?)", (day, a, b))
    return None


def finish(m, winner):
    if m["over"]:
        return
    w = m["p"][winner]
    full = m["moves"] >= HUNT_MIN_MOVES
    reward = HUNT_PRIZE if full else HUNT_FEE * 2
    with tx() as c:
        for uid in m["p"]:
            drop_game(c, uid, "hunt")
        if not get_user(c, w, settle=False)["banned"]:
            credit(c, w, reward, "huntwin")
            if full:
                day = day_str()
                c.execute("UPDATE users SET points = points + ? WHERE user_id = ?", (WIN_POINTS, w))
                get_daily(c, w, day)
                c.execute("UPDATE daily SET wins = wins + 1 WHERE user_id = ? AND day = ?", (w, day))
    m["over"], m["winner"], m["reward"] = True, winner, reward


def neighbors(i):
    x, y = i % HUNT_SIZE, i // HUNT_SIZE
    return [b * HUNT_SIZE + a
            for a in range(max(0, x - 1), min(HUNT_SIZE, x + 2))
            for b in range(max(0, y - 1), min(HUNT_SIZE, y + 2)) if (a, b) != (x, y)]


def view_match(uid):
    m = matches.get(uid)
    if not m:
        return {"status": "waiting" if uid in waiting else "none"}
    if not m["over"] and time.time() > m["until"]:
        finish(m, 1 - m["turn"])
    me = m["p"].index(uid)
    b = m["board"]
    return {"status": "play", "id": m["id"], "board": b, "me": me, "turn": m["turn"],
            # bo'sh katakdagi raqam: atrofida nechta olmos borligi
            "hints": [sum(k in m["gems"] for k in neighbors(i)) if v == 2 else None for i, v in enumerate(b)],
            "reveal": [i for i in m["gems"] if b[i] == -1] if m["over"] else [],
            "last": m["last"], "names": m["names"], "score": m["score"], "moves": m["moves"],
            "over": m["over"], "winner": m["winner"], "reward": m["reward"],
            "left": max(0, int(m["until"] - time.time()))}


def leave(uid):
    waiting.pop(uid, None)
    m = matches.get(uid)
    if m:
        finish(m, 1 - m["p"].index(uid))
        matches.pop(uid, None)


def sweep():
    """Ikkala o'yinchi ham chiqib ketgan o'yinlarni yakunlaydi."""
    now = time.time()
    for uid, m in list(matches.items()):
        if not m["over"] and now > m["until"]:
            finish(m, 1 - m["turn"])
        if now - m["until"] > 600:
            matches.pop(uid, None)
    for uid, w in list(waiting.items()):
        if now - w[1] >= 6:
            del waiting[uid]


@app.post("/api/pvp/join")
def pvp_join(body: IdIn, user=Depends(auth)):
    uid, now = user["id"], time.time()
    if body.id != "hunt":
        raise HTTPException(404, "generic")
    with pvp_lock:
        leave(uid)
        sweep()
        with tx() as c:
            if get_user(c, uid)["balance"] < HUNT_FEE:
                raise HTTPException(400, "not_enough")
            if hunt_games(c, uid, day_str()) >= HUNT_DAILY_GAMES:
                raise HTTPException(400, "hunt_limit")
        name = (user.get("first_name") or "?")[:20]
        for other, (other_name, _) in list(waiting.items()):
            err = start_match(other, uid)
            if err:
                bad, code = err
                if bad == uid:
                    raise HTTPException(400, code)
                if bad == other:
                    del waiting[other]
                continue
            del waiting[other]
            size = HUNT_SIZE * HUNT_SIZE
            m = {"id": f"{now:.3f}-{other}", "p": [other, uid], "names": [other_name, name],
                 "turn": rng.randrange(2), "board": [-1] * size, "score": [0, 0], "moves": 0,
                 "over": False, "winner": None, "reward": 0, "last": None,
                 "until": now + TURN_SECONDS, "gems": set(rng.sample(range(size), HUNT_GEMS))}
            matches[other] = matches[uid] = m
            break
        else:
            waiting[uid] = (name, now)
        return view_match(uid)


@app.get("/api/pvp/state")
def pvp_state(user=Depends(auth)):
    uid = user["id"]
    with pvp_lock:
        if uid in waiting:
            waiting[uid] = (waiting[uid][0], time.time())
        return view_match(uid)


@app.post("/api/pvp/move")
def pvp_move(body: ScoreIn, user=Depends(auth)):
    uid, i = user["id"], body.score
    with pvp_lock:
        st = view_match(uid)
        if st["status"] != "play" or st["over"] or st["me"] != st["turn"]:
            return st
        m, me = matches[uid], st["me"]
        b = m["board"]
        if not 0 <= i < len(b) or b[i] != -1:
            return st
        m["moves"] += 1
        m["last"] = i
        hit = i in m["gems"]
        b[i] = me if hit else 2
        m["score"][me] += hit
        if m["score"][me] >= HUNT_TARGET:
            finish(m, me)
        else:
            m["turn"] = me if hit else 1 - me
            m["until"] = time.time() + TURN_SECONDS
        return view_match(uid)


@app.post("/api/pvp/leave")
def pvp_leave(user=Depends(auth)):
    with pvp_lock:
        leave(user["id"])
    return {"status": "none"}


# --------------------------------- Bot ---------------------------------
WELCOME = {
    "en": "Welcome! Earn tokens by playing, spinning the wheel and watching ads, then exchange them for game top-ups. Tap the button below to start.",
    "ru": "Добро пожаловать! Зарабатывай токены в играх, на колесе фортуны и за рекламу, а потом обменивай их на игровую валюту. Нажми кнопку ниже.",
    "uz": "Xush kelibsiz! O'yin o'ynab, g'ildirak aylantirib va reklama ko'rib token yig'ing, so'ng ularni o'yin valyutasiga almashtiring. Boshlash uchun pastdagi tugmani bosing.",
}


def webapp_kb():
    if not WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎮 Play / Играть / O'ynash", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    u = message.from_user
    with tx() as c:
        if is_banned(c, u.id):
            await message.answer("⛔️ Siz bloklangansiz.")
            return
        _, inviter = register(c, u.id, u.username, u.first_name, u.language_code,
                              parse_ref(command.args))
    if inviter:
        with suppress(Exception):
            await bot.send_message(inviter, f"👥 +{REFERRAL_BONUS}")
    await message.answer(WELCOME[lang_of(u.language_code)], reply_markup=webapp_kb())


def is_banned(c, uid):
    r = c.execute("SELECT banned FROM users WHERE user_id = ?", (uid,)).fetchone()
    return bool(r and r["banned"])


def find_user(c, ref):
    """ID yoki @username bo'yicha foydalanuvchi."""
    if ref.isdigit():
        return c.execute("SELECT * FROM users WHERE user_id = ?" + LOCK, (int(ref),)).fetchone()
    return c.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?)" + LOCK,
                     (ref.lstrip("@"),)).fetchone()


@dp.message(Command("addtoken"))
async def cmd_addtoken(message: Message, command: CommandObject):
    if message.from_user.id not in ADMIN_IDS:
        return
    args = (command.args or "").split()
    if len(args) != 2 or not re.fullmatch(r"-?[0-9]{1,9}", args[1]) or int(args[1]) == 0:
        await message.answer("Foydalanish: /addtoken <id yoki @username> <miqdor>\n"
                             "Ayirish uchun manfiy son: /addtoken 123456 -50")
        return
    amount = int(args[1])
    with tx() as c:
        u = find_user(c, args[0])
        if u:
            amount = max(amount, -u["balance"])  # balans manfiy bo'lmaydi
            credit(c, u["user_id"], amount, "admin")
    if not u:
        await message.answer("Foydalanuvchi topilmadi.")
        return
    await message.answer(f"✅ {u['user_id']}: {amount:+} token. Balans: {u['balance'] + amount}")
    if amount > 0:
        with suppress(Exception):
            await bot.send_message(u["user_id"], f"🎁 +{amount} token")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    now = time.time()
    day = day_str()
    midnight = now - (now + TZ_OFFSET) % 86400
    with tx() as c:
        def one(sql, *a):
            return int(c.execute(sql, a).fetchone()["n"])
        lines = [
            "📊 Statistika",
            f"👥 Jami foydalanuvchi: {one('SELECT COUNT(*) AS n FROM users')}",
            f"🆕 Bugun qo'shilgan: {one('SELECT COUNT(*) AS n FROM users WHERE created_at >= ?', midnight)}",
            f"🔥 Bugun faol: {one('SELECT COUNT(*) AS n FROM daily WHERE day = ?', day)}",
            f"⛔️ Bloklangan: {one('SELECT COUNT(*) AS n FROM users WHERE banned = 1')}",
            f"📺 Reklama bugun: {one('SELECT COALESCE(SUM(ads),0) AS n FROM daily WHERE day = ?', day)}",
            f"📺 Reklama jami: {one('SELECT COALESCE(SUM(ads),0) AS n FROM daily')}",
            f"💰 Balanslardagi token: {one('SELECT COALESCE(SUM(balance),0) AS n FROM users')}",
            f"🎮 Olmos ovi bugun: {one('SELECT COUNT(*) AS n FROM hunt_log WHERE day = ?', day)}",
            f"🧾 Buyurtmalar: kutilmoqda {one('SELECT COUNT(*) AS n FROM orders WHERE status = ?', 'pending')}, "
            f"bajarilgan {one('SELECT COUNT(*) AS n FROM orders WHERE status = ?', 'done')}",
        ]
    await message.answer("\n".join(lines))


async def set_ban(message: Message, command: CommandObject, banned: int):
    if message.from_user.id not in ADMIN_IDS:
        return
    ref = (command.args or "").strip()
    if not ref or " " in ref:
        await message.answer(f"Foydalanish: /{'ban' if banned else 'unban'} <id yoki @username>")
        return
    with tx() as c:
        u = find_user(c, ref)
        if u and not (banned and u["user_id"] in ADMIN_IDS):
            c.execute("UPDATE users SET banned = ? WHERE user_id = ?", (banned, u["user_id"]))
    if not u:
        await message.answer("Foydalanuvchi topilmadi.")
        return
    if banned and u["user_id"] in ADMIN_IDS:
        await message.answer("Adminni bloklab bo'lmaydi.")
        return
    if banned:
        with pvp_lock:
            leave(u["user_id"])
    await message.answer(f"{'⛔️ Bloklandi' if banned else '✅ Blokdan chiqarildi'}: {u['user_id']}")


@dp.message(Command("ban"))
async def cmd_ban(message: Message, command: CommandObject):
    await set_ban(message, command, 1)


@dp.message(Command("unban"))
async def cmd_unban(message: Message, command: CommandObject):
    await set_ban(message, command, 0)


@dp.message(Command("orders"))
async def cmd_orders(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    with tx() as c:
        rows = c.execute(
            "SELECT id, user_id, pack_id, player_id FROM orders WHERE status = 'pending' "
            "ORDER BY id LIMIT 30").fetchall()
    if not rows:
        await message.answer("Kutilayotgan buyurtma yo'q.")
        return
    await message.answer("\n".join(
        f"#{r['id']} · {pack_label(r['pack_id'])} · ID: {r['player_id']} · user {r['user_id']}"
        for r in rows) + "\n\nBajarilgach: /done <raqam>")


@dp.message(Command("done"))
async def cmd_done(message: Message, command: CommandObject):
    if message.from_user.id not in ADMIN_IDS:
        return
    if not (command.args and command.args.strip().isdigit()):
        await message.answer("Foydalanish: /done 12")
        return
    oid = int(command.args.strip())
    with tx() as c:
        row = c.execute("SELECT user_id, pack_id FROM orders WHERE id = ? AND status = 'pending'",
                        (oid,)).fetchone()
        if row:
            c.execute("UPDATE orders SET status = 'done' WHERE id = ?", (oid,))
    if not row:
        await message.answer("Bunday kutilayotgan buyurtma topilmadi.")
        return
    await message.answer(f"✅ #{oid} bajarildi deb belgilandi.")
    with suppress(Exception):
        await bot.send_message(row["user_id"], f"✅ {pack_label(row['pack_id'])}: done!")
