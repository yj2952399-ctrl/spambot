#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ============================================================
# spambot — 外部アプリ専用 軽量版
#
# 前提: このBotは「ユーザーインストール型の外部アプリ」。
#       サーバーに居ないので Bot直送レーン/メンバー取得/権限判定 は全部捨てた。
#       送信は「インタラクショントークンの followup」と「ユーザートークン」だけ。
#
# 速度のための設計:
#  - 全コマンドで defer / send_message を最初の1awaitにする（10062 を出さない）
#  - 1ボタン = 最大6通（1通目は interaction.response = ACK、残り5は followup）
#  - 送信は discord.py を通さず生HTTP（オブジェクト生成なし）
#  - 判定は「設定値だけ」。権限計算・fetch_member・レーン探索は無し
#  - GIFは起動直後に裏で1回だけ生成してキャッシュ（押した瞬間に待たせない）
#  - ディスク書き込みはデバウンス（1.5秒まとめ）
#  - on_ready は即return（同期やリストアは裏で回す・多重実行しない）
#  - Viewは全部 add_view で永続化（再起動してもボタンが死なない）
#
# 【修正】ユーザートークン経路を seed 自動化から分離
#  - cfg["auto"] による経路の自動切替を廃止（/spam・/spamall は seed 専用）
#  - /tokenspam を新設。ユーザートークンだけで送るので seed 設置は不要
#
# 【修正】/tokenspam を完全自動化＋ペース制御
#  - 開始ボタン1回で、計画した合計通数を最後まで自動で撃ち切る
#  - 合計送信数は 1〜500。チャンネルへは均等割り
#  - interval 秒でチャンネルごとの間隔を指定（0＝最速 / 0.25 などの小数可）
#  - ランダムメンションは 0＝使わない / 1〜10 で人数指定
#  - 停止ボタン（🛑）でいつでも中断
#
# 【追加】/extspam（別垢から外部アプリを叩くレーン）
#  - トークンは1つだけ使用（番号指定可・既定は1番）
#  - 開始で対象チャンネルへ /spam を送信し、出たパネルのボタンを全自動で押す
#  - メッセージ数は1ボタン=5通換算。5の倍数でない端数は切り捨て
#  - 押下間隔 delay 秒（0＝最速）。チャンネルは EXT_CONCURRENCY 並列
#
# 【修正】パネルは公開せず ephemeral のまま
#  - パネルは叩いたトークンのアカウント自身のものなので見えない問題は無い
#  - 同一プロセスなので、/spam が応答で得たメッセージIDを LAST_PANEL に記録し
#    /extspam はそれを待って押す（custom_id は spam:go:{0|1} で確定）
#  - 直近メッセージ走査やパネル削除は廃止
#
# 【修正】/interactions が 50035 INVALID_VERSION で弾かれる件
#  - data.version はコマンドの実バージョンが必要
#  - 起動時に /applications/{id}/commands から id と version を取得して保持
#  - 400 INVALID_VERSION が返ったらキャッシュを捨てて一度だけ取り直す
#
# 【修正】/interactions が Cannot serialize non-str key で全滅していた件
#  - aiohttp の json= をやめ、json.dumps(ensure_ascii=False) で自前直列化
#
# 【修正】チャンネル解決をキャッシュ非依存に
#  - 一覧は「ユーザートークン → Botトークン → キャッシュ」の順で REST 取得
#
# 【修正】/bomb の全弾発射
#  - ソケットは使い回す（limit_per_host=8）
#  - 切断系（Broken pipe / 接続断）は待たずに即リトライ
#  - 全弾GIF添付は既定OFF（BOMB_ATTACH）
#  - 1発目だけ先に単独で撃って結果をログに出す（切り分け用プローブ）
#  - 失効以外で失敗した弾は弾倉へ戻す
# ============================================================

import asyncio
import base64
import io
import json
import os
import random
import re
import socket
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import commands

API = "https://discord.com/api/v10"
USER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Discord/1.0"

# ==============================
# 定数
# ==============================
BOT_TOKEN = os.environ.get("BOT_TOKEN")

RAID_HEADER = "# raid by TOISHIN!!!!!!!!"
SERVER_NAME = "トイ神の集い"
DESCRIPTION = "Orangestarは神！！！！今すぐOrangestarの曲を聴いて君も蜜柑星人になろう🍊https://youtube.com/@orangestaras?si=WfcQEqBYvcgqC7PT"
INVITE = "https://discord.gg/EWJCrsGVbg"

MAX_PER_PRESS = 6           # 1ボタンあたりの上限（1通目は interaction.response）
TOKEN_CAPACITY = 5          # 1つのインタラクショントークンの残弾
MAX_SEEDS_PER_CHANNEL = 40
SEED_TTL = 14 * 60

SHOTS_PER_PRESS = 3         # 🧺 1回で積む弾
STOCK_MAX = 30              # 弾倉上限（= 1回の🚀で撃ち切る最大数）
STOCK_TTL = 13 * 60
BOMB_CONCURRENCY = 30       # 同時に走るコルーチン数（変更なし）

# /tokenspam
MAX_TOTAL = 500             # 1回の実行で撃てる合計通数（上限）
MENTION_MAX = 10            # ランダムメンションの最大人数
TOKEN_CONCURRENCY = 40      # 同時送信ワーカー数（バケットで結局待たされる）
MEMBER_CACHE_TTL = 600      # ランダムメンション用のメンバー一覧キャッシュ
CHANNEL_CACHE_TTL = 120     # チャンネル一覧キャッシュ
MAX_INTERVAL = 10.0         # interval の上限（秒）

# /extspam
MSG_PER_PRESS = 5           # 1ボタン = 5通換算（端数切り捨て用）
MAX_PRESSES = 100           # 1チャンネルあたりの押下上限
EXT_CONCURRENCY = 3         # 同時に進めるチャンネル数
EXT_PRESS_DELAY = 0.5       # 既定の押下間隔（秒）
PANEL_POLL_TRIES = 16       # パネルID待ちの試行回数
PANEL_POLL_WAIT = 0.25      # パネルID待ちの間隔（秒）

# ソケットは絞って使い回す（張りすぎると Broken pipe で全滅する）
SOCK_LIMIT = 32             # 全体の同時接続上限
SOCK_PER_HOST = 8           # discord.com への同時接続上限（ここが本数）

# /bomb の1発
BOMB_ATTACH = False         # True にすると全弾GIF添付（重い／既定は lite）
SHOT_TIMEOUT = 45.0         # 1回の試行のタイムアウト
SHOT_DEADLINE = 150.0       # 1発の絶対上限（締切）
SHOT_RETRIES = 20           # 429/切断で並び直す回数
SHOT_JITTER = 0.2           # 同時突入を散らす最大遅延(秒)
PROBE_TIMEOUT = 15.0        # 1発目のプローブ用タイムアウト
PROBE_RETRIES = 3
PROGRESS_EVERY = 2.0        # 進捗編集の間隔

GIF_FRAME_MS = 30           # 1フレームの表示時間(ms)。小さいほど速い
GIF_BLINK_CYCLES = 3        # 色パターンの繰り返し回数

USER_BURST, USER_PER = 5.0, 5.0
SEED_BURST, SEED_PER = 5.0, 5.0

RETRY_MAX = 6
DEFAULT_COUNT = MAX_PER_PRESS
DEFAULT_POWER = "normal"
DEFAULT_TOTAL = 60

POWER_CHOICES = [
    app_commands.Choice(name="lite（本文のみ・最速）", value="lite"),
    app_commands.Choice(name="normal（GIF全弾）", value="normal"),
    app_commands.Choice(name="heavy（embed10連）", value="heavy"),
]
MENTION_CHOICES = [
    app_commands.Choice(name="つける", value="on"),
    app_commands.Choice(name="つけない", value="off"),
]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.environ.get("CFG_PATH", os.path.join(BASE_DIR, "config.json"))
SEED_PATH = os.environ.get("SEED_PATH", os.path.join(BASE_DIR, "seeds.json"))

# ==============================
# 設定ストア
# ==============================
_CFG: dict[str, dict] = {}

def _blank() -> dict:
    return {
        "count": DEFAULT_COUNT,
        "power": DEFAULT_POWER,
        "interval": 0.0,
        "mention": True,
        "usertokens": [],
        "roles": [],
        "ignore": [],
    }

def load_cfg():
    global _CFG
    raw = {}
    if os.path.exists(CFG_PATH):
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:
            print(f"[cfg] 読込失敗: {type(e).__name__}: {e}")
    _CFG = {}
    for uid, c in (raw or {}).items():
        b = _blank()
        if isinstance(c, dict):
            b.update({k: v for k, v in c.items() if k in b})
        _CFG[str(uid)] = b
    print(f"[cfg] {len(_CFG)}人分")

def save_cfg():
    try:
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_CFG, f, ensure_ascii=False)
        os.replace(tmp, CFG_PATH)
    except Exception as e:
        print(f"[cfg] 保存失敗: {type(e).__name__}: {e}")

def cfg(uid) -> dict:
    k = str(uid)
    c = _CFG.get(k)
    if c is None:
        c = _blank()
        _CFG[k] = c
    return c

def seed_env():
    if not _CFG:
        return
    roles = [int(x) for x in os.environ.get("RAID_ROLE_IDS", "").split(",") if x.strip().isdigit()]
    if not roles:
        return
    for c in _CFG.values():
        if not c["roles"]:
            c["roles"] = roles
    save_cfg()

load_cfg()
seed_env()

# ==============================
# シード（設置済みチャンネルのインタラクショントークン）
# ==============================
SEEDS: dict[int, list[dict]] = {}
_seed_dirty = False
_flush_task: Optional[asyncio.Task] = None

def save_seeds():
    try:
        data = {}
        for gid, lst in SEEDS.items():
            data[str(gid)] = [
                {
                    "token": s["token"],
                    "channel_id": s["channel_id"],
                    "channel_name": s["channel_name"],
                    "user_id": s["user_id"],
                    "expires": s["expires"],
                    "used": int(s.get("used", 0)),
                }
                for s in lst
            ]
        tmp = SEED_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, SEED_PATH)
    except Exception as e:
        print(f"[seed] 保存失敗: {type(e).__name__}: {e}")

async def _flush_later():
    global _seed_dirty
    await asyncio.sleep(1.5)
    if _seed_dirty:
        _seed_dirty = False
        save_seeds()

def touch_seeds():
    global _seed_dirty, _flush_task
    _seed_dirty = True
    if _flush_task is None or _flush_task.done():
        try:
            _flush_task = asyncio.get_running_loop().create_task(_flush_later())
        except RuntimeError:
            save_seeds()

def load_seeds():
    global SEEDS
    SEEDS = {}
    if not os.path.exists(SEED_PATH):
        return
    try:
        with open(SEED_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        print(f"[seed] 読込失敗: {type(e).__name__}: {e}")
        return
    now = time.time()
    for gid, lst in (raw or {}).items():
        try:
            gid_i = int(gid)
        except Exception:
            continue
        keep = []
        for s in lst or []:
            try:
                if float(s.get("expires", 0)) <= now:
                    continue
                keep.append({
                    "token": s["token"],
                    "channel_id": int(s["channel_id"]),
                    "channel_name": s.get("channel_name") or str(s["channel_id"]),
                    "user_id": int(s["user_id"]),
                    "expires": float(s["expires"]),
                    "used": int(s.get("used", 0)),
                })
            except Exception:
                continue
        if keep:
            SEEDS[gid_i] = keep
    print(f"[seed] {sum(len(v) for v in SEEDS.values())}本")

load_seeds()

def gc_seeds(gid: int):
    lst = SEEDS.get(gid)
    if not lst:
        return
    now = time.time()
    before = len(lst)
    lst[:] = [s for s in lst if s["expires"] > now]
    if len(lst) != before:
        touch_seeds()
    if not lst:
        SEEDS.pop(gid, None)

def user_seeds(gid: Optional[int], uid: int) -> list[dict]:
    if gid is None:
        return []
    gc_seeds(gid)
    return [s for s in (SEEDS.get(gid) or []) if s["user_id"] == uid]

def remaining(s: dict) -> int:
    return max(0, TOKEN_CAPACITY - int(s.get("used", 0)))

def add_seed(gid: int, cid: int, uid: int, token: str, name: str):
    SEEDS.setdefault(gid, []).append({
        "token": token,
        "channel_id": cid,
        "channel_name": name,
        "user_id": uid,
        "expires": time.time() + SEED_TTL,
        "used": 0,
    })
    touch_seeds()

# ==============================
# 弾倉（/bomb・チャンネル別・トークンだけ保持）
# ==============================
STOCK: dict[tuple, list[tuple[float, str]]] = {}

def stock_live(uid: int, cid) -> list[tuple[float, str]]:
    key = (uid, cid)
    now = time.monotonic()
    items = [x for x in STOCK.get(key, []) if now - x[0] < STOCK_TTL]
    if items:
        STOCK[key] = items
    else:
        STOCK.pop(key, None)
    return items

def stock_put(uid: int, cid, token: str, shots: int) -> int:
    items = stock_live(uid, cid)
    now = time.monotonic()
    items.extend((now, token) for _ in range(max(1, shots)))
    STOCK[(uid, cid)] = items
    return len(items)

def stock_drop(uid: int, cid) -> int:
    n = len(stock_live(uid, cid))
    STOCK.pop((uid, cid), None)
    return n

def stock_take(uid: int, cid, n: int) -> list[str]:
    items = stock_live(uid, cid)
    n = max(1, n)
    take, rest = items[:n], items[n:]
    if rest:
        STOCK[(uid, cid)] = rest
    else:
        STOCK.pop((uid, cid), None)
    return [t for _, t in take]

def stock_return(uid: int, cid, tokens: list[str]):
    if not tokens:
        return
    items = stock_live(uid, cid)
    now = time.monotonic()
    items.extend((now, t) for t in tokens)
    STOCK[(uid, cid)] = items[:STOCK_MAX]

def stock_prune():
    now = time.monotonic()
    for key, items in list(STOCK.items()):
        live = [x for x in items if now - x[0] < STOCK_TTL]
        if live:
            STOCK[key] = live
        else:
            STOCK.pop(key, None)

# ==============================
# チャンネル一覧（キャッシュ非依存・REST）
# ==============================
_CHANNEL_CACHE: dict[int, tuple[float, list[tuple[int, str]]]] = {}

async def list_channels(owner: int, guild) -> list[tuple[int, str]]:
    """(channel_id, name) の一覧。ユーザートークン → Bot → キャッシュの順。"""
    gid = guild.id
    hit = _CHANNEL_CACHE.get(gid)
    if hit and time.time() - hit[0] < CHANNEL_CACHE_TTL:
        return hit[1]

    def parse(data) -> list[tuple[int, str]]:
        return [(int(c["id"]), c.get("name") or str(c["id"]))
                for c in data if c.get("type") in (0, 5)]

    out: list[tuple[int, str]] = []
    for t in alive_users(owner):
        try:
            async with http().get(
                f"{API}/guilds/{gid}/channels",
                headers={"Authorization": t["token"], "User-Agent": USER_UA},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200:
                    out = parse(await r.json())
                    if out:
                        break
                elif r.status == 401:
                    t["ok"] = False
                else:
                    print(f"[chan] user status={r.status}")
        except Exception as e:
            print(f"[chan] user {type(e).__name__}: {e}")

    if not out and BOT_TOKEN:
        try:
            async with http().get(
                f"{API}/guilds/{gid}/channels",
                headers={"Authorization": f"Bot {BOT_TOKEN}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200:
                    out = parse(await r.json())
                else:
                    print(f"[chan] bot status={r.status}")
        except Exception as e:
            print(f"[chan] bot {type(e).__name__}: {e}")

    if not out:
        out = [(c.id, c.name) for c in getattr(guild, "text_channels", [])]

    if out:
        _CHANNEL_CACHE[gid] = (time.time(), out)
    return out

def resolve_channels(index: list[tuple[int, str]], raw: str) -> tuple[list[int], list[str]]:
    by_name: dict[str, int] = {}
    for cid, name in index:
        by_name.setdefault(name.lower(), cid)

    out: list[int] = []
    unknown: list[str] = []
    seen: set[int] = set()
    for part in re.split(r"[,\s、]+", raw.strip()):
        if not part:
            continue
        body = part.lstrip("#")
        m = re.search(r"<#(\d+)>", part)
        cid: Optional[int] = None
        if m:
            cid = int(m.group(1))
        elif body.isdigit():
            cid = int(body)
        else:
            cid = by_name.get(body.lower())
        if cid is None:
            unknown.append(part)
            continue
        if cid in seen:
            continue
        seen.add(cid)
        out.append(cid)
    return out, unknown

def filter_ignore(owner: int, index: list[tuple[int, str]]) -> list[int]:
    pats = [p.lower() for p in cfg(owner)["ignore"]]
    return [cid for cid, name in index
            if not (pats and any(name.lower().startswith(p) for p in pats))]

# ==============================
# 計画・実行タスク・パネルID受け渡し
# ==============================
TOKEN_PLANS: dict[tuple, dict] = {}
TOKEN_RUNS: dict[tuple, asyncio.Task] = {}
EXT_PLANS: dict[tuple, dict] = {}
EXT_RUNS: dict[tuple, asyncio.Task] = {}
# /spam が立てたパネル: channel_id -> (monotonic, message_id)
LAST_PANEL: dict[int, tuple[float, int]] = {}

def token_plan_set(key: tuple, targets: list[int], count: int, mentions: int, interval: float):
    if len(TOKEN_PLANS) > 200:
        TOKEN_PLANS.clear()
    TOKEN_PLANS[key] = {"targets": targets, "count": count,
                        "mentions": mentions, "interval": interval}

def ext_plan_set(key: tuple, targets: list[int], presses: int, delay: float, token_index: int):
    if len(EXT_PLANS) > 200:
        EXT_PLANS.clear()
    EXT_PLANS[key] = {"targets": targets, "presses": presses,
                      "delay": delay, "token_index": token_index}

def run_done(task: asyncio.Task):
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        print(f"[task] 例外: {type(exc).__name__}: {exc}")
        traceback.print_exception(type(exc), exc, exc.__traceback__)

# ==============================
# ランダムメンション用のメンバー収集
# ==============================
_MEMBER_CACHE: dict[int, tuple[float, list[int]]] = {}

async def member_pool(guild) -> list[int]:
    gid = guild.id
    hit = _MEMBER_CACHE.get(gid)
    if hit and time.time() - hit[0] < MEMBER_CACHE_TTL:
        return hit[1]

    ids = [m.id for m in getattr(guild, "members", []) if not m.bot]
    if len(ids) < 30 and BOT_TOKEN:
        try:
            async with http().get(
                f"{API}/guilds/{gid}/members",
                params={"limit": 1000},
                headers={"Authorization": f"Bot {BOT_TOKEN}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200:
                    data = await r.json()
                    ids = [int(m["user"]["id"]) for m in data if not m["user"].get("bot")]
        except Exception as e:
            print(f"[member] 取得失敗: {type(e).__name__}: {e}")
    if ids:
        _MEMBER_CACHE[gid] = (time.time(), ids)
    return ids

def mention_prefix(pool: list[int], k: int) -> str:
    if k <= 0 or not pool:
        return ""
    picks = random.sample(pool, min(k, len(pool)))
    return " ".join(f"<@{u}>" for u in picks) + "\n"

# ==============================
# バケット
# ==============================
class Bucket:
    __slots__ = ("cap", "per", "tokens", "updated", "lock")

    def __init__(self, burst: float, per: float):
        self.cap = burst
        self.per = per
        self.tokens = burst
        self.updated = time.monotonic()
        self.lock = asyncio.Lock()

    async def acquire(self):
        while True:
            async with self.lock:
                now = time.monotonic()
                self.tokens = min(self.cap, self.tokens + (now - self.updated) * (self.cap / self.per))
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait = (1.0 - self.tokens) * (self.per / self.cap)
            await asyncio.sleep(wait)

_BUCKETS: dict[tuple, Bucket] = {}

def bucket(key: tuple, burst: float, per: float) -> Bucket:
    b = _BUCKETS.get(key)
    if b is None:
        b = Bucket(burst, per)
        _BUCKETS[key] = b
    return b

# ==============================
# HTTP
# ==============================
APP_ID: Optional[int] = None
CMD_META: dict[str, dict] = {}
_session: Optional[aiohttp.ClientSession] = None

SUPER_PROPS = base64.b64encode(json.dumps({
    "os": "Windows", "browser": "Chrome", "device": "",
    "system_locale": "ja-JP", "browser_user_agent": USER_UA,
    "browser_version": "120.0.0.0", "os_version": "10",
    "referrer": "", "referring_domain": "", "release_channel": "stable",
    "client_build_number": 300000, "client_event_source": None,
}).encode()).decode()

def http() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        conn = aiohttp.TCPConnector(
            limit=SOCK_LIMIT,
            limit_per_host=SOCK_PER_HOST,
            ttl_dns_cache=300,
            enable_cleanup_closed=True,
        )
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120), connector=conn)
    return _session

def wh_url(token: str) -> str:
    return f"{API}/webhooks/{APP_ID}/{token}?wait=false"

def snowflake() -> str:
    return str((int(time.time() * 1000) - 1420070400000) << 22)

async def _json(r) -> dict:
    try:
        return await r.json()
    except Exception:
        return {}

async def _text(r) -> str:
    try:
        return (await r.text())[:200].replace("\n", " ")
    except Exception:
        return ""

def _retry_after(r, body: dict) -> float:
    ra = body.get("retry_after")
    if ra is None:
        h = r.headers.get("Retry-After")
        try:
            ra = float(h) if h is not None else None
        except ValueError:
            ra = None
    try:
        return max(0.05, float(ra)) if ra is not None else 1.0
    except (TypeError, ValueError):
        return 1.0

async def _post(url: str, payload: dict, headers=None, gif: Optional[bytes] = None,
                timeout: float = 20.0, retries: int = RETRY_MAX,
                deadline: Optional[float] = None, tag: str = ""):
    for i in range(max(1, retries)):
        if deadline is not None and time.monotonic() >= deadline:
            return False, 0
        wait = 0.2 * (i + 1)
        try:
            ct = aiohttp.ClientTimeout(total=timeout)
            if gif is not None:
                form = aiohttp.FormData()
                form.add_field("payload_json", json.dumps(payload), content_type="application/json")
                form.add_field("files[0]", gif, filename="toykami.gif", content_type="image/gif")
                async with http().post(url, data=form, headers=headers, timeout=ct) as r:
                    status = r.status
                    if status < 300:
                        return True, status
                    if status == 429:
                        wait = _retry_after(r, await _json(r)) + random.uniform(0, 1.0)
                    elif status in (401, 403, 404):
                        print(f"[http]{tag} 即死 status={status} {await _text(r)}")
                        return False, status
                    elif status < 500:
                        print(f"[http]{tag} 失敗 status={status} {await _text(r)}")
                        return False, status
                    else:
                        print(f"[http]{tag} {status} {await _text(r)}")
                        wait = min(8.0, 0.5 * (i + 1)) + random.uniform(0, 0.5)
            else:
                async with http().post(url, json=payload, headers=headers, timeout=ct) as r:
                    status = r.status
                    if status < 300:
                        return True, status
                    if status == 429:
                        wait = _retry_after(r, await _json(r)) + random.uniform(0, 1.0)
                    elif status in (401, 403, 404):
                        print(f"[http]{tag} 即死 status={status} {await _text(r)}")
                        return False, status
                    elif status < 500:
                        print(f"[http]{tag} 失敗 status={status} {await _text(r)}")
                        return False, status
                    else:
                        print(f"[http]{tag} {status} {await _text(r)}")
                        wait = min(8.0, 0.5 * (i + 1)) + random.uniform(0, 0.5)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            print(f"[http]{tag} タイムアウト（{timeout:.0f}秒）")
        except (aiohttp.ClientConnectionError, OSError) as e:
            print(f"[http]{tag} 切断 {type(e).__name__}: {e}")
            wait = random.uniform(0.1, 0.4)
        except Exception as e:
            print(f"[http]{tag} {type(e).__name__}: {e}")
        if i + 1 < retries:
            await asyncio.sleep(wait)
    return False, 0

async def followup(token: str, payload: dict, gif: Optional[bytes] = None,
                   timeout: float = 20.0, retries: int = RETRY_MAX,
                   deadline: Optional[float] = None, tag: str = ""):
    return await _post(wh_url(token), payload, gif=gif, timeout=timeout,
                       retries=retries, deadline=deadline, tag=tag)

async def user_send(utoken: str, cid: int, payload: dict, gif: Optional[bytes] = None,
                    timeout: float = 20.0, retries: int = RETRY_MAX):
    return await _post(f"{API}/channels/{cid}/messages", payload,
                       headers={"Authorization": utoken, "User-Agent": USER_UA},
                       gif=gif, timeout=timeout, retries=retries)

# ---- コマンドの id / version 取得（/extspam 用）----
async def refresh_cmd_meta(names: Optional[list[str]] = None) -> bool:
    if not APP_ID or not BOT_TOKEN:
        return False
    try:
        async with http().get(
            f"{API}/applications/{APP_ID}/commands",
            headers={"Authorization": f"Bot {BOT_TOKEN}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            if r.status != 200:
                print(f"[cmdmeta] status={r.status} {await _text(r)}")
                return False
            for c in await r.json():
                CMD_META[c["name"]] = {
                    "id": int(c["id"]),
                    "version": str(c.get("version") or c["id"]),
                }
    except Exception as e:
        print(f"[cmdmeta] {type(e).__name__}: {e}")
        return False
    if names:
        return all(n in CMD_META for n in names)
    return True

async def ensure_cmd_meta(name: str) -> Optional[dict]:
    if name in CMD_META:
        return CMD_META[name]
    await refresh_cmd_meta([name])
    return CMD_META.get(name)

async def interact(utoken: str, payload: dict, retries: int = 6, tag: str = ""):
    """ユーザートークンで /interactions を叩く。(status, body) を返す。"""
    try:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except Exception as e:
        print(f"[interact]{tag} 直列化失敗 {type(e).__name__}: {e} keys={list(payload)}")
        return 0, {}

    headers = {
        "Authorization": utoken,
        "User-Agent": USER_UA,
        "X-Super-Properties": SUPER_PROPS,
        "X-Discord-Locale": "ja-JP",
        "Content-Type": "application/json",
    }
    for i in range(max(1, retries)):
        try:
            async with http().post(f"{API}/interactions", data=raw, headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=25)) as r:
                if r.status == 429:
                    body = await _json(r)
                    await asyncio.sleep(_retry_after(r, body) + 0.3)
                    continue
                if r.status < 300:
                    return r.status, await _json(r)
                if r.status in (401, 403, 404):
                    print(f"[interact]{tag} 即死 status={r.status} {await _text(r)}")
                    return r.status, {}
                body = await _json(r)
                print(f"[interact]{tag} status={r.status} {str(body)[:160]}")
                await asyncio.sleep(0.4 * (i + 1))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[interact]{tag} {type(e).__name__}: {e}")
            await asyncio.sleep(0.3)
    return 0, {}

async def user_me(token: str) -> Optional[dict]:
    try:
        async with http().get(f"{API}/users/@me",
                              headers={"Authorization": token, "User-Agent": USER_UA}) as r:
            if r.status != 200:
                return None
            return await r.json()
    except Exception:
        return None

async def warm_connection():
    async def one(i: int):
        try:
            async with http().get(f"{API}/gateway",
                                  timeout=aiohttp.ClientTimeout(total=10)) as r:
                return r.status
        except Exception as e:
            return f"{type(e).__name__}"
    res = await asyncio.gather(*(one(i) for i in range(4)))
    print(f"[warm] {res}")

# ==============================
# 返信ヘルパ
# ==============================
async def reply(interaction: discord.Interaction, text: str, ephemeral: bool = True):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(text, ephemeral=ephemeral)
    except Exception as e:
        print(f"[reply] {type(e).__name__}: {e}")

async def update(interaction: discord.Interaction, text: str):
    try:
        if interaction.response.is_done():
            await interaction.edit_original_response(content=text)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except Exception as e:
        print(f"[update] {type(e).__name__}: {e}")

async def panel(interaction: discord.Interaction, text: str, view: ui.View):
    """パネルを送ってメッセージを返す（/extspam がIDを使う）。"""
    try:
        if interaction.response.is_done():
            return await interaction.edit_original_response(content=text, view=view)
        return await interaction.response.send_message(text, view=view, ephemeral=True)
    except Exception as e:
        print(f"[panel] {type(e).__name__}: {e}")
        return None

def panel_owner(interaction: discord.Interaction, fallback: int) -> int:
    if fallback:
        return int(fallback)
    msg = interaction.message
    if msg is not None:
        meta = getattr(msg, "interaction_metadata", None) or getattr(msg, "interaction", None)
        uid = getattr(getattr(meta, "user", None), "id", None)
        if uid:
            return int(uid)
    return 0

def owner_ok(interaction: discord.Interaction, owner: int) -> bool:
    return owner == 0 or interaction.user.id == owner

# ==============================
# キープアライブ
# ==============================
class _Alive(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"alive")

    def log_message(self, *a):
        pass

def keep_alive():
    try:
        port = int(os.environ.get("PORT") or os.environ.get("BOT_PORT") or 8099)
        srv = HTTPServer(("0.0.0.0", port), _Alive)
    except Exception as e:
        print(f"[alive] 起動失敗: {type(e).__name__}: {e}")
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"[alive] port {port}")

# ==============================
# GIF
# ==============================
_GIF: Optional[bytes] = None
_gif_lock: Optional[asyncio.Lock] = None

def _make_gif() -> Optional[bytes]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as e:
        print(f"[gif] PIL無し: {type(e).__name__}: {e}")
        return None
    paths = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.otf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttf",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.otf",
    ]
    font = None
    for p in paths:
        if not os.path.exists(p):
            continue
        try:
            font = ImageFont.truetype(p, 110, index=0) if p.endswith(".ttc") else ImageFont.truetype(p, 110)
            break
        except Exception:
            continue
    if font is None:
        print("[gif] フォント無し")
        return None
    W, H, TEXT = 800, 600, "トイ神の集い"
    pairs = [((220, 30, 30), (255, 255, 255)), ((30, 60, 200), (255, 255, 255)), ((255, 255, 255), (0, 0, 0))]
    frames = []
    for bg, fg in pairs * GIF_BLINK_CYCLES:
        img = Image.new("RGB", (W, H), color=bg)
        d = ImageDraw.Draw(img)
        box = d.textbbox((0, 0), TEXT, font=font)
        x = (W - (box[2] - box[0])) / 2 - box[0]
        y = (H - (box[3] - box[1])) / 2 - box[1]
        d.text((x + 4, y + 4), TEXT, font=font, fill=(0, 0, 0))
        d.text((x, y), TEXT, font=font, fill=fg)
        frames.append(img)
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   loop=0, duration=GIF_FRAME_MS, optimize=False, disposal=2)
    return buf.getvalue()

async def gif_bytes() -> Optional[bytes]:
    global _GIF, _gif_lock
    if _GIF is not None:
        return _GIF
    if _gif_lock is None:
        _gif_lock = asyncio.Lock()
    async with _gif_lock:
        if _GIF is None:
            _GIF = await asyncio.to_thread(_make_gif) or b""
            print(f"[gif] {'OK' if _GIF else 'NG'} {len(_GIF)} bytes")
    return _GIF or None

async def take_gif(power: str) -> Optional[bytes]:
    if power == "lite":
        return None
    return await gif_bytes()

# ==============================
# 本文
# ==============================
def ad_text(guild) -> str:
    lines = [RAID_HEADER, "", f"# **🎉 {SERVER_NAME} に参加しよう！**",
             f"# **{DESCRIPTION}**", f"# **🔗 招待リンク: {INVITE}**"]
    if guild and guild.member_count:
        lines.append(f"# **👥 現在のメンバー数: {guild.member_count}人**")
    return "\n".join(lines)

def build_body(guild, mention: bool, roles: list[int]) -> str:
    head = "@everyone\n" if mention else ""
    if roles:
        head += f"<@&{random.choice(roles)}>\n"
    body = ad_text(guild)
    return head + body + "\n\u200b\n" + body

def build_embeds() -> list[discord.Embed]:
    out = []
    for i in range(10):
        e = discord.Embed(
            title="🎉 トイ神の集い" if i == 0 else None,
            description=DESCRIPTION,
            color=0xDC1E1E if i % 2 == 0 else 0x1E3CC8,
        )
        e.add_field(name="🔗 招待", value=INVITE, inline=False)
        e.set_footer(text=f"raid by TOISHIN {i + 1}/10")
        out.append(e)
    return out

def make_payload(body: str, mention: bool, roles: list[int], power: str):
    am = discord.AllowedMentions(everyone=mention, roles=bool(roles), users=False)
    payload = {"content": body, "allowed_mentions": am.to_dict()}
    embeds = build_embeds() if power == "heavy" else None
    if embeds:
        payload["embeds"] = [e.to_dict() for e in embeds]
    return payload, am, embeds

def want_count(uid: int) -> int:
    return max(1, min(MAX_PER_PRESS, int(cfg(uid)["count"])))

async def pace(interval: float, i: int):
    if interval > 0 and i:
        await asyncio.sleep(interval * i)

# ==============================
# 送信: このチャンネル
# ==============================
async def burst_here(interaction: discord.Interaction, n: int, mention: bool,
                     roles: list[int], power: str, interval: float) -> tuple[int, int]:
    body = build_body(interaction.guild, mention, roles)
    payload, am, embeds = make_payload(body, mention, roles, power)
    gif = await take_gif(power)
    ok = fail = 0

    try:
        kw = {"content": body, "allowed_mentions": am}
        if embeds:
            kw["embeds"] = embeds
        if gif:
            kw["file"] = discord.File(io.BytesIO(gif), filename="toykami.gif")
        await interaction.response.send_message(**kw)
        ok = 1
    except Exception as e:
        print(f"[burst] ACK失敗: {type(e).__name__}: {e}")
        fail = 1

    async def one(i: int):
        nonlocal ok, fail
        await pace(interval, i)
        good, _ = await followup(interaction.token, payload, gif)
        if good:
            ok += 1
        else:
            fail += 1

    await asyncio.gather(*(one(i) for i in range(1, n)))
    print(f"[burst] ok={ok} ng={fail}")
    return ok, fail

# ==============================
# 送信: シード
# ==============================
async def burst_seeds(gid: int, cid: int, uid: int, n: int, mention: bool,
                      roles: list[int], power: str, interval: float) -> tuple[int, int]:
    body = build_body(None, mention, roles)
    payload, _, _ = make_payload(body, mention, roles, power)
    gif = await take_gif(power)
    seeds = [s for s in (SEEDS.get(gid) or [])
             if s["user_id"] == uid and s["channel_id"] == cid and remaining(s) > 0]
    if not seeds:
        return 0, 0

    ok = fail = 0
    idx = 0
    lock = asyncio.Lock()

    async def one(i: int):
        nonlocal ok, fail, idx
        await pace(interval, i)
        async with lock:
            seed = None
            for _ in range(len(seeds)):
                cand = seeds[idx % len(seeds)]
                idx += 1
                if remaining(cand) > 0:
                    seed = cand
                    break
            if seed is None:
                fail += 1
                return
        await bucket(("s", seed["token"]), SEED_BURST, SEED_PER).acquire()
        good, status = await followup(seed["token"], payload, gif)
        if good:
            seed["used"] = int(seed.get("used", 0)) + 1
            ok += 1
        elif status in (401, 403, 404):
            seed["used"] = TOKEN_CAPACITY
            fail += 1
        else:
            seed["used"] = int(seed.get("used", 0)) + 1
            fail += 1
        touch_seeds()

    await asyncio.gather(*(one(i) for i in range(n)))
    return ok, fail

# ==============================
# 送信: ユーザートークン（単一）
# ==============================
def alive_users(uid: int) -> list[dict]:
    return [t for t in cfg(uid)["usertokens"] if t.get("ok", True)]

async def burst_users(uid: int, cid: int, n: int, mention: bool,
                      roles: list[int], power: str, interval: float) -> tuple[int, int]:
    body = build_body(None, mention, roles)
    payload, _, _ = make_payload(body, mention, roles, power)
    gif = await take_gif(power)
    pool = alive_users(uid)
    if not pool:
        return 0, 0

    ok = fail = 0
    idx = 0
    lock = asyncio.Lock()

    async def one(i: int):
        nonlocal ok, fail, idx
        await pace(interval, i)
        async with lock:
            t = pool[idx % len(pool)]
            idx += 1
        await bucket(("u", t["token"], cid), USER_BURST, USER_PER).acquire()
        good, status = await user_send(t["token"], cid, payload, gif)
        if good:
            ok += 1
        else:
            if status in (401, 403):
                t["ok"] = False
            fail += 1

    await asyncio.gather(*(one(i) for i in range(n)))
    return ok, fail

async def send_to(uid: int, gid: Optional[int], cid: int, n: int,
                  mention: bool, roles: list[int], power: str, interval: float):
    return await burst_seeds(gid, cid, uid, n, mention, roles, power, interval)

def sendable(guild, member, uid: int) -> list:
    pats = [p.lower() for p in cfg(uid)["ignore"]]
    out = []
    for ch in getattr(guild, "text_channels", []):
        if pats and any(ch.name.lower().startswith(p) for p in pats):
            continue
        if member is not None:
            try:
                if not ch.permissions_for(member).send_messages:
                    continue
            except Exception:
                pass
        out.append(ch)
    return out

# ==============================
# View: /spam
# ==============================
class SpamView(ui.View):
    def __init__(self, owner: int, mention: bool):
        super().__init__(timeout=None)
        self.owner = owner
        self.mention = mention
        b = ui.Button(label="送信", style=discord.ButtonStyle.danger, emoji="📢",
                      custom_id=f"spam:go:{1 if mention else 0}")
        b.callback = self.go
        self.add_item(b)

    async def go(self, interaction: discord.Interaction):
        owner = panel_owner(interaction, self.owner)
        if not owner_ok(interaction, owner):
            await reply(interaction, "## ❌ **このボタンは実行者専用です。**")
            return
        owner = owner or interaction.user.id
        c = cfg(owner)
        await burst_here(interaction, want_count(owner), self.mention,
                         c["roles"], c["power"], c["interval"])

# ==============================
# View: /spamall
# ==============================
class SpamAllView(ui.View):
    def __init__(self, owner: int, mention: bool):
        super().__init__(timeout=None)
        self.owner = owner
        self.mention = mention
        b = ui.Button(label="全chに送信", style=discord.ButtonStyle.danger, emoji="💥",
                      custom_id=f"spamall:go:{1 if mention else 0}")
        b.callback = self.go
        self.add_item(b)

    async def go(self, interaction: discord.Interaction):
        owner = panel_owner(interaction, self.owner)
        if not owner_ok(interaction, owner):
            await reply(interaction, "## ❌ **このボタンは実行者専用です。**")
            return
        owner = owner or interaction.user.id
        if interaction.guild is None:
            await reply(interaction, "## ❌ **サーバー内で実行してください。**")
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return

        gid = interaction.guild_id
        c = cfg(owner)
        n = want_count(owner)
        targets: list[tuple[int, str]] = []

        seen = set()
        for s in user_seeds(gid, owner):
            if remaining(s) > 0 and s["channel_id"] not in seen:
                seen.add(s["channel_id"])
                targets.append((s["channel_id"], s["channel_name"]))
        if not targets:
            await reply(interaction, "## ❌ **対象がありません。**\n`/seed` で設置してください。")
            return

        ok = fail = 0
        lines: list[str] = []

        async def worker(cid: int, name: str):
            nonlocal ok, fail
            o, f = await send_to(owner, gid, cid, n, self.mention,
                                 c["roles"], c["power"], c["interval"])
            ok += o
            fail += f
            lines.append(f"・#{name}: {o}ok/{f}ng")

        await asyncio.gather(*(worker(cid, nm) for cid, nm in targets))
        lines.sort()
        print(f"[spamall] {len(targets)}ch ok={ok} ng={fail}")
        await reply(interaction,
                    f"# 💥 **{len(targets)}ch に {n}通ずつ**\n✅ {ok} / ❌ {fail}\n"
                    + "\n".join(lines[:30]))

# ==============================
# View: /tokenspam
# ==============================
class TokenSpamView(ui.View):
    def __init__(self, owner: int, mention: bool):
        super().__init__(timeout=None)
        self.owner = owner
        self.mention = mention
        flag = 1 if mention else 0
        b1 = ui.Button(label="開始", style=discord.ButtonStyle.danger, emoji="🚀",
                       custom_id=f"tokenspam:go:{flag}")
        b1.callback = self.go
        b2 = ui.Button(label="停止", style=discord.ButtonStyle.secondary, emoji="🛑",
                       custom_id=f"tokenspam:stop:{flag}")
        b2.callback = self.stop
        self.add_item(b1)
        self.add_item(b2)

    async def _guard(self, interaction) -> Optional[int]:
        owner = panel_owner(interaction, self.owner)
        if not owner_ok(interaction, owner):
            await reply(interaction, "## ❌ **このパネルは実行者専用です。**")
            return None
        if interaction.guild is None:
            await reply(interaction, "## ❌ **サーバー内で実行してください。**")
            return None
        return owner or interaction.user.id

    async def go(self, interaction: discord.Interaction):
        owner = await self._guard(interaction)
        if owner is None:
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return

        key = (owner, interaction.channel_id)
        running = TOKEN_RUNS.get(key)
        if running is not None and not running.done():
            await update(interaction, "## ⚠️ **すでに送信中です**\n-# 🛑 で停止できます。")
            return

        plan = TOKEN_PLANS.get(key)
        if not plan:
            index = await list_channels(owner, interaction.guild)
            targets = filter_ignore(owner, index)
            if not targets:
                targets = [ch.id for ch in sendable(interaction.guild, interaction.user, owner)]
            plan = {
                "targets": targets,
                "count": min(MAX_TOTAL, max(1, len(targets)) * want_count(owner)),
                "mentions": 0,
                "interval": 0.0,
            }
        if not plan["targets"]:
            await update(interaction, "## ❌ **送信先がありません。**")
            return
        if not alive_users(owner):
            await update(interaction, "## ❌ **有効なユーザートークンがありません。**")
            return

        task = asyncio.create_task(self.run(interaction, owner, key, plan))
        task.add_done_callback(run_done)
        TOKEN_RUNS[key] = task

    async def stop(self, interaction: discord.Interaction):
        owner = await self._guard(interaction)
        if owner is None:
            return
        key = (owner, interaction.channel_id)
        running = TOKEN_RUNS.get(key)
        if running is None or running.done():
            try:
                await interaction.response.send_message("## ℹ️ **送信中ではありません。**", ephemeral=True)
            except Exception:
                pass
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return
        running.cancel()
        await update(interaction, "🛑 **停止しました**")

    async def run(self, interaction: discord.Interaction, owner: int, key: tuple, plan: dict):
        c = cfg(owner)
        targets = list(plan["targets"])
        total = max(1, min(MAX_TOTAL, int(plan["count"])))
        k = max(0, min(MENTION_MAX, int(plan["mentions"])))
        gap = max(0.0, min(MAX_INTERVAL, float(plan.get("interval") or 0.0)))
        tokens = alive_users(owner)
        if not tokens:
            TOKEN_RUNS.pop(key, None)
            await update(interaction, "## ❌ **有効なユーザートークンがありません。**")
            return

        base, rem = divmod(total, len(targets))
        per = {cid: base + (1 if i < rem else 0) for i, cid in enumerate(targets)}
        per = {cid: n for cid, n in per.items() if n > 0}

        pool_members = await member_pool(interaction.guild) if k else []
        body = build_body(interaction.guild, self.mention, c["roles"])
        embeds = build_embeds() if c["power"] == "heavy" else None
        gif = await take_gif(c["power"])

        stats = {"ok": 0, "fail": 0, "done": 0}
        bad: dict[int, int] = {}
        stop_ev = asyncio.Event()
        idx = 0
        lock = asyncio.Lock()

        async def progress():
            while True:
                try:
                    await asyncio.wait_for(stop_ev.wait(), timeout=PROGRESS_EVERY)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    await interaction.edit_original_response(
                        content=f"# 🚀 **送信中…** {stats['done']}/{total}\n"
                                f"🏠 {len(per)}ch / ⏱ {gap:g}秒 / 🎲 {k}人\n"
                                f"✅ {stats['ok']} / ❌ {stats['fail']}")
                except Exception:
                    pass

        async def channel_run(cid: int, n: int):
            nonlocal idx
            for i in range(n):
                if i and gap > 0:
                    await asyncio.sleep(gap)
                try:
                    async with lock:
                        t = tokens[idx % len(tokens)]
                        idx += 1

                    content = body
                    if k:
                        content = mention_prefix(pool_members, k) + body
                    am = discord.AllowedMentions(everyone=self.mention,
                                                 roles=bool(c["roles"]),
                                                 users=bool(k))
                    payload = {"content": content, "allowed_mentions": am.to_dict()}
                    if embeds:
                        payload["embeds"] = [e.to_dict() for e in embeds]

                    await bucket(("u", t["token"], cid), USER_BURST, USER_PER).acquire()
                    good, status = await user_send(t["token"], cid, payload, gif)
                    if good:
                        stats["ok"] += 1
                    else:
                        if status in (401, 403):
                            t["ok"] = False
                        stats["fail"] += 1
                        bad[cid] = bad.get(cid, 0) + 1
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    print(f"[tokenspam] 送信例外 ch={cid}: {type(e).__name__}: {e}")
                    stats["fail"] += 1
                    bad[cid] = bad.get(cid, 0) + 1
                finally:
                    stats["done"] += 1

        print(f"[tokenspam] owner={owner} {len(per)}ch 合計{total}通 間隔{gap:g} メンション{k}")
        prog = asyncio.create_task(progress())
        runners = [asyncio.create_task(channel_run(cid, n)) for cid, n in per.items()]
        cancelled = False
        try:
            await asyncio.gather(*runners)
        except asyncio.CancelledError:
            cancelled = True
            for r in runners:
                r.cancel()
            await asyncio.gather(*runners, return_exceptions=True)
        except Exception as e:
            print(f"[tokenspam] gather例外: {type(e).__name__}: {e}")
            for r in runners:
                r.cancel()
            await asyncio.gather(*runners, return_exceptions=True)
        finally:
            stop_ev.set()
            try:
                await prog
            except Exception:
                pass
            TOKEN_RUNS.pop(key, None)
            save_cfg()

        head = (f"# {'🛑 中断' if cancelled else '🚀 完了'} **{stats['done']}/{total}通**\n"
                f"🏠 {len(per)}ch / ⏱ {gap:g}秒 / 🎲 {k}人\n"
                f"✅ {stats['ok']} / ❌ {stats['fail']}")
        if bad:
            worst = sorted(bad.items(), key=lambda x: -x[1])[:10]
            head += "\n" + "\n".join(f"・<#{cid}>: {cnt}ng" for cid, cnt in worst)
        print(f"[tokenspam] done ok={stats['ok']} ng={stats['fail']} cancelled={cancelled}")
        await update(interaction, head)

# ==============================
# View: /extspam
# ==============================
class ExtSpamView(ui.View):
    def __init__(self, owner: int, mention: bool):
        super().__init__(timeout=None)
        self.owner = owner
        self.mention = mention
        flag = 1 if mention else 0
        b1 = ui.Button(label="実行", style=discord.ButtonStyle.danger, emoji="🚀",
                       custom_id=f"extspam:go:{flag}")
        b1.callback = self.go
        b2 = ui.Button(label="停止", style=discord.ButtonStyle.secondary, emoji="🛑",
                       custom_id=f"extspam:stop:{flag}")
        b2.callback = self.stop
        self.add_item(b1)
        self.add_item(b2)

    async def _guard(self, interaction) -> Optional[int]:
        owner = panel_owner(interaction, self.owner)
        if not owner_ok(interaction, owner):
            await reply(interaction, "## ❌ **このパネルは実行者専用です。**")
            return None
        if interaction.guild is None:
            await reply(interaction, "## ❌ **サーバー内で実行してください。**")
            return None
        return owner or interaction.user.id

    async def go(self, interaction: discord.Interaction):
        owner = await self._guard(interaction)
        if owner is None:
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return

        key = (owner, interaction.channel_id)
        running = EXT_RUNS.get(key)
        if running is not None and not running.done():
            await update(interaction, "## ⚠️ **すでに実行中です**\n-# 🛑 で停止できます。")
            return

        plan = EXT_PLANS.get(key)
        if not plan:
            index = await list_channels(owner, interaction.guild)
            targets = filter_ignore(owner, index)
            plan = {"targets": targets, "presses": 2,
                    "delay": EXT_PRESS_DELAY, "token_index": 1}
        if not plan["targets"]:
            await update(interaction, "## ❌ **送信先がありません。**")
            return
        if not alive_users(owner):
            await update(interaction, "## ❌ **有効なユーザートークンがありません。**")
            return
        if await ensure_cmd_meta("spam") is None:
            await update(interaction, "## ❌ **/spam のID/version未取得**\n-# 少し待ってから再実行してください。")
            return

        task = asyncio.create_task(self.run(interaction, owner, key, plan))
        task.add_done_callback(run_done)
        EXT_RUNS[key] = task

    async def stop(self, interaction: discord.Interaction):
        owner = await self._guard(interaction)
        if owner is None:
            return
        key = (owner, interaction.channel_id)
        running = EXT_RUNS.get(key)
        if running is None or running.done():
            try:
                await interaction.response.send_message("## ℹ️ **実行中ではありません。**", ephemeral=True)
            except Exception:
                pass
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return
        running.cancel()
        await update(interaction, "🛑 **停止しました**")

    async def run(self, interaction: discord.Interaction, owner: int, key: tuple, plan: dict):
        targets = list(plan["targets"])
        presses = max(1, min(MAX_PRESSES, int(plan["presses"])))
        delay = max(0.0, min(5.0, float(plan.get("delay") or 0.0)))
        tokens = alive_users(owner)
        if not tokens:
            EXT_RUNS.pop(key, None)
            await update(interaction, "## ❌ **有効なユーザートークンがありません。**")
            return
        t = tokens[min(len(tokens), max(1, int(plan.get("token_index") or 1))) - 1]
        token = t["token"]
        gid = interaction.guild_id
        session = str(uuid.uuid4())
        custom_id = f"spam:go:{1 if self.mention else 0}"
        stats = {"ok": 0, "fail": 0, "done": 0}
        bad: dict[int, int] = {}
        stop_ev = asyncio.Event()
        sem = asyncio.Semaphore(EXT_CONCURRENCY)
        total = len(targets) * presses

        opt = [{"type": 3, "name": "everyone", "value": "on" if self.mention else "off"}]

        async def progress():
            while True:
                try:
                    await asyncio.wait_for(stop_ev.wait(), timeout=PROGRESS_EVERY)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    await interaction.edit_original_response(
                        content=f"# 🚀 **外部実行中…** {stats['done']}/{total}押下\n"
                                f"🏠 {len(targets)}ch × {presses}押し（{presses * MSG_PER_PRESS}通/ch）\n"
                                f"✅ {stats['ok']} / ❌ {stats['fail']}")
                except Exception:
                    pass

        async def one(cid: int):
            async with sem:
                try:
                    meta = await ensure_cmd_meta("spam")
                    if not meta:
                        stats["fail"] += presses
                        stats["done"] += presses
                        bad[cid] = bad.get(cid, 0) + presses
                        return
                    cmd_id = meta["id"]
                    version = meta["version"]

                    cmd_data = {
                        "version": version,
                        "id": str(cmd_id),
                        "name": "spam",
                        "type": 1,
                        "options": list(opt),
                    }
                    cmd_data["application_command"] = {
                        "version": version,
                        "id": str(cmd_id),
                        "name": "spam",
                        "type": 1,
                        "options": list(opt),
                        "application_id": str(APP_ID),
                        "guild_id": str(gid),
                    }
                    payload = {
                        "type": 2,
                        "application_id": str(APP_ID),
                        "guild_id": str(gid),
                        "channel_id": str(cid),
                        "session_id": session,
                        "nonce": snowflake(),
                        "data": cmd_data,
                    }
                    started = time.monotonic()
                    status, body = await interact(token, payload, tag=f" cmd ch={cid}")

                    if status == 400 and "INVALID_VERSION" in json.dumps(body):
                        CMD_META.pop("spam", None)
                        await refresh_cmd_meta(["spam"])
                        meta = CMD_META.get("spam")
                        if meta:
                            cmd_data["version"] = meta["version"]
                            cmd_data["id"] = str(meta["id"])
                            cmd_data["application_command"]["version"] = meta["version"]
                            cmd_data["application_command"]["id"] = str(meta["id"])
                            started = time.monotonic()
                            status, body = await interact(token, payload, tag=f" cmd2 ch={cid}")

                    if status >= 300:
                        print(f"[extspam] ch={cid} コマンド失敗 status={status}")
                        stats["fail"] += presses
                        stats["done"] += presses
                        bad[cid] = bad.get(cid, 0) + presses
                        return

                    # /spam が記録したパネルIDを待つ
                    mid = None
                    for _ in range(PANEL_POLL_TRIES):
                        hit = LAST_PANEL.get(cid)
                        if hit and hit[0] >= started:
                            mid = hit[1]
                            break
                        await asyncio.sleep(PANEL_POLL_WAIT)
                    if mid is None:
                        print(f"[extspam] ch={cid} パネルID未取得")
                        stats["fail"] += presses
                        stats["done"] += presses
                        bad[cid] = bad.get(cid, 0) + presses
                        return

                    for i in range(presses):
                        if i and delay > 0:
                            await asyncio.sleep(delay)
                        press = {
                            "type": 3,
                            "application_id": str(APP_ID),
                            "guild_id": str(gid),
                            "channel_id": str(cid),
                            "message_id": str(mid),
                            "session_id": session,
                            "nonce": snowflake(),
                            "data": {"component_type": 2, "custom_id": custom_id},
                        }
                        st, _ = await interact(token, press, tag=f" press ch={cid}")
                        if 200 <= st < 300:
                            stats["ok"] += 1
                        else:
                            stats["fail"] += 1
                            bad[cid] = bad.get(cid, 0) + 1
                        stats["done"] += 1
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    print(f"[extspam] ch={cid} 例外: {type(e).__name__}: {e}")
                    stats["fail"] += 1
                    stats["done"] += 1
                    bad[cid] = bad.get(cid, 0) + 1

        print(f"[extspam] owner={owner} {len(targets)}ch × {presses}押し delay={delay:g}")
        prog = asyncio.create_task(progress())
        runners = [asyncio.create_task(one(cid)) for cid in targets]
        cancelled = False
        try:
            await asyncio.gather(*runners)
        except asyncio.CancelledError:
            cancelled = True
            for r in runners:
                r.cancel()
            await asyncio.gather(*runners, return_exceptions=True)
        except Exception as e:
            print(f"[extspam] gather例外: {type(e).__name__}: {e}")
            for r in runners:
                r.cancel()
            await asyncio.gather(*runners, return_exceptions=True)
        finally:
            stop_ev.set()
            try:
                await prog
            except Exception:
                pass
            EXT_RUNS.pop(key, None)
            save_cfg()

        head = (f"# {'🛑 中断' if cancelled else '🚀 完了'} **{stats['done']}/{total}押下**\n"
                f"🏠 {len(targets)}ch × {presses}押し（{presses * MSG_PER_PRESS}通/ch）\n"
                f"✅ {stats['ok']} / ❌ {stats['fail']}")
        if bad:
            worst = sorted(bad.items(), key=lambda x: -x[1])[:10]
            head += "\n" + "\n".join(f"・<#{cid}>: {cnt}ng" for cid, cnt in worst)
        print(f"[extspam] done ok={stats['ok']} ng={stats['fail']} cancelled={cancelled}")
        await update(interaction, head)

# ==============================
# View: /bomb
# ==============================
class BombView(ui.View):
    def __init__(self, owner: int, mention: bool):
        super().__init__(timeout=None)
        self.owner = owner
        self.mention = mention
        flag = 1 if mention else 0
        b1 = ui.Button(label=f"+{SHOTS_PER_PRESS}発 貯める", style=discord.ButtonStyle.secondary,
                       emoji="🧺", custom_id=f"bomb:stock:{flag}")
        b1.callback = self.stock
        b2 = ui.Button(label="全弾 撃つ", style=discord.ButtonStyle.danger,
                       emoji="🚀", custom_id=f"bomb:fire:{flag}")
        b2.callback = self.fire
        b3 = ui.Button(label="破棄", style=discord.ButtonStyle.secondary, emoji="🗑",
                       custom_id=f"bomb:discard:{flag}")
        b3.callback = self.discard
        for b in (b1, b2, b3):
            self.add_item(b)

    async def _guard(self, interaction) -> Optional[int]:
        owner = panel_owner(interaction, self.owner)
        if not owner_ok(interaction, owner):
            await reply(interaction, "## ❌ **このパネルは実行者専用です。**")
            return None
        return owner or interaction.user.id

    async def stock(self, interaction: discord.Interaction):
        owner = await self._guard(interaction)
        if owner is None:
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return
        cid = interaction.channel_id
        have = len(stock_live(owner, cid))
        if have >= STOCK_MAX:
            await update(interaction, f"## ⚠️ **満杯です（{have}/{STOCK_MAX}発）**\n-# 🚀 で撃ってください。")
            return
        add = min(SHOTS_PER_PRESS, STOCK_MAX - have)
        n = stock_put(owner, cid, interaction.token, add)
        print(f"[stock] ch={cid} +{add} → {n} token={interaction.token[:12]}…")
        await update(interaction,
                     f"🧺 **+{add}発 → {n}発**\n-# このチャンネル専用・{int(STOCK_TTL / 60)}分有効")

    async def fire(self, interaction: discord.Interaction):
        owner = await self._guard(interaction)
        if owner is None:
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return

        cid = interaction.channel_id
        c = cfg(owner)
        items = stock_take(owner, cid, STOCK_MAX)
        if not items:
            await update(interaction, "## ℹ️ **弾倉は空です。**\n🧺 で貯めてください。")
            return

        total = len(items)
        power = c["power"] if BOMB_ATTACH else "lite"
        gif = await take_gif(power)
        body = build_body(interaction.guild, self.mention, c["roles"])
        payload, _, _ = make_payload(body, self.mention, c["roles"], power)

        print(f"[bomb] {total}発 app={APP_ID} gif={0 if gif is None else len(gif)}B "
              f"ch={cid} first_token={items[0][:12]}…")

        ok = fail = 0
        finished = 0
        retry: list[str] = []
        done = asyncio.Event()
        sem = asyncio.Semaphore(BOMB_CONCURRENCY)

        async def shot(token: str, idx: int, probe: bool = False):
            nonlocal ok, fail, finished
            t0 = time.monotonic()
            good = False
            status = 0
            async with sem:
                await asyncio.sleep(random.uniform(0, SHOT_JITTER))
                deadline = time.monotonic() + (PROBE_TIMEOUT * PROBE_RETRIES + 5 if probe
                                               else SHOT_DEADLINE)
                try:
                    good, status = await asyncio.wait_for(
                        followup(token, payload, gif,
                                 timeout=PROBE_TIMEOUT if probe else SHOT_TIMEOUT,
                                 retries=PROBE_RETRIES if probe else SHOT_RETRIES,
                                 deadline=deadline,
                                 tag=f" #{idx}" + ("P" if probe else "")),
                        timeout=deadline - time.monotonic() + 10,
                    )
                except asyncio.TimeoutError:
                    good, status = False, 0
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    print(f"[bomb] #{idx} 例外: {type(e).__name__}: {e}")
                    good, status = False, 0

            ms = int((time.monotonic() - t0) * 1000)
            print(f"[bomb] #{idx}{'P' if probe else ''} "
                  f"{'OK' if good else 'NG'} status={status} {ms}ms")
            if good:
                ok += 1
            else:
                fail += 1
                if status not in (401, 403, 404):
                    retry.append(token)
            finished += 1
            return good

        async def progress():
            while not done.is_set():
                try:
                    await asyncio.wait_for(done.wait(), timeout=PROGRESS_EVERY)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    await interaction.edit_original_response(
                        content=f"# 🚀 **発射中…** {finished}/{total}\n✅ {ok} / ❌ {fail}")
                except Exception:
                    pass

        prog = asyncio.create_task(progress())

        try:
            first_ok = await shot(items[0], 1, probe=True)
            print(f"[bomb] プローブ結果={'OK' if first_ok else 'NG'} → 残り{total - 1}発を一斉発射")
            if total > 1:
                await asyncio.gather(*(shot(t, i + 2) for i, t in enumerate(items[1:])))
        finally:
            done.set()
            try:
                await prog
            except Exception:
                pass

        stock_return(owner, cid, retry)
        left = len(stock_live(owner, cid))
        head = f"# 🚀 **{total}発 撃ちました**\n✅ {ok} / ❌ {fail}\n-# 残り {left}発"
        if retry:
            head += f"\n-# ♻️ {len(retry)}発を弾倉へ戻しました"
        await update(interaction, head)

    async def discard(self, interaction: discord.Interaction):
        owner = await self._guard(interaction)
        if owner is None:
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return
        n = stock_drop(owner, interaction.channel_id)
        await update(interaction, f"🗑 **{n}発 破棄しました**")

# ==============================
# View: /seed
# ==============================
class BreedView(ui.View):
    def __init__(self, owner: int):
        super().__init__(timeout=None)
        self.owner = owner
        b = ui.Button(label=f"+{TOKEN_CAPACITY}通", style=discord.ButtonStyle.success, emoji="🧬",
                      custom_id="breed:go")
        b.callback = self.breed
        self.add_item(b)

    async def breed(self, interaction: discord.Interaction):
        owner = panel_owner(interaction, self.owner)
        if not owner_ok(interaction, owner):
            await reply(interaction, "## ❌ **このボタンは実行者専用です。**")
            return
        owner = owner or interaction.user.id
        gid = interaction.guild_id
        cid = interaction.channel_id
        if gid is None or cid is None:
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return

        gc_seeds(gid)
        mine = [s for s in (SEEDS.get(gid) or [])
                if s["user_id"] == owner and s["channel_id"] == cid]
        if len(mine) >= MAX_SEEDS_PER_CHANNEL:
            await update(interaction, f"## ⚠️ **上限 {MAX_SEEDS_PER_CHANNEL}本**\n-# `/seedclear` で解除。")
            return

        name = getattr(interaction.channel, "name", None) or str(cid)
        add_seed(gid, cid, owner, interaction.token, name)
        total = sum(remaining(s) for s in (SEEDS.get(gid) or [])
                    if s["user_id"] == owner and s["channel_id"] == cid)
        await update(interaction, f"🧬 **+{TOKEN_CAPACITY}通 → 残り {total}通")

# ==============================
# Bot
# ==============================
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree

@tree.error
async def on_tree_error(interaction: discord.Interaction, error: Exception):
    orig = getattr(error, "original", error)
    print(f"[cmd] {type(orig).__name__}: {orig}")
    traceback.print_exception(type(orig), orig, orig.__traceback__)
    await reply(interaction, f"# ❌ **エラー**\n`{type(orig).__name__}: {orig}`")

def mention_of(interaction: discord.Interaction, arg: Optional[str]) -> bool:
    if arg == "on":
        return True
    if arg == "off":
        return False
    return bool(cfg(interaction.user.id)["mention"])

# ==============================
# /spam
# ==============================
@tree.command(name="spam", description="このチャンネルに送信（seed専用・1回6通・ボタン連打で増やせる）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(everyone="@everyone の扱い（未指定＝自分の設定）")
@app_commands.choices(everyone=MENTION_CHOICES)
async def cmd_spam(interaction: discord.Interaction, everyone: Optional[str] = None):
    # defer しない（パネルのメッセージIDを /extspam に渡すため）
    mention = mention_of(interaction, everyone)
    c = cfg(interaction.user.id)
    msg = await panel(
        interaction,
        f"🤓 **ボタンで送信**（1回 {want_count(interaction.user.id)}通・連打可）\n"
        f"📋 @everyone: {'つける' if mention else 'つけない'}\n"
        f"🔥 火力: {c['power']}\n"
        f"-# 経路: 🛰 seed（ユーザートークンで全chに送るなら `/tokenspam`）",
        SpamView(interaction.user.id, mention),
    )
    if msg is not None:
        LAST_PANEL[interaction.channel_id] = (time.monotonic(), int(msg.id))

# ==============================
# /bomb
# ==============================
@tree.command(name="bomb", description="🧺で3発貯めて🚀で全弾一斉発射（チャンネルごとの弾倉）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(everyone="@everyone の扱い（未指定＝自分の設定）")
@app_commands.choices(everyone=MENTION_CHOICES)
async def cmd_bomb(interaction: discord.Interaction, everyone: Optional[str] = None):
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception:
        return

    stock_prune()
    mention = mention_of(interaction, everyone)
    cid = interaction.channel_id
    await panel(
        interaction,
        f"💣 **このチャンネルの弾倉**\n"
        f"📋 @everyone: {'つける' if mention else 'つけない'}\n"
        f"🧺 弾倉: {len(stock_live(interaction.user.id, cid))}発\n"
        f"-# 🧺 1回 {SHOTS_PER_PRESS}発（最大{STOCK_MAX}発・{int(STOCK_TTL / 60)}分）\n"
        f"-# 🚀 全弾一斉発射 / 🗑 破棄",
        BombView(interaction.user.id, mention),
    )

# ==============================
# /seed
# ==============================
@tree.command(name="seed", description="このチャンネルを対象にする（🧬で増やす）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_seed(interaction: discord.Interaction):
    gid, cid = interaction.guild_id, interaction.channel_id
    if gid is None or cid is None:
        await interaction.response.send_message("## ❌ **サーバー内で実行してください。**", ephemeral=True)
        return

    gc_seeds(gid)
    mine = [s for s in (SEEDS.get(gid) or [])
            if s["user_id"] == interaction.user.id and s["channel_id"] == cid]
    if len(mine) >= MAX_SEEDS_PER_CHANNEL:
        await interaction.response.send_message(
            f"## ⚠️ **上限 {MAX_SEEDS_PER_CHANNEL}本**\n`/seedclear` で解除してください。", ephemeral=True)
        return

    name = getattr(interaction.channel, "name", None) or str(cid)
    add_seed(gid, cid, interaction.user.id, interaction.token, name)
    total = sum(remaining(s) for s in (SEEDS.get(gid) or [])
                if s["user_id"] == interaction.user.id and s["channel_id"] == cid)
    await interaction.response.send_message(
        f"## ✅ **設置 {len(mine) + 1}本**\n残り **{total}通**\n"
        f"🧬 で +{TOKEN_CAPACITY}通（連打可）\n-# {int(SEED_TTL / 60)}分有効。`/spamall` で発射。",
        view=BreedView(interaction.user.id), ephemeral=True)

@tree.command(name="seedlist", description="設置済みチャンネルを表示")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_seedlist(interaction: discord.Interaction):
    seeds = user_seeds(interaction.guild_id, interaction.user.id)
    if not seeds:
        await interaction.response.send_message("# ℹ️ **設置なし**", ephemeral=True)
        return
    now = time.time()
    by: dict[int, list[dict]] = {}
    for s in seeds:
        by.setdefault(s["channel_id"], []).append(s)
    lines = [f"{i}. #{g[0]['channel_name']} — 残り{sum(remaining(s) for s in g)}通 / "
             f"{int((min(s['expires'] for s in g) - now) / 60)}分"
             for i, g in enumerate(by.values(), 1)]
    await interaction.response.send_message(f"# 📌 設置 {len(by)}ch\n" + "\n".join(lines), ephemeral=True)

@tree.command(name="seedclear", description="設置を全解除")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_seedclear(interaction: discord.Interaction):
    gid = interaction.guild_id
    lst = SEEDS.get(gid) or []
    before = len(lst)
    lst[:] = [s for s in lst if s["user_id"] != interaction.user.id]
    if not lst:
        SEEDS.pop(gid, None)
    touch_seeds()
    await interaction.response.send_message(f"# ✅ **{before - len(lst)}本 解除**", ephemeral=True)

# ==============================
# /spamall
# ==============================
@tree.command(name="spamall", description="設置済み全chに一括送信（seed専用・1回6通/ch）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.describe(everyone="@everyone の扱い（未指定＝自分の設定）")
@app_commands.choices(everyone=MENTION_CHOICES)
async def cmd_spamall(interaction: discord.Interaction, everyone: Optional[str] = None):
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception:
        return

    mention = mention_of(interaction, everyone)
    c = cfg(interaction.user.id)
    n = want_count(interaction.user.id)
    seeds = user_seeds(interaction.guild_id, interaction.user.id)
    by = {s["channel_id"] for s in seeds if remaining(s) > 0}
    cap = sum(remaining(s) for s in seeds)

    head = (
        f"💥 **一括送信**（1回 {n}通/ch・連打可）\n"
        f"📋 @everyone: {'つける' if mention else 'つけない'}\n"
        f"🚚 経路: 🛰 seed\n"
        f"🔋 容量 {cap}通 / 設置 {len(by)}ch"
    )
    if not by:
        head += "\n## ⚠️ **設置なし。`/seed` が必要です。**\n-# ユーザートークンなら `/tokenspam`（seed不要）"

    await panel(interaction, head, SpamAllView(interaction.user.id, mention))

# ==============================
# /tokenspam
# ==============================
@tree.command(name="tokenspam",
              description="ユーザートークンで直接送信（複数ch・間隔・回数指定可・空＝全ch）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.describe(
    channels="送信先（#メンション / ID / 名前をカンマ・空白区切りで複数可。空＝全チャンネル）",
    count=f"合計送信数（1〜{MAX_TOTAL}）。送信先へ均等に割り振る",
    interval=f"チャンネルごとの送信間隔・秒（0＝最速 / 0.25 などの小数可 / 上限{MAX_INTERVAL:g}）",
    mentions=f"ランダムメンション数（0＝使わない / 1〜{MENTION_MAX}）",
    everyone="@everyone の扱い（未指定＝自分の設定）")
@app_commands.choices(everyone=MENTION_CHOICES)
async def cmd_tokenspam(interaction: discord.Interaction, channels: Optional[str] = None,
                        count: int = DEFAULT_TOTAL, interval: float = 0.0, mentions: int = 0,
                        everyone: Optional[str] = None):
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception:
        return

    if interaction.guild is None:
        await reply(interaction, "## ❌ **サーバー内で実行してください。**")
        return

    owner = interaction.user.id
    c = cfg(owner)
    if not c["usertokens"]:
        await reply(interaction, "## ❌ **ユーザートークン未登録**\n`/addusertoken` で登録してください。")
        return
    if not alive_users(owner):
        await reply(interaction, "## ❌ **有効なトークンが0件**\n`/myusertokens` で確認してください。")
        return

    count = max(1, min(MAX_TOTAL, int(count)))
    mentions = max(0, min(MENTION_MAX, int(mentions)))
    gap = max(0.0, min(MAX_INTERVAL, float(interval)))
    mention = mention_of(interaction, everyone)
    explicit = bool(channels and channels.strip())
    unknown: list[str] = []

    index = await list_channels(owner, interaction.guild)

    if explicit:
        targets, unknown = resolve_channels(index, channels)
        if not targets:
            await reply(interaction,
                        f"## ❌ **チャンネルが読めません**\n`{channels}`\n"
                        f"-# 一覧 {len(index)}件。`#名前` か ID をカンマ区切りで。")
            return
    else:
        targets = filter_ignore(owner, index)
        if not targets:
            targets = [ch.id for ch in sendable(interaction.guild, interaction.user, owner)]
        if not targets:
            await reply(interaction, "## ❌ **送信先がありません。**\n"
                                     "-# チャンネルを明示指定するか `/setignore` を確認してください。")
            return

    token_plan_set((owner, interaction.channel_id), targets, count, mentions, gap)

    per = count // len(targets)
    shown = ", ".join(f"<#{cid}>" for cid in targets[:15])
    if len(targets) > 15:
        shown += f" ほか{len(targets) - 15}ch"

    head = (
        f"🚀 **ユーザートークン直接送信**（開始で全自動）\n"
        f"📋 @everyone: {'つける' if mention else 'つけない'}\n"
        f"🎲 ランダムメンション: {mentions}人{'（なし）' if not mentions else ''}\n"
        f"🧑 トークン {len(alive_users(owner))}件 / 🏠 送信先 {len(targets)}ch"
        f"{'（全ch）' if not explicit else ''}\n"
        f"📮 合計 **{count}通**（1ch約{per}通・上限{MAX_TOTAL}）\n"
        f"⏱ 間隔 **{gap:g}秒**{'（最速）' if gap == 0 else ''}\n"
        f"-# {shown}"
    )
    if unknown:
        head += f"\n-# ⚠️ 読めない指定: {', '.join(unknown[:5])}"
    await panel(interaction, head, TokenSpamView(owner, mention))

# ==============================
# /extspam
# ==============================
@tree.command(name="extspam",
              description="別垢1つで /spam を送ってボタンを全自動押し（5通=1押し・端数切り捨て）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.describe(
    channels="送信先（#メンション / ID / 名前をカンマ・空白区切りで複数可。空＝全チャンネル）",
    count="1チャンネルあたりのメッセージ数（5の倍数。端数は切り捨て）",
    token_index="使うユーザートークンの番号（1〜）",
    delay=f"ボタン押下の間隔・秒（0＝最速 / 既定{EXT_PRESS_DELAY:g}）",
    everyone="@everyone の扱い（未指定＝自分の設定）")
@app_commands.choices(everyone=MENTION_CHOICES)
async def cmd_extspam(interaction: discord.Interaction, channels: Optional[str] = None,
                      count: int = 25, token_index: int = 1,
                      delay: float = EXT_PRESS_DELAY, everyone: Optional[str] = None):
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception:
        return

    if interaction.guild is None:
        await reply(interaction, "## ❌ **サーバー内で実行してください。**")
        return

    owner = interaction.user.id
    tokens = alive_users(owner)
    if not tokens:
        await reply(interaction, "## ❌ **ユーザートークン未登録/全滅**\n`/addusertoken` で登録してください。")
        return
    token_index = max(1, min(len(tokens), int(token_index)))
    if await ensure_cmd_meta("spam") is None:
        await reply(interaction, "## ❌ **/spam のID/version未取得**\n-# 少し待ってから再実行してください。")
        return

    count = max(MSG_PER_PRESS, count)
    presses = min(MAX_PRESSES, count // MSG_PER_PRESS)
    real = presses * MSG_PER_PRESS
    cut = count - real
    delay = max(0.0, min(5.0, float(delay)))
    mention = mention_of(interaction, everyone)
    explicit = bool(channels and channels.strip())
    unknown: list[str] = []

    index = await list_channels(owner, interaction.guild)
    if explicit:
        targets, unknown = resolve_channels(index, channels)
        if not targets:
            await reply(interaction, f"## ❌ **チャンネルが読めません**\n`{channels}`\n-# 一覧 {len(index)}件。")
            return
    else:
        targets = filter_ignore(owner, index)
        if not targets:
            targets = [ch.id for ch in sendable(interaction.guild, interaction.user, owner)]
        if not targets:
            await reply(interaction, "## ❌ **送信先がありません。**")
            return

    ext_plan_set((owner, interaction.channel_id), targets, presses, delay, token_index)

    shown = ", ".join(f"<#{cid}>" for cid in targets[:15])
    if len(targets) > 15:
        shown += f" ほか{len(targets) - 15}ch"

    head = (
        f"🧩 **外部アプリ実行**（/spam → ボタン全押し）\n"
        f"📋 @everyone: {'つける' if mention else 'つけない'}\n"
        f"🧑 使用トークン: **{token_index}番**（{len(tokens)}件中）\n"
        f"🏠 送信先 {len(targets)}ch{'（全ch）' if not explicit else ''}\n"
        f"📮 {presses}押し × {MSG_PER_PRESS}通 = **{real}通/ch**"
        f"（合計 {real * len(targets)}通）\n"
        f"⏱ 押下間隔 **{delay:g}秒**{'（最速）' if delay == 0 else ''}"
    )
    if cut:
        head += f"\n-# ✂️ 端数 {cut}通は切り捨て（5の倍数に丸め）"
    if unknown:
        head += f"\n-# ⚠️ 読めない指定: {', '.join(unknown[:5])}"
    head += f"\n-# {shown}"
    await panel(interaction, head, ExtSpamView(owner, mention))

# ==============================
# ユーザートークン
# ==============================
@tree.command(name="addusertoken", description="ユーザートークンを登録")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(token="ユーザートークン", label="名前")
async def cmd_addusertoken(interaction: discord.Interaction, token: str, label: str):
    await interaction.response.defer(ephemeral=True)
    token = token.strip()
    if token.lower().startswith("bot "):
        token = token[4:].strip()
    label = label.strip() or "user"

    c = cfg(interaction.user.id)
    if any(t["token"] == token for t in c["usertokens"]):
        await reply(interaction, "# ⚠️ **登録済みです。**")
        return

    try:
        me = await asyncio.wait_for(user_me(token), timeout=10)
    except asyncio.TimeoutError:
        me = None
    if me is None:
        await reply(interaction, "# ❌ **無効なトークンです。**")
        return

    c["usertokens"].append({"token": token, "label": label, "ok": True})
    save_cfg()
    await reply(interaction,
                f"# ✅ **登録: {label}**\n👤 {me.get('username')}\n"
                f"🧑 {len(c['usertokens'])}件\n-# 使うには `/tokenspam` か `/extspam`")

@tree.command(name="delusertoken", description="ユーザートークンを削除")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(number="番号")
async def cmd_delusertoken(interaction: discord.Interaction, number: int):
    c = cfg(interaction.user.id)
    if not 1 <= number <= len(c["usertokens"]):
        await interaction.response.send_message(f"# ❌ **1〜{len(c['usertokens'])}**", ephemeral=True)
        return
    item = c["usertokens"].pop(number - 1)
    save_cfg()
    await interaction.response.send_message(
        f"# ✅ **削除: {item.get('label')}**\n残り {len(c['usertokens'])}件", ephemeral=True)

@tree.command(name="myusertokens", description="ユーザートークン一覧")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_myusertokens(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    if not c["usertokens"]:
        await interaction.response.send_message("# ℹ️ **登録なし**", ephemeral=True)
        return
    lines = [f"{i}. {t.get('label')} {'✅' if t.get('ok', True) else '❌'}"
             for i, t in enumerate(c["usertokens"], 1)]
    await interaction.response.send_message(
        f"# 🧑 {len(c['usertokens'])}件\n" + "\n".join(lines), ephemeral=True)

# ==============================
# 設定系
# ==============================
@tree.command(name="setcount", description="1ボタンあたりの送信数（1〜6）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(count="1〜6")
async def cmd_setcount(interaction: discord.Interaction, count: int):
    if not 1 <= count <= MAX_PER_PRESS:
        await interaction.response.send_message(
            f"# ❌ **1〜{MAX_PER_PRESS} で指定してください。**", ephemeral=True)
        return
    cfg(interaction.user.id)["count"] = count
    save_cfg()
    await interaction.response.send_message(f"# ✅ **{count}通/ボタン**", ephemeral=True)

@tree.command(name="setinterval", description="送信間隔（0 = 最速・seed/spam用）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(interval="秒。0で最速")
async def cmd_setinterval(interaction: discord.Interaction, interval: float):
    if interval < 0:
        await interaction.response.send_message("# ❌ **0以上で。**", ephemeral=True)
        return
    cfg(interaction.user.id)["interval"] = interval
    save_cfg()
    await interaction.response.send_message(f"# ✅ **間隔 {interval}秒**", ephemeral=True)

@tree.command(name="seteveryone", description="@everyone の扱い")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.choices(mode=MENTION_CHOICES)
async def cmd_seteveryone(interaction: discord.Interaction, mode: str):
    cfg(interaction.user.id)["mention"] = (mode == "on")
    save_cfg()
    await interaction.response.send_message(
        f"# ✅ **@everyone: {'つける' if mode == 'on' else 'つけない'}**", ephemeral=True)

@tree.command(name="setpower", description="1発の重さ")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.choices(mode=POWER_CHOICES)
async def cmd_setpower(interaction: discord.Interaction, mode: str):
    cfg(interaction.user.id)["power"] = mode
    save_cfg()
    await interaction.response.send_message(f"# ✅ **火力 {mode}**", ephemeral=True)

@tree.command(name="setignore", description="除外チャンネル名（前方一致・カンマ区切り）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.describe(names="除外名（空で解除）")
async def cmd_setignore(interaction: discord.Interaction, names: str = ""):
    cfg(interaction.user.id)["ignore"] = [n.strip() for n in names.split(",") if n.strip()]
    save_cfg()
    await interaction.response.send_message(
        f"# ✅ **除外: {', '.join(cfg(interaction.user.id)['ignore']) or 'なし'}**", ephemeral=True)

@tree.command(name="addrole", description="踏みつけ用ロールIDを登録")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(role="ロール or ID")
async def cmd_addrole(interaction: discord.Interaction, role: str):
    txt = role.strip().strip("<@&>")
    if not txt.isdigit():
        await interaction.response.send_message("# ❌ **IDが読めません。**", ephemeral=True)
        return
    rid = int(txt)
    c = cfg(interaction.user.id)
    if rid in c["roles"]:
        await interaction.response.send_message("# ⚠️ **登録済み**", ephemeral=True)
        return
    c["roles"].append(rid)
    save_cfg()
    await interaction.response.send_message(f"# ✅ **登録: <@&{rid}>**", ephemeral=True)

@tree.command(name="delrole", description="ロールを削除")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(number="番号")
async def cmd_delrole(interaction: discord.Interaction, number: int):
    c = cfg(interaction.user.id)
    if not 1 <= number <= len(c["roles"]):
        await interaction.response.send_message(f"# ❌ **1〜{len(c['roles'])}**", ephemeral=True)
        return
    rid = c["roles"].pop(number - 1)
    save_cfg()
    await interaction.response.send_message(f"# ✅ **削除: <@&{rid}>**", ephemeral=True)

@tree.command(name="myroles", description="登録ロール一覧")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_myroles(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    if not c["roles"]:
        await interaction.response.send_message("# ℹ️ **登録なし**", ephemeral=True)
        return
    await interaction.response.send_message(
        "# 🎯 登録ロール\n" + "\n".join(f"{i}. <@&{r}>" for i, r in enumerate(c["roles"], 1)),
        ephemeral=True)

@tree.command(name="myconfig", description="設定表示")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_myconfig(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    await interaction.response.send_message(
        f"# ⚙️ 設定\n"
        f"火力: **{c['power']}** / 回数: **{c['count']}** / 間隔: **{c['interval']}秒**\n"
        f"@everyone: **{'つける' if c['mention'] else 'つけない'}**\n"
        f"🧑 ユーザー: **{len(c['usertokens'])}件** / 🎯 ロール: **{len(c['roles'])}件**\n"
        f"🚫 除外: **{', '.join(c['ignore']) or 'なし'}**",
        ephemeral=True)

@tree.command(name="resetconfig", description="設定を初期化（トークンは残す）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_resetconfig(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    keep_u = c["usertokens"]
    c.clear()
    c.update(_blank())
    c["usertokens"] = keep_u
    save_cfg()
    await interaction.response.send_message("# ✅ **初期化しました。**", ephemeral=True)

# ==============================
# 起動
# ==============================
_setup_done = False

@bot.event
async def on_ready():
    global APP_ID
    APP_ID = bot.application_id
    print(f"[ready] {bot.user} / app={APP_ID}")
    for m in (True, False):
        for v in (BombView(0, m), SpamView(0, m), SpamAllView(0, m),
                  TokenSpamView(0, m), ExtSpamView(0, m)):
            try:
                bot.add_view(v)
            except Exception as e:
                print(f"[ready] add_view失敗: {type(e).__name__}: {e}")
    try:
        bot.add_view(BreedView(0))
    except Exception as e:
        print(f"[ready] add_view失敗: {type(e).__name__}: {e}")
    asyncio.create_task(_slow_setup())

async def _slow_setup():
    global _setup_done
    if _setup_done:
        return
    _setup_done = True
    await warm_connection()
    await gif_bytes()
    for guild in list(bot.guilds):
        gc_seeds(guild.id)
    CMD_META.clear()
    try:
        synced = await tree.sync()
        print(f"[ready] 同期 {len(synced)}件")
    except Exception as e:
        print(f"[ready] 同期失敗: {type(e).__name__}: {e}")
    await refresh_cmd_meta(["spam"])

@bot.event
async def on_close():
    global _session
    if _session and not _session.closed:
        try:
            await _session.close()
        except Exception:
            pass
    _session = None

def reset_runtime():
    global _gif_lock
    _BUCKETS.clear()
    _gif_lock = None

keep_alive()

if not BOT_TOKEN:
    print("WARNING: BOT_TOKEN 未設定（5秒ごとに再試行する）")

while True:
    try:
        bot.run(BOT_TOKEN)
    except KeyboardInterrupt:
        break
    except Exception as e:
        print(f"[main] 停止: {type(e).__name__}: {e}")
    reset_runtime()
    time.sleep(3)