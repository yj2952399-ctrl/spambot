print("✅ ✅ ✅ プログラム開始！一番最初の行まで到達！")

# ============================================================
# 外部専用版（seed手動 / ユーザートークン自動 を切替）
#  - Bot直送は既定OFF（外部アプリは鯖に居ないため）。/setnative on で復活
#  - 既定の経路は followup 一本。バケットで律速せず、429は個別に待って再送
#  - メンバー取得(fetch_member)はキャッシュのみ。404は鯖ごとに120秒記憶
#  - 自動モード: ユーザートークンで直送。seedも🧬も不要・5通制限なし
#  - 手動モード: seed + 🧬（5通/本）で送る従来動作
#  - seedはインタラクショントークン直（create_webhookの往復なし）
#  - 自動モードの対象は seed があればそのch、無ければ送信可能ch全部
#  - ユーザートークンは名前付きで複数登録・ローテーション
#  - バケットは アプリ共有 / seedトークン / ユーザー×チャンネル で分離
#  - discord.py 2.6.2 の HTTPClient API（loop必須 / tokenはstatic_login / params方式）に追従
#  - サブBotトークンは 番号 / 名前 / 一括 で解除できる
#  - 死んだレーンは (レーン×チャンネル) 単位でTTL付き回避。50001はギルドごと回避
#  - /fixpool で鯖に居ない・無効なレーンを実体ごと削除
#  - 速度重視: 偵察なし・全弾を最初から並列
#  - /bomb: 外部モード専用の弾倉。🧺1回で5発。弾倉はチャンネルごと（横断しない）
#  - コマンドは必ず先にdefer（3秒超えの10062 Unknown interaction を防ぐ）
# ============================================================

import io
import os
import json
import random
import time
import asyncio
import inspect
import logging
import threading
import traceback
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Optional

import aiohttp
from PIL import Image, ImageDraw, ImageFont
import discord
from discord import ui, app_commands
from discord.ext import commands

logging.getLogger("discord.http").setLevel(logging.ERROR)
logging.getLogger("discord.gateway").setLevel(logging.ERROR)

API_BASE = "https://discord.com/api/v10"
USER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Discord/1.0"

# ==============================================
# ✅ GIF生成（メモリ保持）
# ==============================================
def generate_gif() -> Optional[bytes]:
    print("[GIF生成] 🚀 === 開始 ===")
    try:
        WIDTH, HEIGHT = 800, 600
        TEXT = "トイ神の集い"
        COLORS = [(220, 30, 30), (30, 60, 200), (255, 255, 255)]
        TEXT_COLORS = [(255, 255, 255), (255, 255, 255), (0, 0, 0)]
        FRAME_DURATION = 100
        FONT_PATHS = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.otf",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttf",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.otf",
        ]

        font = None
        for path in FONT_PATHS:
            if not os.path.exists(path):
                continue
            try:
                if path.endswith(".ttc"):
                    font = ImageFont.truetype(path, 110, index=0)
                else:
                    font = ImageFont.truetype(path, 110)
                print(f"[GIF生成] ✅ フォント発見: {path}")
                break
            except Exception as e:
                print(f"[GIF生成] ⚠️ {path} 読み込み失敗: {type(e).__name__}: {e}")

        if font is None:
            print("[GIF生成] ❌ フォントなし → GIFなしで継続")
            return None

        frames = []
        for bg, fg in zip(COLORS, TEXT_COLORS):
            img = Image.new("RGB", (WIDTH, HEIGHT), color=bg)
            draw = ImageDraw.Draw(img)
            bbox = draw.textbbox((0, 0), TEXT, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            x = (WIDTH - tw) / 2 - bbox[0]
            y = (HEIGHT - th) / 2 - bbox[1]
            draw.text((x + 4, y + 4), TEXT, font=font, fill=(0, 0, 0, 80))
            draw.text((x, y), TEXT, font=font, fill=fg)
            frames.append(img)

        buf = io.BytesIO()
        frames[0].save(
            buf, format="GIF", save_all=True, append_images=frames[1:],
            loop=0, duration=FRAME_DURATION, optimize=False, disposal=2,
        )
        data = buf.getvalue()
        print(f"[GIF生成] ✅ 成功！ {len(data)} bytes（メモリ保持）")
        return data
    except Exception as e:
        print(f"[GIF生成] ❌ 致命的エラー: {type(e).__name__}: {e}")
        traceback.print_exc()
        return None

GIF_BYTES = generate_gif()

def make_gif_file():
    if not GIF_BYTES:
        return None
    return discord.File(io.BytesIO(GIF_BYTES), filename="toykami.gif")

# ==============================
# 定数
# ==============================
BOT_TOKEN = os.environ.get("BOT_TOKEN", None)
if not BOT_TOKEN:
    print("WARNING: BOT_TOKEN 未設定")

# Bot直送（Bot API）を使うか。外部アプリは鯖に居ないので既定OFF
NATIVE_ENABLED = os.environ.get("NATIVE", "0").strip() in ("1", "on", "true", "yes")

RAID_HEADER = "# raid by TOISHIN!!!!!!!!"
DEFAULT_SERVER_NAME = "トイ神の集い"
DEFAULT_DESCRIPTION = "Orangestarは神！！！！今すぐOrangestarの曲を聴いて君も蜜柑星人になろう🍊https://youtube.com/@orangestaras?si=WfcQEqBYvcgqC7PT"
DEFAULT_INVITE_LINK = "https://discord.gg/EWJCrsGVbg"

TOKEN_CAPACITY = 5
RETRY_MAX = 6

MAX_SEEDS_PER_CHANNEL = 40

# アプリ経由（インタラクション）はアプリ単位で共有される
BUCKET_BURST = 4.0
BUCKET_PER = 1.8
# ユーザートークンはチャンネル単位で 5通/5秒
USER_BUCKET_BURST = 5.0
USER_BUCKET_PER = 5.0
# seed（インタラクショントークン）はトークン単位で 5通/5秒
SEED_BUCKET_BURST = 5.0
SEED_BUCKET_PER = 5.0
# コマンドの返答は控えめに
REPLY_BURST = 3.0
REPLY_PER = 5.0
# followup は待たずに撃ち、429だけ個別に待って再送
FOLLOWUP_WAIT_MAX = 8
# メンバー取得の404を記憶する時間（秒）
ABSENT_TTL = 120

# 死んだレーンを再試行するまでの猶予（秒）
LANE_DEAD_TTL = 300
# 直送不可だったチャンネル／ギルドを記憶する時間（秒）
NATIVE_BLOCK_TTL = 300

# 🧺 弾倉（interaction token は15分有効なので少し短く取る）
STOCK_TTL = 13 * 60
SHOTS_PER_PRESS = 5
STOCK_MAX = 30
BOMB_CONCURRENCY = 60
BOMB_RETRY_MAX = 12

SEED_TTL = 14 * 60

DEFAULT_SEND_COUNT = 5
DEFAULT_POWER = "normal"
DEFAULT_INTERVAL = 0.0
DEFAULT_MENTION = "auto"
DEFAULT_AUTO = False

POWER_CHOICES = [
    app_commands.Choice(name="lite（本文のみ・最速）", value="lite"),
    app_commands.Choice(name="normal（GIF初弾）", value="normal"),
    app_commands.Choice(name="heavy（embed10連）", value="heavy"),
]
MENTION_CHOICES = [
    app_commands.Choice(name="自動判定", value="auto"),
    app_commands.Choice(name="つける", value="on"),
    app_commands.Choice(name="つけない", value="off"),
]

# ==============================
# 利用者別設定ストア
# ==============================
CFG_PATH = os.environ.get(
    "CFG_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
)
_CFG: dict[str, dict] = {}

def _blank_cfg() -> dict:
    return {
        "count": DEFAULT_SEND_COUNT,
        "power": DEFAULT_POWER,
        "interval": DEFAULT_INTERVAL,
        "mention": DEFAULT_MENTION,
        "auto": DEFAULT_AUTO,
        "tokens": [],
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
        base = _blank_cfg()
        if isinstance(c, dict):
            base.update({k: v for k, v in c.items() if k in base})
        _CFG[str(uid)] = base
    print(f"[cfg] 読込: {len(_CFG)}人分")

def save_cfg():
    try:
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_CFG, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CFG_PATH)
    except Exception as e:
        print(f"[cfg] 保存失敗: {type(e).__name__}: {e}")

def cfg(user_id) -> dict:
    key = str(user_id)
    c = _CFG.get(key)
    if c is None:
        c = _blank_cfg()
        _CFG[key] = c
    return c

def seed_from_env():
    if not _CFG:
        return
    tokens = [t.strip() for t in os.environ.get("BOT_TOKENS", "").split(",") if t.strip()]
    roles = [int(x) for x in os.environ.get("RAID_ROLE_IDS", "").split(",") if x.strip().isdigit()]
    if not tokens and not roles:
        return
    for c in _CFG.values():
        if tokens and not c["tokens"]:
            c["tokens"] = [{"token": t, "label": "env"} for t in tokens]
        if roles and not c["roles"]:
            c["roles"] = roles
    save_cfg()
    print("[cfg] env値をシードしました")

load_cfg()
seed_from_env()

# ==============================
# 外部モード用シード
# ==============================
SEED_PATH = os.environ.get(
    "SEED_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "seeds.json")
)
SEEDS: dict[int, list[dict]] = {}

def _seed_ok(s: dict) -> bool:
    return bool(s.get("token")) and s.get("channel_id") is not None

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
                item = {
                    "token": s["token"],
                    "webhook_id": s.get("webhook_id"),
                    "webhook_token": s.get("webhook_token"),
                    "channel_id": int(s["channel_id"]),
                    "channel_name": s.get("channel_name") or str(s["channel_id"]),
                    "user_id": int(s["user_id"]),
                    "expires": float(s["expires"]),
                    "used": int(s.get("used", 0)),
                    "msg_id": int(s["msg_id"]) if s.get("msg_id") else None,
                }
                if _seed_ok(item):
                    keep.append(item)
            except Exception:
                continue
        if keep:
            SEEDS[gid_i] = keep
    print(f"[seed] 読込: {sum(len(v) for v in SEEDS.values())}本（有効分のみ）")

def save_seeds():
    try:
        data = {}
        for gid, lst in SEEDS.items():
            rows = []
            for s in lst:
                rows.append({
                    "token": s["token"],
                    "webhook_id": s.get("webhook_id"),
                    "webhook_token": s.get("webhook_token"),
                    "channel_id": s["channel_id"],
                    "channel_name": s.get("channel_name"),
                    "user_id": s["user_id"],
                    "expires": s["expires"],
                    "used": int(s.get("used", 0)),
                    "msg_id": s.get("msg_id"),
                })
            data[str(gid)] = rows
        tmp = SEED_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SEED_PATH)
    except Exception as e:
        print(f"[seed] 保存失敗: {type(e).__name__}: {e}")

def _gc_seeds(guild_id: int, persist: bool = True):
    now = time.time()
    lst = SEEDS.get(guild_id)
    if not lst:
        return
    before = len(lst)
    lst[:] = [s for s in lst if s["expires"] > now]
    if len(lst) != before and persist:
        save_seeds()
    if not lst:
        SEEDS.pop(guild_id, None)

def user_seeds(guild_id: int, user_id: int) -> list[dict]:
    if guild_id is None:
        return []
    _gc_seeds(guild_id)
    return [s for s in (SEEDS.get(guild_id) or []) if s["user_id"] == user_id]

def seeds_of_channel(guild_id: int, user_id: int, channel_id: int) -> list[dict]:
    return [s for s in user_seeds(guild_id, user_id) if s["channel_id"] == channel_id]

def seed_remaining(seed: dict) -> int:
    return max(0, TOKEN_CAPACITY - int(seed.get("used", 0)))

def channel_capacity(guild_id: int, user_id: int, channel_id: int) -> int:
    return sum(seed_remaining(s) for s in seeds_of_channel(guild_id, user_id, channel_id))

def add_seed(gid: int, cid: int, uid: int, token: str, name: str,
             msg_id: Optional[int] = None) -> dict:
    seed = {
        "token": token,
        "webhook_id": None,
        "webhook_token": None,
        "channel_id": cid,
        "channel_name": name,
        "user_id": uid,
        "expires": time.time() + SEED_TTL,
        "used": 0,
        "msg_id": msg_id,
    }
    SEEDS.setdefault(gid, []).append(seed)
    save_seeds()
    return seed

load_seeds()

# ==============================
# 実行中カウンタ
# ==============================
ACTIVE: dict[int, int] = {}

def active_of(user_id: int) -> int:
    return ACTIVE.get(user_id, 0)

# ==============================
# 🧺 弾倉（/bomb 用・ユーザー×チャンネル単位。横断しない）
# ==============================
StockKey = tuple[int, Optional[int]]
STOCK: dict[StockKey, list[tuple[float, discord.Interaction]]] = {}

def _stock_key(user_id: int, channel_id: Optional[int]) -> StockKey:
    return (int(user_id), channel_id)

def stock_live(user_id: int, channel_id: Optional[int]) -> list[tuple[float, discord.Interaction]]:
    key = _stock_key(user_id, channel_id)
    now = time.monotonic()
    items = [(t, it) for (t, it) in STOCK.get(key, []) if now - t < STOCK_TTL]
    if items:
        STOCK[key] = items
    else:
        STOCK.pop(key, None)
    return items

def stock_put(user_id: int, channel_id: Optional[int],
              interaction: discord.Interaction, shots: int) -> int:
    key = _stock_key(user_id, channel_id)
    items = stock_live(user_id, channel_id)
    now = time.monotonic()
    for _ in range(max(1, int(shots))):
        items.append((now, interaction))
    STOCK[key] = items
    return len(items)

def stock_drop(user_id: int, channel_id: Optional[int]) -> int:
    key = _stock_key(user_id, channel_id)
    n = len(stock_live(user_id, channel_id))
    STOCK.pop(key, None)
    return n

def stock_prune():
    """TTL切れの弾倉を掃除する（コマンド実行時に軽く呼ぶ）。"""
    now = time.monotonic()
    for key, items in list(STOCK.items()):
        live = [(t, it) for (t, it) in items if now - t < STOCK_TTL]
        if live:
            STOCK[key] = live
        else:
            STOCK.pop(key, None)

# ==============================
# ✅ 直送不可の記憶（403の無駄打ち防止）
#  - 50001(Missing Access) は鯖ごと無効として扱う
# ==============================
_native_block: dict[int, float] = {}
_guild_native_block: dict[int, float] = {}

def _prune_blocks():
    now = time.monotonic()
    for cid, until in list(_native_block.items()):
        if until <= now:
            _native_block.pop(cid, None)
    for gid, until in list(_guild_native_block.items()):
        if until <= now:
            _guild_native_block.pop(gid, None)

def native_blocked(channel_id: Optional[int],
                   guild_id: Optional[int] = None) -> bool:
    _prune_blocks()
    if guild_id is not None and _guild_native_block.get(guild_id, 0.0) > time.monotonic():
        return True
    if channel_id is None:
        return False
    return _native_block.get(channel_id, 0.0) > time.monotonic()

def block_native(channel_id: Optional[int], guild=None, global_guild: bool = False):
    until = time.monotonic() + NATIVE_BLOCK_TTL
    if channel_id is not None:
        _native_block[channel_id] = until
    gid = getattr(guild, "id", None)
    if global_guild and gid is not None:
        _guild_native_block[gid] = until

def clear_native_block():
    _native_block.clear()
    _guild_native_block.clear()

# ==============================
# ✅ 送信バケット
# ==============================
class Bucket:
    def __init__(self, burst: float = BUCKET_BURST, per: float = BUCKET_PER):
        self.capacity = burst
        self.per = per
        self.tokens = burst
        self.updated = time.monotonic()
        self.lock = asyncio.Lock()

    async def acquire(self):
        while True:
            async with self.lock:
                now = time.monotonic()
                self.tokens = min(
                    self.capacity,
                    self.tokens + (now - self.updated) * (self.capacity / self.per),
                )
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait = (1.0 - self.tokens) * (self.per / self.capacity)
            await asyncio.sleep(wait)

_buckets: dict[tuple, Bucket] = {}

def bucket_for(key: tuple, burst: float = BUCKET_BURST,
               per: float = BUCKET_PER) -> Bucket:
    b = _buckets.get(key)
    if b is None:
        b = Bucket(burst, per)
        _buckets[key] = b
    return b

def gate_for_seed(seed: dict) -> Bucket:
    return bucket_for(("seedtok", seed["token"]), SEED_BUCKET_BURST, SEED_BUCKET_PER)

# ==============================
# ✅ インタラクション返信（429に強い）
# ==============================
async def safe_reply(interaction: discord.Interaction, text: str,
                     ephemeral: bool = True, tries: int = 6) -> bool:
    """defer済みでも未deferでも、必ず何かを返す。429は待って再試行。"""
    for i in range(tries):
        try:
            await bucket_for(("ireply",), REPLY_BURST, REPLY_PER).acquire()
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=ephemeral)
            else:
                await interaction.response.send_message(text, ephemeral=ephemeral)
            return True
        except discord.HTTPException as e:
            status = getattr(e, "status", 0)
            if status == 429:
                wait = float(getattr(e, "retry_after", None) or 1.5)
                await asyncio.sleep(wait + 0.25 * (i + 1))
                continue
            if status in (401, 403, 404):
                break
            await asyncio.sleep(0.4 * (i + 1))
        except Exception as e:
            print(f"[reply] {type(e).__name__}: {e}")
            break
    try:
        await interaction.edit_original_response(content=text)
        return True
    except Exception as e:
        print(f"[reply] 最終フォールバック失敗: {type(e).__name__}: {e}")
        return False

async def send_panel(interaction: discord.Interaction, text: str,
                     view: Optional[ui.View] = None, tries: int = 5) -> bool:
    """defer済み前提のパネル送信（viewが持てる・ephemeralを維持する）。"""
    for i in range(tries):
        try:
            await bucket_for(("ireply",), REPLY_BURST, REPLY_PER).acquire()
            if interaction.response.is_done():
                await interaction.edit_original_response(content=text, view=view)
            else:
                await interaction.response.send_message(
                    text, view=view, ephemeral=True
                )
            return True
        except discord.HTTPException as e:
            status = getattr(e, "status", 0)
            if status == 429:
                await asyncio.sleep(float(getattr(e, "retry_after", None) or 1.0) + 0.2)
                continue
            if status in (401, 403, 404):
                break
            await asyncio.sleep(0.3 * (i + 1))
        except Exception as e:
            print(f"[panel] {type(e).__name__}: {e}")
            break
    return False

# ==============================
# キープアライブ
# ==============================
class _KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is alive!")
    def log_message(self, format, *args):
        pass

def start_keep_alive():
    port = int(os.environ.get("BOT_PORT", 8099))
    server = HTTPServer(("0.0.0.0", port), _KeepAliveHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"キープアライブサーバー起動: ポート {port}")

# ==============================
# Bot設定
# ==============================
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree

# ==============================
# ✅ HTTP直送（Bot・バージョン差を吸収）
# ==============================
def _accepts(fn, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False

async def http_send(http, ch_id: int, content: str, file, allowed, embeds=None):
    """discord.py 2.4+（params 方式）と 2.3 以前（content 方式）の両対応。"""

    # --- 2.4+ : send_message(channel_id, *, params) ---
    if _accepts(http.send_message, "params"):
        kw = {"file": file} if file is not None else {}
        with discord.http.handle_message_parameters(
            content=content or "",
            allowed_mentions=allowed,
            embeds=embeds or [],
            **kw,
        ) as params:
            await http.send_message(ch_id, params=params)
        return

    # --- 2.3 以前 : send_message(channel_id, content, ...) ---
    kw = {}
    if _accepts(http.send_message, "allowed_mentions"):
        kw["allowed_mentions"] = allowed
    if embeds:
        if _accepts(http.send_message, "embeds"):
            kw["embeds"] = embeds
        elif _accepts(http.send_message, "embed"):
            kw["embed"] = embeds[0]

    if file is not None:
        if hasattr(http, "send_files"):
            await http.send_files(ch_id, files=[file], content=content, **kw)
            return
        if hasattr(http, "send_file"):
            try:
                file.fp.seek(0)
            except Exception:
                pass
            await http.send_file(ch_id, file.fp, filename=file.filename,
                                 content=content, **kw)
            return

    if _accepts(http.send_message, "content"):
        await http.send_message(ch_id, content=content, **kw)
    else:
        await http.send_message(ch_id, content, **kw)

# ==============================
# ✅ ユーザートークン直送
# ==============================
_session: Optional[aiohttp.ClientSession] = None

def http_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    return _session

async def _user_result(r) -> str:
    if r.status in (200, 201):
        return "ok"
    if r.status == 429:
        ra = 1.0
        try:
            d = await r.json()
            ra = float(d.get("retry_after", 1.0))
        except Exception:
            pass
        await asyncio.sleep(min(ra + 0.1, 10.0))
        return "retry"
    if r.status in (401, 403, 404):
        return "dead"
    try:
        body = (await r.text())[:200]
    except Exception:
        body = ""
    print(f"[user] HTTP {r.status} {body}")
    return "retry"

async def user_send(token: str, ch_id: int, content: str, file=None,
                    allowed=None, embeds=None) -> str:
    headers = {"Authorization": token, "User-Agent": USER_UA}
    url = f"{API_BASE}/channels/{ch_id}/messages"
    payload: dict = {"content": content}
    if embeds:
        payload["embeds"] = [e.to_dict() for e in embeds]
    if allowed:
        payload["allowed_mentions"] = allowed.to_dict()
    try:
        if file is not None:
            try:
                file.fp.seek(0)
            except Exception:
                pass
            form = aiohttp.FormData()
            form.add_field("payload_json", json.dumps(payload),
                           content_type="application/json")
            form.add_field("files[0]", file.fp, filename=file.filename,
                           content_type="image/gif")
            async with http_session().post(url, data=form, headers=headers) as r:
                return await _user_result(r)
        async with http_session().post(url, json=payload, headers=headers) as r:
            return await _user_result(r)
    except Exception as e:
        print(f"[user] {type(e).__name__}: {e}")
        return "retry"

async def user_me(token: str) -> Optional[dict]:
    """ユーザートークン検証（接頭辞なし）"""
    try:
        async with http_session().get(
            f"{API_BASE}/users/@me",
            headers={"Authorization": token, "User-Agent": USER_UA},
        ) as r:
            if r.status != 200:
                return None
            return await r.json()
    except Exception:
        return None

async def _bot_me(token: str) -> tuple[int, Optional[dict]]:
    """Botトークン検証（"Bot " 接頭辞つき）
    200=OK / 401,403=無効 / 429=混雑 / 0=通信失敗"""
    try:
        async with http_session().get(
            f"{API_BASE}/users/@me",
            headers={"Authorization": f"Bot {token}", "User-Agent": USER_UA},
        ) as r:
            if r.status != 200:
                return r.status, None
            return 200, await r.json()
    except Exception as e:
        print(f"[bot_me] {type(e).__name__}: {e}")
        return 0, None

class UserSender:
    def __init__(self, label: str, token: str):
        self.label = label
        self.token = token
        self.ok = True

USERPOOLS: dict[int, list[UserSender]] = {}

def get_usersenders(user_id: int) -> list[UserSender]:
    return USERPOOLS.get(user_id, [])

def alive_usersenders(user_id: int) -> list[UserSender]:
    return [s for s in USERPOOLS.get(user_id, []) if s.ok]

def load_userpool(user_id: int):
    lst = []
    for item in cfg(user_id)["usertokens"]:
        lst.append(UserSender(item.get("label") or "user", item["token"]))
    USERPOOLS[user_id] = lst

# ==============================
# トークンプール（Bot）
# ==============================
class Sender:
    def __init__(self, label: str, token: str = None, http=None):
        self.label = label
        self.token = token
        self.http = http
        self.user_id: Optional[int] = None
        # http を持っていても、ログインが通るまでは ready にしない
        self.ready = False
        # 401 等でトークン自体が死んだら False
        self.ok = True

    async def login(self):
        # discord.py の HTTPClient は __init__ に token を取らない（loop が必須の位置引数）。
        # トークンは static_login() で渡す。接頭辞 "Bot " は static_login 側が付ける。
        if self.http is None:
            self.http = discord.http.HTTPClient(asyncio.get_running_loop())
        try:
            me = await self.http.static_login(self.token)
            self.user_id = getattr(me, "id", None)
            self.ready = True
            print(f"[pool] {self.label} 参戦")
        except Exception as e:
            self.ready = False
            print(f"[pool] {self.label} ログイン失敗: {type(e).__name__}: {e}")

class TokenPool:
    def __init__(self):
        self.senders: list[Sender] = []
        self._i = 0
        self._lock = asyncio.Lock()
        # (レーン名, チャンネルID) -> 再試行可能になる時刻
        self._dead: dict[tuple[str, int], float] = {}

    def attach_main(self, http):
        main = Sender("main", http=http)
        main.ready = True
        self.senders.append(main)

    async def add(self, token: str, label: str):
        s = Sender(label, token=token)
        await s.login()
        if s.ready:
            self.senders.append(s)
        return s

    def is_dead(self, label: str, channel_id) -> bool:
        return self._dead.get((label, channel_id), 0.0) > time.monotonic()

    def candidates(self, channel_id) -> list[Sender]:
        now = time.monotonic()
        return [s for s in self.senders
                if s.ready and s.ok
                and self._dead.get((s.label, channel_id), 0.0) < now]

    def mark_dead(self, label: str, channel_id: int):
        self._dead[(label, channel_id)] = time.monotonic() + LANE_DEAD_TTL

    def clear_dead(self, channel_id: Optional[int] = None):
        if channel_id is None:
            self._dead.clear()
            return
        self._dead = {k: v for k, v in self._dead.items() if k[1] != channel_id}

    async def pick(self, channel_id=None):
        async with self._lock:
            ready = self.candidates(channel_id)
            if not ready:
                return None
            s = ready[self._i % len(ready)]
            self._i += 1
        return s

    async def send(self, channel_id, content, file, allowed, embeds=None):
        """送れるレーンが尽きるまで順に試す。全滅なら最後の例外を投げる。"""
        async with self._lock:
            alive = self.candidates(channel_id)
            if not alive:
                raise RuntimeError("sender exhausted")
            n = len(alive)
            ordered = [alive[(self._i + k) % n] for k in range(n)]
            self._i += 1

        last: Optional[Exception] = None
        for s in ordered:
            # 順番待ちの間に他の弾が同じレーンを潰していることがあるので再確認する
            if self.is_dead(s.label, channel_id):
                continue
            await bucket_for((s.label, channel_id)).acquire()
            if self.is_dead(s.label, channel_id):
                continue
            try:
                await http_send(s.http, channel_id, content, file, allowed, embeds)
                return s
            except (AttributeError, TypeError):
                # API不一致はレーン固有ではないので即座に上位へ
                raise
            except discord.HTTPException as e:
                status = getattr(e, "status", 0)
                code = getattr(e, "code", 0)
                last = e
                if status == 429:
                    await asyncio.sleep(float(getattr(e, "retry_after", None) or 0.5) + 0.05)
                    continue
                if status == 401 or code in (50001, 50007):
                    # トークン失効 / 鯖に居ない・アクセス不可 → どのchでも無駄
                    s.ok = False
                    print(f"[pool] {s.label} 失効/未参加 (HTTP {status or '?'}/{code or '?'}) → 全chから除外")
                else:
                    self.mark_dead(s.label, channel_id)
                    print(f"[pool] {s.label} 送信不可 (HTTP {status or '?'}/{code or '?'}) → {LANE_DEAD_TTL}秒回避")
        raise last or RuntimeError("sender exhausted")

POOLS: dict[int, TokenPool] = {}

def get_pool(user_id: int) -> TokenPool:
    p = POOLS.get(user_id)
    if p is None:
        p = TokenPool()
        p.attach_main(bot.http)
        POOLS[user_id] = p
    return p

async def rebuild_pool(user_id: int):
    old = POOLS.get(user_id)
    if old is not None:
        for s in old.senders:
            if s.http is not None and s.http is not bot.http:
                try:
                    await s.http.close()
                except Exception:
                    pass
    p = TokenPool()
    p.attach_main(bot.http)
    POOLS[user_id] = p
    for item in cfg(user_id)["tokens"]:
        await p.add(item["token"], item.get("label") or "sub")

def mask(token: str) -> str:
    if len(token) <= 12:
        return token[:4] + "…"
    return f"{token[:6]}…{token[-4:]}"

async def drop_sender(pool: TokenPool, token: str) -> bool:
    """プールから該当トークンの送信元を外し、HTTPクライアントを閉じる。"""
    for s in list(pool.senders):
        if s.token == token:
            pool.senders.remove(s)
            if s.http is not None and s.http is not bot.http:
                try:
                    await s.http.close()
                except Exception:
                    pass
            return True
    return False

# ==============================
# 残留webhookの掃除（送信には使わない）
# ==============================
async def cleanup_webhooks(guild):
    n = 0
    for ch in getattr(guild, "text_channels", []) or []:
        try:
            for wh in await ch.webhooks():
                if wh.name == "raid" and wh.token:
                    await wh.delete()
                    n += 1
        except Exception:
            continue
    return n

# ==============================
# 🧬 増殖ボタン（/seed 用）
# ==============================
def breed_view(owner_id: int, channel_id: int) -> ui.View:
    v = ui.View(timeout=None)
    v.add_item(ui.Button(
        label="+5通", emoji="🧬", style=discord.ButtonStyle.success,
        custom_id=f"breed:{owner_id}:{channel_id}",
    ))
    return v

async def edit_seed_message(gid: int, cid: int, uid: int, msg_id: int, content: str) -> bool:
    origin = None
    for s in (SEEDS.get(gid) or []):
        if (s["user_id"] == uid and s["channel_id"] == cid
                and s.get("msg_id") == msg_id):
            origin = s
            break
    if origin is None:
        return False
    try:
        wh = discord.Webhook.partial(bot.application_id, origin["token"], client=bot)
        await wh.edit_message(msg_id, content=content)
        return True
    except Exception as e:
        print(f"[繁殖] 元メッセージ更新失敗: {type(e).__name__}: {e}")
        return False

# ==============================
# ユーティリティ
# ==============================
def note(state, key: str, msg: str):
    if key in state.setdefault("said", set()):
        return
    state["said"].add(key)
    print(msg)

def cached_bot_member(guild):
    """キャッシュだけ見る（fetchしない＝待ちゼロ）。"""
    if guild is None:
        return None
    return guild.me

# メンバー取得に失敗した鯖（fetchの404を繰り返さない）
_absent_guilds: dict[int, float] = {}

async def get_bot_member(guild):
    if guild is None:
        return None
    if guild.me:
        return guild.me
    gid = getattr(guild, "id", None)
    if gid is not None and _absent_guilds.get(gid, 0.0) > time.monotonic():
        return None
    if bot.user:
        m = guild.get_member(bot.user.id)
        if m is not None:
            return m
        try:
            return await guild.fetch_member(bot.user.id)
        except Exception:
            if gid is not None:
                _absent_guilds[gid] = time.monotonic() + ABSENT_TTL
            return None
    return None

def _is_adminish(guild, subject) -> bool:
    if guild is None or subject is None:
        return False
    sid = getattr(subject, "id", None)
    if sid is not None and guild.owner_id == sid:
        return True
    gp = getattr(subject, "guild_permissions", None)
    return bool(gp and gp.administrator)

def channel_caps(channel, me, user=None) -> dict:
    """send/attach/embed の可否。embed を見るのは heavy の403対策。"""
    caps = {"send": False, "attach": False, "embed": False, "known": me is not None}
    subject = me
    if subject is None and isinstance(user, discord.Member):
        subject = user
    if subject is None or channel is None:
        return {"send": True, "attach": True, "embed": True, "known": False}
    guild = getattr(channel, "guild", None)
    if _is_adminish(guild, subject):
        return {"send": True, "attach": True, "embed": True, "known": me is not None}
    try:
        p = channel.permissions_for(subject)
        caps["send"] = bool(p.send_messages)
        caps["attach"] = bool(p.attach_files)
        caps["embed"] = bool(p.embed_links)
    except Exception:
        return {"send": True, "attach": True, "embed": True, "known": me is not None}
    return caps

def native_ok(caps: dict, power: str) -> bool:
    """その火力で直送して403にならないか（添付・埋め込み権限まで見る）。"""
    if not caps.get("send"):
        return False
    if power != "lite" and not caps.get("attach"):
        return False
    if power == "heavy" and not caps.get("embed"):
        return False
    return True

def _passes_ignore(user_id: int, ch) -> bool:
    pats = cfg(user_id)["ignore"]
    if not pats:
        return True
    name = getattr(ch, "name", "").lower()
    return not any(name.startswith(p.lower()) for p in pats)

async def get_sendable_text_channels(guild, me, user=None, user_id: int = 0):
    if guild is None:
        return []
    subject = me if me is not None else (user if isinstance(user, discord.Member) else None)
    if subject is None:
        return []
    chans = list(guild.text_channels)
    if not chans:
        try:
            chans = [c for c in await guild.fetch_channels()
                     if isinstance(c, discord.TextChannel)]
        except Exception as e:
            print(f"[ch取得] 失敗: {type(e).__name__}: {e}")
            chans = []
    out = []
    for ch in chans:
        if not _passes_ignore(user_id, ch):
            continue
        try:
            p = ch.permissions_for(subject)
        except Exception:
            continue
        if _is_adminish(guild, subject) or (p.view_channel and p.send_messages):
            out.append(ch)
    return out

async def _resolve_mention_channel(interaction):
    ch = interaction.channel
    if ch is not None and hasattr(ch, "permissions_for"):
        return ch
    guild = interaction.guild
    cid = getattr(interaction, "channel_id", None)
    if guild is None or cid is None:
        return ch
    ch = guild.get_channel(cid) or guild.get_thread(cid)
    if ch is None:
        try:
            ch = await guild.fetch_channel(cid)
        except Exception:
            return None
    return ch

async def _resolve_member(guild, user):
    if isinstance(user, discord.Member):
        return user
    uid = getattr(user, "id", None)
    if guild is None or uid is None:
        return None
    m = guild.get_member(uid)
    if m is not None:
        return m
    try:
        return await guild.fetch_member(uid)
    except Exception:
        return None

def _perm_true(perms) -> Optional[bool]:
    if perms is None:
        return None
    try:
        if perms.value == 0:
            return None
        return bool(perms.administrator or perms.mention_everyone)
    except Exception:
        return None

def _mention_verdict(channel, subject) -> Optional[bool]:
    if channel is None or subject is None:
        return None
    guild = getattr(channel, "guild", None)
    if guild is None:
        return None
    if _is_adminish(guild, subject):
        return True
    try:
        p = channel.permissions_for(subject)
    except Exception as e:
        print(f"[権限判定] 計算失敗: {type(e).__name__}: {e}")
        return None
    return bool(p.administrator or p.mention_everyone)

def _guild_verdict(guild, subject) -> Optional[bool]:
    if guild is None or not isinstance(subject, discord.Member):
        return None
    if _is_adminish(guild, subject):
        return True
    try:
        p = guild.permissions_for(subject)
    except Exception:
        return None
    return bool(p.administrator or p.mention_everyone)

def judge_mention_for(channel, subject, payload=None) -> Optional[bool]:
    guild = getattr(channel, "guild", None)
    results: list[Optional[bool]] = [_perm_true(payload)]
    if channel is not None and subject is not None:
        results.append(_mention_verdict(channel, subject))
        if isinstance(channel, discord.Thread) and channel.parent is not None:
            results.append(_mention_verdict(channel.parent, subject))
        results.append(_guild_verdict(guild, subject))
    if any(r is True for r in results):
        return True
    if all(r is False for r in results):
        return False
    return None

def decide_mention(user_ok: Optional[bool], bot_ok: Optional[bool]) -> bool:
    if user_ok is True:
        return True
    if bot_ok is True:
        return True
    if bot_ok is False:
        return False
    return True

async def resolve_mention(interaction, mode: str) -> tuple[bool, str]:
    if mode == "on":
        return True, "✅ 手動指定: つける"
    if mode == "off":
        return False, "❌ 手動指定: つけない"

    guild = interaction.guild
    if guild is None:
        return True, "✅ 外部モード: つける（/seteveryone off で切替）"

    channel = await _resolve_mention_channel(interaction)
    if channel is None:
        return True, "✅ チャンネル不明→つける"

    # ここは fetch しない（Memberはキャッシュ済み、Botは guild.me だけ見る）
    user = await _resolve_member(guild, interaction.user)
    user_ok = judge_mention_for(channel, user, getattr(interaction, "permissions", None))

    me = cached_bot_member(guild)
    bot_ok = judge_mention_for(channel, me, getattr(interaction, "app_permissions", None))

    print(
        f"[権限判定] ch={getattr(channel, 'id', None)} user={getattr(user, 'id', None)} "
        f"user_ok={user_ok} bot_ok={bot_ok} "
        f"payload={getattr(getattr(interaction, 'permissions', None), 'value', None)}"
    )

    ok = decide_mention(user_ok, bot_ok)
    if not ok:
        if user_ok is False:
            return False, "❌ 自動判定: 実行者・Botとも権限なし（/seteveryone つける で強制可）"
        return False, "❌ 自動判定: Botに権限なし（/seteveryone つける で強制可）"
    if user_ok is True and bot_ok is False:
        return True, "⚠️ 実行者OK / Bot権限なし（pingは飛ばないかも）"
    if user_ok is True:
        return True, "✅ 自動判定: 実行者に権限あり"
    if bot_ok is True:
        return True, "✅ 自動判定: Botに権限あり"
    return True, "✅ 自動判定: 不明→つける"

def build_advertisement_text(guild) -> str:
    lines = [
        RAID_HEADER,
        "",
        f"# **🎉 {DEFAULT_SERVER_NAME} に参加しよう！**",
        f"# **{DEFAULT_DESCRIPTION}**",
        f"# **🔗 招待リンク: {DEFAULT_INVITE_LINK}**",
    ]
    if guild and guild.member_count:
        lines.append(f"# **👥 現在のメンバー数: {guild.member_count}人**")
    return "\n".join(lines)

def build_body(guild, mention: bool, roles: list[int]) -> str:
    head = ""
    if mention:
        head = "@everyone\n"
    if roles:
        head += f"<@&{random.choice(roles)}>\n"
    body = build_advertisement_text(guild)
    return head + body + "\n\u200b\n" + body

def build_embeds(guild) -> list[discord.Embed]:
    out = []
    for i in range(10):
        em = discord.Embed(
            title="🎉 トイ神の集い" if i == 0 else None,
            description=DEFAULT_DESCRIPTION,
            color=0xDC1E1E if i % 2 == 0 else 0x1E3CC8,
        )
        em.add_field(name="🔗 招待", value=DEFAULT_INVITE_LINK, inline=False)
        em.set_footer(text=f"raid by TOISHIN {i + 1}/10")
        out.append(em)
    return out

ROUTE_ORDER = ["native", "followup"]

def _demote(state: dict, target: str):
    """経路を後退させる（前進はしない）。"""
    cur = state.get("route", "followup")
    try:
        if ROUTE_ORDER.index(target) > ROUTE_ORDER.index(cur):
            state["route"] = target
    except ValueError:
        state["route"] = target

def new_state(native: bool, attach: bool, power: str, allow_followup: bool = True,
              interval: float = 0.0) -> dict:
    return {
        "native": native,
        "route": "native" if native else "followup",
        "attach": attach and power != "lite",
        "attach_used": False,
        "allow_followup": allow_followup,
        "power": power,
        "interval": interval,
        "said": set(),
    }

def take_file(state, force: bool = False):
    if GIF_BYTES is None or not state.get("attach", False):
        return None
    if state.get("attach_used") and not force:
        return None
    state["attach_used"] = True
    return discord.File(io.BytesIO(GIF_BYTES), filename="toykami.gif")

# ==============================
# ✅ 1通配信（直送 → followup）
# ==============================
async def deliver(content, mention, channel, followup, state, roles, embeds=None) -> bool:
    am = discord.AllowedMentions(everyone=mention, roles=bool(roles), users=False)
    ch_id = getattr(channel, "id", None)
    pool = state.get("pool")
    route = state.get("route", "followup")

    # 1) 直送レーン（NATIVE_ENABLED のときだけ）
    if route == "native":
        if ch_id is None or pool is None:
            _demote(state, "followup")
        else:
            file = take_file(state)
            try:
                await pool.send(ch_id, content, file, am, embeds)
                return True
            except discord.Forbidden as e:
                code = getattr(e, "code", 0)
                state["native"] = False
                block_native(ch_id, getattr(channel, "guild", None),
                             global_guild=(code == 50001))
                _demote(state, "followup")
                note(state, "no-native",
                     f"[送信] ⚠️ 直送403 (code={code or '?'}) → followup")
            except RuntimeError:
                state["native"] = False
                _demote(state, "followup")
                note(state, "no-lane", "[送信] ⚠️ 使えるレーンなし → followup")
            except (AttributeError, TypeError) as e:
                state["native"] = False
                _demote(state, "followup")
                note(state, "bad-native",
                     f"[送信] ⚠️ 直送API不一致 → followup: {type(e).__name__}: {e}")
            except discord.HTTPException as e:
                st = getattr(e, "status", 0)
                if st == 403:
                    state["native"] = False
                    block_native(ch_id, getattr(channel, "guild", None))
                    _demote(state, "followup")
                    note(state, "no-native", "[送信] ⚠️ 直送403 → followup")
                else:
                    note(state, f"http:{st or '?'}", f"[送信] ⚠️ HTTP {st or '?'}")
                    return False
            except Exception as e:
                note(state, f"ex:{type(e).__name__}", f"[送信] ⚠️ {type(e).__name__}: {e}")
                return False
        route = state.get("route", "followup")

    # 2) followup（待たずに撃つ。429だけ個別に待って再送）
    if route == "followup" and followup is not None and state.get("allow_followup", True):
        for attempt in range(FOLLOWUP_WAIT_MAX):
            try:
                kw = {"content": content, "embeds": embeds or [], "allowed_mentions": am}
                file = take_file(state, force=True)
                if file is not None:
                    kw["file"] = file
                await followup.send(**kw)
                return True
            except discord.Forbidden:
                state["allow_followup"] = False
                note(state, "no-followup", "[送信] ❌ followupも拒否")
                break
            except discord.HTTPException as e:
                st = getattr(e, "status", 0)
                if st == 429:
                    await asyncio.sleep(float(getattr(e, "retry_after", None) or 0.8) + 0.05)
                    continue
                if st in (401, 404):
                    state["allow_followup"] = False
                    note(state, f"fuhttp:{st}", f"[送信] ❌ followup HTTP {st}")
                    break
                note(state, f"fuhttp:{st or '?'}", f"[送信] ⚠️ followup HTTP {st or '?'}")
                return False
            except Exception as e:
                note(state, f"fu:{type(e).__name__}", f"[送信] ❌ {type(e).__name__}: {e}")
                break

    return False

# ==============================
# ✅ バースト送信（/spam・偵察なし・最初から全弾並列）
# ==============================
async def run_spam(channel, followup, guild, count, mention, state, roles):
    body = build_body(guild, mention, roles)
    embeds = build_embeds(guild) if state.get("power") == "heavy" else None
    interval = state.get("interval", 0.0)

    ok = 0
    fail = 0

    async def one(i: int):
        nonlocal ok, fail
        if interval > 0:
            await asyncio.sleep(interval * i + random.random() * 0.03)
        for attempt in range(RETRY_MAX):
            try:
                if await deliver(body, mention, channel, followup, state, roles, embeds):
                    ok += 1
                    return
            except discord.HTTPException as e:
                if getattr(e, "status", 0) == 429:
                    ra = getattr(e, "retry_after", None) or 0.5
                    await asyncio.sleep(float(ra) + 0.05)
                    continue
                print(f"[送信] HTTP {getattr(e, 'status', '?')}: {e}")
            except Exception as e:
                print(f"[送信] {type(e).__name__}: {e}")
            await asyncio.sleep(0.15 * (attempt + 1))
        fail += 1
        note(state, "task-fail", "[送信] ❌ 全候補失敗のメッセージあり")

    await asyncio.gather(*(one(i) for i in range(count)))
    print(f"[送信完了] 成功={ok} 失敗={fail} 経路={state.get('route')}")
    return ok, fail

# ==============================
# ✅ 弾倉の一斉発射（/bomb・外部モード専用・分岐ゼロ）
# ==============================
async def fire_stock(items, guild, mention, roles) -> tuple[int, int]:
    """followup 直撃のみ。embed/GIFなし・wait=False の最小ペイロードで撃つ。"""
    body = build_body(guild, mention, roles)
    am = discord.AllowedMentions(everyone=mention, roles=False, users=False)
    sem = asyncio.Semaphore(BOMB_CONCURRENCY)

    ok = 0
    fail = 0

    async def shot(it: discord.Interaction):
        nonlocal ok, fail
        wh = it.followup
        async with sem:
            for attempt in range(BOMB_RETRY_MAX):
                try:
                    await wh.send(content=body, allowed_mentions=am, wait=False)
                    ok += 1
                    return
                except discord.HTTPException as e:
                    st = getattr(e, "status", 0)
                    if st == 429:
                        await asyncio.sleep(float(getattr(e, "retry_after", None) or 0.6) + 0.05)
                        continue
                    if st in (401, 404):
                        fail += 1
                        return
                    print(f"[爆撃] HTTP {st}")
                except Exception as e:
                    print(f"[爆撃] {type(e).__name__}: {e}")
                await asyncio.sleep(0.15 * (attempt + 1))
            fail += 1

    await asyncio.gather(*(shot(it) for it in items))
    print(f"[爆撃完了] 成功={ok} 失敗={fail}")
    return ok, fail

# ==============================
# ✅ ユーザートークン送信
# ==============================
async def run_user(senders: list[UserSender], channel, guild, count, mention,
                   state, roles):
    body = build_body(guild, mention, roles)
    embeds = build_embeds(guild) if state.get("power") == "heavy" else None
    am = discord.AllowedMentions(everyone=mention, roles=bool(roles), users=False)
    ch_id = getattr(channel, "id", None)
    interval = state.get("interval", 0.0)

    ok = 0
    fail = 0
    idx = 0
    lock = asyncio.Lock()

    async def one(i: int):
        nonlocal ok, fail, idx
        if interval > 0:
            await asyncio.sleep(interval * i + random.random() * 0.03)
        file = take_file(state)
        for attempt in range(RETRY_MAX):
            async with lock:
                alive = [s for s in senders if s.ok]
                if not alive:
                    fail += 1
                    return
                s = alive[idx % len(alive)]
                idx += 1
            if ch_id is None:
                fail += 1
                return
            await bucket_for((f"u:{s.label}", ch_id),
                             USER_BUCKET_BURST, USER_BUCKET_PER).acquire()
            if file is not None:
                try:
                    file.fp.seek(0)
                except Exception:
                    pass
            r = await user_send(s.token, ch_id, body, file, am, embeds)
            if r == "ok":
                ok += 1
                return
            if r == "dead":
                s.ok = False
                note(state, f"user-dead:{s.label}",
                     f"[user] ⚠️ {s.label} が使えません → 他へ切替")
                continue
            await asyncio.sleep(0.4 * (attempt + 1))
        fail += 1

    await asyncio.gather(*(one(i) for i in range(count)))
    print(f"[user送信完了] 成功={ok} 失敗={fail}")
    return ok, fail

# ==============================
# ✅ シード送信（インタラクショントークン直・枯渇で次へ・直送フォールバック）
# ==============================
def _seed_webhook(seed: dict):
    """seedのインタラクショントークンを webhook として使う（create_webhook不要）"""
    return discord.Webhook.partial(bot.application_id, seed["token"], client=bot)

async def _send_via_seed(seed, body, embeds, am, file, channel) -> str:
    kw = {"content": body, "embeds": embeds or [], "allowed_mentions": am, "wait": False}
    if file is not None:
        kw["file"] = file

    gate = gate_for_seed(seed)
    wh = _seed_webhook(seed)
    try:
        await gate.acquire()
        await wh.send(**kw)
        seed["used"] = int(seed.get("used", 0)) + 1
        return "ok"
    except discord.Forbidden:
        return "dead"
    except discord.HTTPException as e:
        if getattr(e, "code", 0) == 40094:
            return "exhausted"
        if getattr(e, "status", 0) == 429:
            await asyncio.sleep(float(getattr(e, "retry_after", None) or 0.7) + 0.05)
            return "retry"
        return "retry"
    except Exception as e:
        print(f"[シード] {type(e).__name__}: {e}")
        return "retry"

async def run_spam_seed(seeds: list[dict], channel, guild, count, mention, state, roles, pool):
    body = build_body(guild, mention, roles)
    embeds = build_embeds(guild) if state.get("power") == "heavy" else None
    am = discord.AllowedMentions(everyone=mention, roles=bool(roles), users=False)
    interval = state.get("interval", 0.0)
    ch_id = getattr(channel, "id", None)
    gid = getattr(guild, "id", None)
    can_fb = (NATIVE_ENABLED and channel is not None and pool is not None
              and not native_blocked(ch_id, gid) and bool(pool.candidates(ch_id)))

    lock = asyncio.Lock()
    ok = 0
    fail = 0
    dead = None

    async def next_seed():
        async with lock:
            for s in seeds:
                if seed_remaining(s) > 0:
                    return s
            return None

    async def one(i: int):
        nonlocal ok, fail, dead
        if interval > 0:
            await asyncio.sleep(interval * i + random.random() * 0.03)
        if dead == "forbidden":
            fail += 1
            return

        file = take_file(state)
        for attempt in range(RETRY_MAX):
            seed = await next_seed()
            if seed is None:
                dead = "exhausted"
                break
            if file is not None:
                try:
                    file.fp.seek(0)
                except Exception:
                    pass
            r = await _send_via_seed(seed, body, embeds, am, file, channel)
            if r == "ok":
                ok += 1
                return
            if r == "exhausted":
                seed["used"] = TOKEN_CAPACITY
                save_seeds()
                continue
            if r == "dead":
                dead = "forbidden"
                break
            await asyncio.sleep(0.15 * (attempt + 1))

        if dead != "forbidden" and can_fb:
            try:
                await pool.send(ch_id, body, file, am, embeds)
                ok += 1
                return
            except Exception as e:
                print(f"[シード] 直送も失敗 {type(e).__name__}: {e}")
        if dead is None:
            dead = "failed"
        fail += 1

    await asyncio.gather(*(one(i) for i in range(count)))
    return ok, fail, dead

# ==============================
# 🧬 増殖ハンドラ（/seed のボタン）
# ==============================
@bot.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type is not discord.InteractionType.component:
        return
    custom_id = (interaction.data or {}).get("custom_id") or ""
    if not custom_id.startswith("breed:"):
        return

    try:
        _, uid_s, cid_s = custom_id.split(":")
        owner = int(uid_s)
        cid = int(cid_s)
    except Exception:
        return

    if interaction.user.id != owner:
        try:
            await interaction.response.send_message(
                "## ❌ **このボタンは実行者専用です。**", ephemeral=True
            )
        except Exception:
            pass
        return

    gid = interaction.guild_id
    if gid is None:
        return

    try:
        await interaction.response.defer(ephemeral=True)
    except Exception as e:
        print(f"[繁殖] defer失敗: {type(e).__name__}: {e}")
        return

    _gc_seeds(gid)
    mine = [s for s in (SEEDS.get(gid) or [])
            if s["user_id"] == owner and s["channel_id"] == cid]

    if len(mine) >= MAX_SEEDS_PER_CHANNEL:
        await safe_reply(
            interaction,
            f"## ⚠️ **上限 {MAX_SEEDS_PER_CHANNEL}本に達しました。**\n"
            f"-# `/seedclear` で解除できます。",
        )
        return

    msg_id = getattr(interaction.message, "id", None)
    origin = next((s for s in mine if msg_id and s.get("msg_id") == msg_id), None)

    name = getattr(interaction.channel, "name", None) or (mine[0]["channel_name"] if mine else str(cid))
    add_seed(gid, cid, owner, interaction.token, name,
             msg_id=origin.get("msg_id") if origin else None)

    total = sum(seed_remaining(s) for s in
                [s for s in (SEEDS.get(gid) or [])
                 if s["user_id"] == owner and s["channel_id"] == cid])
    cap_txt = f"{total}通"

    if origin is not None and msg_id:
        await edit_seed_message(
            gid, cid, owner, msg_id,
            f"## 🧬 **繁殖中 {len(mine) + 1}本**\n"
            f"このチャンネルの残り送信可能数: **{cap_txt}**\n"
            f"🧬 を押すたびに **+{TOKEN_CAPACITY}通** 増えます（連打可）\n"
            f"-# 残り {int(SEED_TTL / 60)} 分有効。増やしたら `/spamall` を実行。"
        )

    await safe_reply(interaction, f"🧬 **+{TOKEN_CAPACITY}通** → 残り **{cap_txt}**")

# ==============================
# View（/spam・/spamall）
# ==============================
class SpamView(ui.View):
    def __init__(self, mention: bool, reason: str, count: int, owner_id: int):
        super().__init__(timeout=None)
        self.mention = mention
        self.reason = reason
        self.count = count
        self.owner_id = owner_id

    @ui.button(label="開始", style=discord.ButtonStyle.danger, emoji="📢")
    async def start_handler(self, interaction: discord.Interaction, btn: ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "## ❌ **このボタンは実行者専用です。**", ephemeral=True
            )
            return

        # 何より先にACK（3秒を超えると 404 Unknown interaction になる）
        try:
            await interaction.response.defer(ephemeral=False)
        except Exception as e:
            print(f"[ボタン] defer失敗: {type(e).__name__}: {e}")
            return

        guild = interaction.guild
        channel = await _resolve_mention_channel(interaction) if guild else interaction.channel
        count = self.count
        c = cfg(self.owner_id)
        power = c["power"]
        roles = c["roles"]

        me = cached_bot_member(guild)
        caps = channel_caps(channel, me, interaction.user) if guild else {"send": True, "attach": True, "embed": True, "known": False}

        pool = get_pool(self.owner_id)
        cid = getattr(channel, "id", None)
        gid = getattr(guild, "id", None)
        native = (NATIVE_ENABLED and me is not None and native_ok(caps, power)
                  and not native_blocked(cid, gid))
        state = new_state(native, caps["attach"], power,
                          allow_followup=True, interval=c["interval"])
        state["pool"] = pool

        senders = alive_usersenders(self.owner_id)
        use_auto = bool(c["auto"]) and bool(senders)

        if use_auto:
            print(f"[開始] 回数={count} 経路=user{len(senders)} 火力={power}")
            try:
                await run_user(senders, channel, guild, count, self.mention, state, roles)
            except Exception as e:
                print(f"[ボタン] 送信例外: {type(e).__name__}: {e}")
                traceback.print_exc()
            return

        lanes = len(pool.candidates(cid)) if native else 0
        route = f"直送{lanes}レーン" if lanes else "followup"
        print(f"[開始] 回数={count} 経路={route} 火力={power} "
              f"native有効={NATIVE_ENABLED} me={me is not None}")
        try:
            await run_spam(channel, interaction.followup, guild, count,
                           self.mention, state, roles)
        except Exception as e:
            print(f"[ボタン] 送信例外: {type(e).__name__}: {e}")
            traceback.print_exc()

# ==============================
# View（/bomb・外部モード専用・チャンネル別の弾倉）
# ==============================
class BombView(ui.View):
    def __init__(self, mention: bool, owner_id: int, channel_id: Optional[int]):
        super().__init__(timeout=None)
        self.mention = mention
        self.owner_id = owner_id
        self.channel_id = channel_id

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "## ❌ **このパネルは実行者専用です。**", ephemeral=True
            )
            return False
        return True

    @ui.button(label="+5発 貯める", style=discord.ButtonStyle.secondary, emoji="🧺")
    async def stock_handler(self, interaction: discord.Interaction, btn: ui.Button):
        if not await self._guard(interaction):
            return
        # 後で発射するので非ephemeralでdefer（フォローアップが公開になる）
        try:
            await interaction.response.defer(ephemeral=False)
        except Exception as e:
            print(f"[弾倉] defer失敗: {type(e).__name__}: {e}")
            return

        cid = interaction.channel_id
        have = len(stock_live(interaction.user.id, cid))
        if have + SHOTS_PER_PRESS > STOCK_MAX:
            await safe_reply(
                interaction,
                f"## ⚠️ **このチャンネルの弾倉が満杯です（{have}/{STOCK_MAX}発）**\n"
                f"-# 🚀 で撃ってください。",
            )
            return

        n = stock_put(interaction.user.id, cid, interaction, SHOTS_PER_PRESS)
        print(f"[弾倉] ch={cid} {n}発")
        await safe_reply(
            interaction,
            f"🧺 **+{SHOTS_PER_PRESS}発 → {n}発**\n"
            f"-# 残り {int(STOCK_TTL / 60)} 分有効。このチャンネル専用の弾倉です。",
        )

    @ui.button(label="爆撃", style=discord.ButtonStyle.danger, emoji="🚀")
    async def bomb_handler(self, interaction: discord.Interaction, btn: ui.Button):
        if not await self._guard(interaction):
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception as e:
            print(f"[爆撃] defer失敗: {type(e).__name__}: {e}")
            return

        cid = interaction.channel_id
        items = [it for _, it in stock_live(interaction.user.id, cid)]
        if not items:
            await safe_reply(
                interaction,
                "## ℹ️ **このチャンネルの弾倉は空です。**\n🧺 を押して貯めてください。",
            )
            return
        stock_drop(interaction.user.id, cid)

        c = cfg(self.owner_id)
        roles = c["roles"]
        guild = interaction.guild

        print(f"[爆撃] ch={cid} {len(items)}発")
        try:
            ok, fail = await fire_stock(items, guild, self.mention, roles)
        except Exception as e:
            print(f"[爆撃] 例外: {type(e).__name__}: {e}")
            traceback.print_exc()
            ok, fail = 0, len(items)
        await safe_reply(interaction, f"# 🚀 **{len(items)}発 撃ちました**\n✅ {ok} / ❌ {fail}")

    @ui.button(label="破棄", style=discord.ButtonStyle.secondary, emoji="🗑")
    async def clear_handler(self, interaction: discord.Interaction, btn: ui.Button):
        if not await self._guard(interaction):
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            return
        n = stock_drop(interaction.user.id, interaction.channel_id)
        await safe_reply(interaction, f"🗑 **このチャンネルの {n}発 を破棄しました**")

class SpamAllView(ui.View):
    def __init__(self, mention: bool, reason: str, count: int, owner_id: int,
                 waves: int = 1, full: bool = True):
        super().__init__(timeout=None)
        self.mention = mention
        self.reason = reason
        self.count = count
        self.owner_id = owner_id
        self.waves = max(1, waves)
        self.full = full

    @ui.button(label="全チャンネルに送信", style=discord.ButtonStyle.danger, emoji="💥")
    async def all_handler(self, interaction: discord.Interaction, btn: ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "## ❌ **このボタンは実行者専用です。**", ephemeral=True
            )
            return

        if interaction.guild_id is None:
            await interaction.response.send_message(
                "## ❌ **サーバー内で実行してください。**", ephemeral=True
            )
            return

        try:
            await interaction.response.defer(ephemeral=True)
        except Exception as e:
            print(f"[spamall] defer失敗: {type(e).__name__}: {e}")
            return

        ACTIVE[self.owner_id] = active_of(self.owner_id) + 1
        try:
            await self._run(interaction)
        except Exception as e:
            print(f"[spamall] 例外: {type(e).__name__}: {e}")
            traceback.print_exc()
        finally:
            ACTIVE[self.owner_id] = max(0, active_of(self.owner_id) - 1)

    async def _run(self, interaction: discord.Interaction):
        gid = interaction.guild_id
        guild = interaction.guild
        c = cfg(self.owner_id)
        power = c["power"]
        roles = c["roles"]
        pool = get_pool(self.owner_id)
        me = cached_bot_member(guild)
        user = await _resolve_member(guild, interaction.user) if guild else None

        senders = alive_usersenders(self.owner_id)
        use_auto = bool(c["auto"]) and bool(senders)

        seeds_all = user_seeds(gid, self.owner_id)
        now = time.time()
        seeds = [s for s in seeds_all if s["expires"] > now]
        expired = [s for s in seeds_all if s["expires"] <= now]

        by_ch: dict[int, list[dict]] = {}
        names: dict[int, str] = {}
        for s in seeds:
            by_ch.setdefault(s["channel_id"], []).append(s)
            names[s["channel_id"]] = s["channel_name"]

        # 対象決定
        targets: dict[int, str] = {}
        if use_auto:
            if by_ch:
                targets = {cid: names[cid] for cid in by_ch}
            else:
                chans = await get_sendable_text_channels(guild, me, user, self.owner_id)
                targets = {ch.id: getattr(ch, "name", str(ch.id)) for ch in chans}
            if not targets:
                await safe_reply(
                    interaction,
                    "## ❌ **送信できるチャンネルがありません。**\n"
                    "`/setignore` を確認するか、`/seed` で対象を絞ってください。",
                )
                return
        else:
            if not seeds:
                msg = (
                    "## ❌ **設置がありません。**\n"
                    "自動モードでなければ `/seed` が必要です（🧬で増やせます）。\n"
                    "-# `/setauto on` にすると seed 不要で全chに撃てます。"
                )
                if expired:
                    msg += f"\n⚠️ 期限切れ {len(expired)}本。`/seed` をやり直してください。"
                await safe_reply(interaction, msg)
                return
            targets = {cid: names[cid] for cid in by_ch}

        total_cap = sum(channel_capacity(gid, self.owner_id, cid) for cid in by_ch)

        print(f"[spamall] 開始 ch={len(targets)} 希望={self.count}周={self.waves} "
              f"火力={power} 経路={'user'+str(len(senders)) if use_auto else 'seed'} "
              f"総容量={total_cap} full={self.full} 期限切れ={len(expired)} "
              f"同時={active_of(self.owner_id)}")

        ok_total = 0
        fail_total = 0
        results: list[str] = []

        async def worker(cid: int, ch_name: str):
            nonlocal ok_total, fail_total
            ch = None
            try:
                ch = guild.get_channel(cid) if guild else None
            except Exception:
                ch = None
            caps = channel_caps(ch, me, user) if ch is not None else {"send": True, "attach": True, "embed": True, "known": False}
            native = (NATIVE_ENABLED and me is not None and native_ok(caps, power)
                      and not native_blocked(cid, gid))
            state = new_state(native, caps["attach"], power,
                              allow_followup=False, interval=c["interval"])
            state["pool"] = pool
            ok_sum = fail_sum = 0
            reason = None

            if use_auto:
                for _ in range(self.waves):
                    if not alive_usersenders(self.owner_id):
                        reason = "user枯渇"
                        break
                    ok, fail = await run_user(
                        senders, ch, guild, self.count, self.mention, state, roles
                    )
                    ok_sum += ok
                    fail_sum += fail
                    if ok == 0 and fail > 0:
                        reason = "失敗"
                        break
            else:
                ch_seeds = by_ch[cid]
                for _ in range(self.waves):
                    cap = sum(seed_remaining(s) for s in ch_seeds)
                    if cap <= 0:
                        reason = "枯渇"
                        break
                    n = cap if self.full else min(self.count, cap)
                    ok, fail, reason = await run_spam_seed(
                        ch_seeds, ch, guild, n, self.mention, state, roles, pool
                    )
                    ok_sum += ok
                    fail_sum += fail
                    if reason in ("forbidden", "exhausted", "failed"):
                        if reason == "exhausted":
                            reason = "枯渇"
                        break

            ok_total += ok_sum
            fail_total += fail_sum
            tail = f" ({reason})" if reason else ""
            results.append(f"・#{ch_name}: {ok_sum}ok/{fail_sum}ng{tail}")

        for s in expired:
            results.append(f"・#{s['channel_name']}: 期限切れ")

        await asyncio.gather(*(worker(cid, nm) for cid, nm in targets.items()))

        print(f"[spamall] 完了 ch={len(targets)} 成功={ok_total} 失敗={fail_total} "
              f"期限切れ={len(expired)}")
        for line in results:
            print(line)

# ==============================
# 共通エラーハンドラ（「考え中」で固まらせない）
# ==============================
@tree.error
async def on_tree_error(interaction: discord.Interaction, error: Exception):
    orig = getattr(error, "original", error)
    print(f"[cmd] {getattr(interaction.command, 'name', '?')} でエラー: "
          f"{type(orig).__name__}: {orig}")
    print("".join(traceback.format_exception(type(orig), orig, orig.__traceback__)))
    await safe_reply(
        interaction,
        f"# ❌ **エラー**\n`{type(orig).__name__}: {orig}`\n"
        f"-# もう一度実行してください。",
    )

# ==============================
# /spam
# ==============================
@tree.command(name="spam", description="宣伝メッセージを送信します（ボタンを押して実行）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(everyone="@everyone の扱い（未指定＝自分の設定）")
@app_commands.choices(everyone=MENTION_CHOICES)
async def cmd_spam(interaction: discord.Interaction, everyone: Optional[str] = None):
    # 先にACK（ここで判定をやると3秒を超えて10062で死ぬ）
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception as e:
        print(f"[spam] defer失敗: {type(e).__name__}: {e}")
        return

    c = cfg(interaction.user.id)
    mode = everyone or c["mention"]
    mention, reason = await resolve_mention(interaction, mode)

    me = cached_bot_member(interaction.guild)
    pool = get_pool(interaction.user.id)
    cid = getattr(interaction.channel, "id", None)
    gid = getattr(interaction.guild, "id", None)
    lanes = len(pool.candidates(cid))
    users = len(alive_usersenders(interaction.user.id))
    if c["auto"] and users:
        route = f"🧑 自動 {users}アカウント"
    elif NATIVE_ENABLED and lanes and me is not None and not native_blocked(cid, gid):
        route = f"🛰 {lanes}レーン"
    else:
        route = f"↩️ followup（{c['count']}通・同時発射）"

    warn = ""
    if not NATIVE_ENABLED:
        warn = "\n-# 直送OFF（外部モード）。`/setnative on` でBot直送も使えます。"
    elif lanes and native_blocked(cid, gid):
        warn = "\n-# このchは直送403のため followup で送ります。"

    await send_panel(
        interaction,
        f"🤓 **ボタンを押してスパム開始！**\n📋 @everyone: {reason}\n"
        f"🔢 回数: {c['count']}\n🔥 火力: {c['power']}\n🚚 経路: {route}{warn}",
        SpamView(mention=mention, reason=reason, count=c["count"],
                 owner_id=interaction.user.id),
    )

# ==============================
# /bomb（外部モード専用・チャンネル別の弾倉）
# ==============================
@tree.command(name="bomb", description="🧺で貯めて🚀で一斉発射（チャンネルごとの弾倉）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(everyone="@everyone の扱い（未指定＝自分の設定）")
@app_commands.choices(everyone=MENTION_CHOICES)
async def cmd_bomb(interaction: discord.Interaction, everyone: Optional[str] = None):
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception as e:
        print(f"[bomb] defer失敗: {type(e).__name__}: {e}")
        return

    stock_prune()
    c = cfg(interaction.user.id)
    mode = everyone or c["mention"]
    mention, reason = await resolve_mention(interaction, mode)

    cid = interaction.channel_id
    stock = len(stock_live(interaction.user.id, cid))
    await send_panel(
        interaction,
        f"💣 **このチャンネルの弾倉**（followupのみ・Bot未導入でも可）\n"
        f"📋 @everyone: {reason}\n"
        f"🧺 弾倉: {stock}発\n"
        f"-# 🧺 1回で {SHOTS_PER_PRESS}発 貯まります（最大{STOCK_MAX}発・{int(STOCK_TTL / 60)}分有効）\n"
        f"-# 弾倉はチャンネルごとです。他chの分とは混ざりません\n"
        f"-# 🚀 でこのチャンネルに一斉発射 / 🗑 で破棄",
        BombView(mention=mention, owner_id=interaction.user.id, channel_id=cid),
    )

# ==============================
# /seed
# ==============================
@tree.command(name="seed", description="このチャンネルを対象にします（🧬で5通ずつ増やせます）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_seed(interaction: discord.Interaction):
    gid = interaction.guild_id
    cid = interaction.channel_id
    if gid is None or cid is None:
        await interaction.response.send_message(
            "## ❌ **サーバー内で実行してください。**", ephemeral=True
        )
        return

    _gc_seeds(gid)
    mine = [s for s in (SEEDS.get(gid) or [])
            if s["user_id"] == interaction.user.id and s["channel_id"] == cid]

    if len(mine) >= MAX_SEEDS_PER_CHANNEL:
        await interaction.response.send_message(
            f"## ⚠️ **このチャンネルの設置は上限 {MAX_SEEDS_PER_CHANNEL}本です。**\n"
            f"`/seedclear` で解除してください。",
            ephemeral=True,
        )
        return

    name = getattr(interaction.channel, "name", None) or str(cid)
    seed = add_seed(gid, cid, interaction.user.id, interaction.token, name)

    total = sum(seed_remaining(s) for s in
                [s for s in (SEEDS.get(gid) or [])
                 if s["user_id"] == interaction.user.id and s["channel_id"] == cid])
    cap_txt = f"{total}通"

    msg = await interaction.response.send_message(
        f"## ✅ **設置 {len(mine) + 1}本**\n"
        f"このチャンネルの残り送信可能数: **{cap_txt}**\n"
        f"🧬 を押すたびに **+{TOKEN_CAPACITY}通** 増えます（連打可）\n"
        f"-# 残り {int(SEED_TTL / 60)} 分有効。増やしたら `/spamall` を実行。",
        view=breed_view(interaction.user.id, cid),
        ephemeral=True,
    )
    try:
        seed["msg_id"] = msg.id
        save_seeds()
    except Exception:
        pass

@tree.command(name="seedlist", description="設置済みチャンネルを表示します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_seedlist(interaction: discord.Interaction):
    seeds = user_seeds(interaction.guild_id, interaction.user.id)
    if not seeds:
        await interaction.response.send_message(
            "# ℹ️ **設置なし**\n各チャンネルで `/seed` を実行してください。", ephemeral=True
        )
        return
    now = time.time()
    by_ch: dict[int, list[dict]] = {}
    for s in seeds:
        by_ch.setdefault(s["channel_id"], []).append(s)
    lines = []
    for i, (cid, group) in enumerate(by_ch.items(), 1):
        cap = sum(seed_remaining(s) for s in group)
        left = int((min(s["expires"] for s in group) - now) / 60)
        lines.append(f"{i}. #{group[0]['channel_name']} — 残り{cap}通 / {left}分")
    await interaction.response.send_message(
        f"# 📌 設置 {len(by_ch)}ch\n" + "\n".join(lines), ephemeral=True
    )

@tree.command(name="seedclear", description="設置をすべて解除します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_seedclear(interaction: discord.Interaction):
    gid = interaction.guild_id
    lst = SEEDS.get(gid) or []
    before = len(lst)
    lst[:] = [s for s in lst if s["user_id"] != interaction.user.id]
    if not lst:
        SEEDS.pop(gid, None)
    save_seeds()
    await interaction.response.send_message(
        f"# ✅ **{before - len(lst)}本 の設置を解除しました。**", ephemeral=True
    )

# ==============================
# /spamall
# ==============================
@tree.command(name="spamall", description="設置済みの全チャンネルに一括送信します（先に /seed）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.describe(
    everyone="@everyone の扱い（未指定＝自分の設定）",
    waves="全体を何周するか",
    count="各chの送信数（省略＝設定値）",
    full="容量を使い切る（手動モードのみ）",
)
@app_commands.choices(everyone=MENTION_CHOICES)
async def cmd_spamall(interaction: discord.Interaction, everyone: Optional[str] = None,
                      waves: int = 1, count: Optional[int] = None,
                      full: bool = True):
    try:
        await interaction.response.defer(ephemeral=True)
    except Exception as e:
        print(f"[spamall] defer失敗: {type(e).__name__}: {e}")
        return

    c = cfg(interaction.user.id)
    mode = everyone or c["mention"]
    mention, reason = await resolve_mention(interaction, mode)
    waves = max(1, waves)
    want = count if (count and count > 0) else c["count"]

    senders = alive_usersenders(interaction.user.id)
    use_auto = bool(c["auto"]) and bool(senders)

    seeds = user_seeds(interaction.guild_id, interaction.user.id)
    by_ch: dict[int, list[dict]] = {}
    for s in seeds:
        by_ch.setdefault(s["channel_id"], []).append(s)
    cap_total = sum(channel_capacity(interaction.guild_id, interaction.user.id, cid)
                    for cid in by_ch)

    if use_auto:
        route = f"🧑 ユーザートークン {len(senders)}件（seed不要）"
        per_ch = f"各ch {want}回 × {waves}周"
    else:
        route = "🛰 seed（手動・🧬で増やす）"
        per_ch = f"各ch {want}回 × {waves}周{'（容量上限まで）' if full else ''}"

    head = (
        f"💥 **一括送信**\n"
        f"📋 @everyone: {reason}\n"
        f"🚚 経路: {route}\n"
        f"🔢 {per_ch} / 火力: {c['power']}\n"
        f"🔋 seed容量 {cap_total}通 / 設置 {len(by_ch)}ch\n"
        f"-# 連打OK・実行中 {active_of(interaction.user.id)}件"
    )
    if use_auto:
        head += "\n-# 対象: 設置ch（無ければ送信可能ch全部）"
    elif not seeds:
        head += "\n## ⚠️ **設置なし。`/seed` → 🧬 で増やすか `/setauto on`。**"

    await send_panel(
        interaction,
        head,
        SpamAllView(mention=mention, reason=reason, count=want,
                    owner_id=interaction.user.id, waves=waves, full=full),
    )

# ==============================
# /setnative
# ==============================
@tree.command(name="setnative", description="Bot直送のON/OFF（Botを鯖に入れている時だけON）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.choices(mode=[
    app_commands.Choice(name="ON（Bot直送を使う）", value="on"),
    app_commands.Choice(name="OFF（followupのみ・既定）", value="off"),
])
async def cmd_setnative(interaction: discord.Interaction, mode: str):
    global NATIVE_ENABLED
    NATIVE_ENABLED = mode == "on"
    clear_native_block()
    if NATIVE_ENABLED:
        msg = ("# ✅ **直送 ON**\n"
               "Botが鯖に居る場合のみ有効です。403になったchは自動で followup に落ちます。\n"
               "-# 再起動後は環境変数 `NATIVE=1` で維持できます。")
    else:
        msg = "# ✅ **直送 OFF（followupのみ）**"
    await interaction.response.send_message(msg, ephemeral=True)

# ==============================
# /setauto
# ==============================
@tree.command(name="setauto", description="ユーザートークンでの自動送信を切り替えます")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.choices(mode=[
    app_commands.Choice(name="自動（ユーザートークンで送る）", value="on"),
    app_commands.Choice(name="手動（seed + 🧬）", value="off"),
])
async def cmd_setauto(interaction: discord.Interaction, mode: str):
    c = cfg(interaction.user.id)
    on = mode == "on"
    if on and not c["usertokens"]:
        await interaction.response.send_message(
            "## ❌ **ユーザートークンが未登録です。**\n"
            "`/addusertoken` で登録してください。", ephemeral=True
        )
        return
    c["auto"] = on
    save_cfg()
    if on:
        msg = (f"# ✅ **自動モード ON**\n"
               f"🧑 {len(c['usertokens'])}件で直送します。seedは不要です。\n"
               f"-# seedを置いたchがある場合、対象はそのchだけになります。")
    else:
        msg = "# ✅ **手動モード（seed + 🧬）**\n-# `/seed` で対象を設置してください。"
    await interaction.response.send_message(msg, ephemeral=True)

# ==============================
# /addusertoken
# ==============================
@tree.command(name="addusertoken", description="ユーザートークンを名前付きで登録します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(token="ユーザートークン", label="名前（識別用）")
async def cmd_addusertoken(interaction: discord.Interaction, token: str, label: str):
    await interaction.response.defer(ephemeral=True)
    token = token.strip()
    if token.lower().startswith("bot "):
        token = token[4:].strip()
    label = label.strip() or "user"

    c = cfg(interaction.user.id)
    if any(t["token"] == token for t in c["usertokens"]):
        await safe_reply(interaction, "# ⚠️ **既に登録済みのトークンです。**")
        return

    try:
        me = await asyncio.wait_for(user_me(token), timeout=15)
    except asyncio.TimeoutError:
        me = None
    if me is None:
        await safe_reply(
            interaction,
            "# ❌ **トークンが無効です。**\n"
            "Discordの開発者ツール等から取り直してください。\n"
            "-# Botトークンは `/addtoken` の方です。",
        )
        return

    c["usertokens"].append({"token": token, "label": label})
    save_cfg()
    if interaction.user.id not in USERPOOLS:
        load_userpool(interaction.user.id)
    else:
        USERPOOLS[interaction.user.id].append(UserSender(label, token))

    await safe_reply(
        interaction,
        f"# ✅ **登録: {label}**\n"
        f"👤 アカウント: {me.get('username')}\n"
        f"🧑 登録数 {len(c['usertokens'])}件\n"
        f"-# {mask(token)}\n"
        f"-# 使うには `/setauto on`",
    )

# ==============================
# /delusertoken
# ==============================
@tree.command(name="delusertoken", description="登録したユーザートークンを削除します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(number="番号（/myusertokens で確認）")
async def cmd_delusertoken(interaction: discord.Interaction, number: int):
    c = cfg(interaction.user.id)
    if not 1 <= number <= len(c["usertokens"]):
        await interaction.response.send_message(
            f"# ❌ **1〜{len(c['usertokens'])} で指定してください。**", ephemeral=True
        )
        return
    item = c["usertokens"].pop(number - 1)
    if not c["usertokens"]:
        c["auto"] = False
    save_cfg()

    lst = USERPOOLS.get(interaction.user.id) or []
    for s in list(lst):
        if s.token == item["token"]:
            lst.remove(s)
            break
    await interaction.response.send_message(
        f"# ✅ **削除: {item.get('label') or 'user'}**\n"
        f"🧑 残り {len(c['usertokens'])}件"
        + ("\n-# 登録0件のため自動モードOFF" if not c["usertokens"] else ""),
        ephemeral=True,
    )

# ==============================
# /myusertokens
# ==============================
@tree.command(name="myusertokens", description="登録したユーザートークンを一覧表示します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_myusertokens(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    if not c["usertokens"]:
        await interaction.response.send_message(
            "# ℹ️ **登録なし**\n`/addusertoken` で登録できます。", ephemeral=True
        )
        return
    lines = [f"{i}. {t.get('label') or 'user'} — `{mask(t['token'])}`"
             for i, t in enumerate(c["usertokens"], 1)]
    await interaction.response.send_message(
        f"# 🧑 登録ユーザー {len(c['usertokens'])}件\n" + "\n".join(lines)
        + f"\n\n自動モード: **{'ON' if c['auto'] else 'OFF'}**",
        ephemeral=True,
    )

# ==============================
# /setcount
# ==============================
@tree.command(name="setcount", description="自分の送信回数を変更します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(count="送信回数")
async def cmd_setcount(interaction: discord.Interaction, count: int):
    if count < 1:
        await interaction.response.send_message("# ❌ **1以上で指定してください。**", ephemeral=True)
        return
    c = cfg(interaction.user.id)
    c["count"] = count
    save_cfg()
    await interaction.response.send_message(
        f"# ✅ **送信回数を {count}回 に変更しました。**\n"
        f"-# followupは 5通/5秒 で流れます（超過分は自動で待機）。",
        ephemeral=True,
    )

# ==============================
# /setinterval
# ==============================
@tree.command(name="setinterval", description="自分の送信間隔を変更（0 = 最速・429任せ）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(interval="送信間隔（秒）。0で最速")
async def cmd_setinterval(interaction: discord.Interaction, interval: float):
    if interval < 0:
        await interaction.response.send_message("# ❌ **0以上で指定してください。**", ephemeral=True)
        return
    c = cfg(interaction.user.id)
    c["interval"] = interval
    save_cfg()
    note_txt = "（429の retry_after で自動制御）" if interval == 0 else ""
    await interaction.response.send_message(
        f"# ✅ **送信間隔を {interval}秒 に変更しました。**{note_txt}", ephemeral=True
    )

@bot.command(name="setinterval")
async def prefix_setinterval(ctx, interval: float = 0.0):
    if interval < 0:
        await ctx.send("# ❌ **0以上で指定してください。**")
        return
    c = cfg(ctx.author.id)
    c["interval"] = interval
    save_cfg()
    await ctx.send(f"# ✅ **送信間隔を {interval}秒 に変更しました。**")

# ==============================
# /seteveryone
# ==============================
@tree.command(name="seteveryone", description="自分の @everyone の扱いを設定します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.choices(mode=MENTION_CHOICES)
async def cmd_seteveryone(interaction: discord.Interaction, mode: str):
    c = cfg(interaction.user.id)
    c["mention"] = mode
    save_cfg()
    label = {"auto": "自動判定", "on": "常につける", "off": "常につけない"}[mode]
    await interaction.response.send_message(
        f"# ✅ **@everyone の設定を「{label}」に変更しました。**", ephemeral=True
    )

# ==============================
# /setpower
# ==============================
@tree.command(name="setpower", description="自分の1発の重さを変更します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.choices(mode=POWER_CHOICES)
async def cmd_setpower(interaction: discord.Interaction, mode: str):
    c = cfg(interaction.user.id)
    c["power"] = mode
    save_cfg()
    await interaction.response.send_message(
        f"# ✅ **火力モードを「{mode}」に変更しました。**", ephemeral=True
    )

# ==============================
# /setignore
# ==============================
@tree.command(name="setignore", description="自分の除外チャンネル名（前方一致・カンマ区切り）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
@app_commands.describe(names="除外名（空で解除）")
async def cmd_setignore(interaction: discord.Interaction, names: str = ""):
    c = cfg(interaction.user.id)
    c["ignore"] = [n.strip() for n in names.split(",") if n.strip()]
    save_cfg()
    await interaction.response.send_message(
        f"# ✅ **除外設定: {', '.join(c['ignore']) or 'なし'}**", ephemeral=True
    )

# ==============================
# /addtoken
# ==============================
@tree.command(name="addtoken", description="サブBotのトークンを自分のレーンに登録します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(token="Botトークン", label="表示名（任意）")
async def cmd_addtoken(interaction: discord.Interaction, token: str, label: str = ""):
    await interaction.response.defer(ephemeral=True)
    token = token.strip()
    if token.lower().startswith("bot "):
        token = token[4:].strip()

    try:
        c = cfg(interaction.user.id)
        if any(t["token"] == token for t in c["tokens"]):
            await safe_reply(interaction, "# ⚠️ **既に登録済みのトークンです。**")
            return

        status, me = 0, None
        try:
            status, me = await asyncio.wait_for(_bot_me(token), timeout=15)
        except asyncio.TimeoutError:
            status = 0

        if status != 200:
            if status in (401, 403):
                msg = ("# ❌ **トークンが無効です。**\n"
                       "Botタブの Token をコピーしているか確認してください。\n"
                       "-# ユーザートークンは `/addusertoken` の方です。")
            elif status == 429:
                msg = ("# ⏳ **Discordが混雑しています。**\n"
                       "数十秒おいて、もう一度実行してください。")
            else:
                msg = (f"# ❌ **検証に失敗しました**（HTTP {status or 'タイムアウト'}）\n"
                       "もう一度実行してください。")
            await safe_reply(interaction, msg)
            return

        name = label.strip() or me.get("username") or "sub"
        s = Sender(name, token=token)
        try:
            await asyncio.wait_for(s.login(), timeout=20)
        except asyncio.TimeoutError:
            print(f"[addtoken] ログイン タイムアウト: {name}")
        if not s.ready:
            if s.http is not None:
                try:
                    await s.http.close()
                except Exception:
                    pass
            await safe_reply(
                interaction,
                "# ❌ **ログイン失敗**\nトークンが不正か、Botが無効化されています。",
            )
            return

        note_txt = ""
        if interaction.guild_id is not None and s.user_id is not None:
            try:
                await s.http.get_member(interaction.guild_id, s.user_id)
            except discord.NotFound:
                note_txt = "\n## ⚠️ **このBotはまだこの鯖に居ません。**\n-# 招待するか `/fixpool` で外してください。"
            except Exception:
                pass

        c["tokens"].append({"token": token, "label": name})
        save_cfg()
        get_pool(interaction.user.id).senders.append(s)
        await safe_reply(
            interaction,
            f"# ✅ **登録: {name}**\n"
            f"🛰 現在 {len(c['tokens']) + 1}レーン（メイン込み）\n"
            f"-# {mask(token)}{note_txt}",
        )
    except Exception as e:
        print(f"[addtoken] 例外: {type(e).__name__}: {e}")
        traceback.print_exc()
        await safe_reply(interaction, f"# ❌ **内部エラー**\n`{type(e).__name__}: {e}`")

# ==============================
# /deltoken
# ==============================
@tree.command(name="deltoken", description="番号を指定して登録したトークンを解除します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(number="番号（/mytokens で確認）")
async def cmd_deltoken(interaction: discord.Interaction, number: int):
    c = cfg(interaction.user.id)
    if not 1 <= number <= len(c["tokens"]):
        await interaction.response.send_message(
            f"# ❌ **1〜{len(c['tokens'])} で指定してください。**", ephemeral=True
        )
        return
    item = c["tokens"].pop(number - 1)
    save_cfg()
    await drop_sender(get_pool(interaction.user.id), item["token"])
    await interaction.response.send_message(
        f"# ✅ **削除: {item.get('label') or 'sub'}**\n🛰 残り {len(c['tokens'])}本", ephemeral=True
    )

# ==============================
# /deltokenbylabel
# ==============================
@tree.command(name="deltokenbylabel", description="名前を指定してサブBotトークンを解除します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(label="解除する表示名（/mytokens の名前・部分一致可）")
async def cmd_deltokenbylabel(interaction: discord.Interaction, label: str):
    await interaction.response.defer(ephemeral=True)
    c = cfg(interaction.user.id)
    want = label.strip().lower()

    targets = [t for t in c["tokens"] if (t.get("label") or "sub").lower() == want]
    if not targets:
        targets = [t for t in c["tokens"] if want and want in (t.get("label") or "").lower()]
    if not targets:
        await safe_reply(
            interaction,
            f"# ❌ **「{label}」に一致するトークンがありません。**\n"
            f"-# `/mytokens` で名前を確認してください。",
        )
        return

    pool = get_pool(interaction.user.id)
    names = []
    for t in targets:
        c["tokens"].remove(t)
        await drop_sender(pool, t["token"])
        names.append(t.get("label") or "sub")
    save_cfg()
    await safe_reply(
        interaction,
        f"# ✅ **解除: {', '.join(names)}**\n🛰 残り {len(c['tokens'])}本",
    )

# ==============================
# /cleartokens
# ==============================
@tree.command(name="cleartokens", description="サブBotトークンを全解除します（メインは残ります）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_cleartokens(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    c = cfg(interaction.user.id)
    if not c["tokens"]:
        await safe_reply(interaction, "# ℹ️ **解除するトークンがありません。**")
        return

    pool = get_pool(interaction.user.id)
    n = len(c["tokens"])
    for t in list(c["tokens"]):
        await drop_sender(pool, t["token"])
    c["tokens"].clear()
    save_cfg()
    await safe_reply(
        interaction,
        f"# ✅ **{n}本のサブBotトークンを解除しました。**\n🛰 稼働レーン: メインのみ",
    )

# ==============================
# /fixpool
# ==============================
@tree.command(name="fixpool", description="登録トークンを再検証し、無効/未参加のレーンを外します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_fixpool(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    c = cfg(interaction.user.id)
    if not c["tokens"]:
        await safe_reply(interaction, "# ℹ️ **点検するサブトークンがありません。**")
        return

    gid = interaction.guild_id
    removed: list[str] = []
    kept: list[str] = []

    for item in list(c["tokens"]):
        label = item.get("label") or "sub"
        s = Sender(label, token=item["token"])
        try:
            await asyncio.wait_for(s.login(), timeout=15)
        except asyncio.TimeoutError:
            pass

        reason = None
        if not s.ready:
            reason = "トークン失効/ログイン不可"
        elif gid is not None and s.user_id is not None:
            try:
                await s.http.get_member(gid, s.user_id)
            except discord.NotFound:
                reason = "この鯖に未参加"
            except discord.Forbidden:
                reason = "権限不足"
            except Exception as e:
                print(f"[fixpool] 確認失敗 {label}: {type(e).__name__}: {e}")

        if s.http is not None:
            try:
                await s.http.close()
            except Exception:
                pass

        if reason:
            c["tokens"].remove(item)
            removed.append(f"・{label}（{reason}）")
        else:
            kept.append(f"・{label}")

    save_cfg()
    await rebuild_pool(interaction.user.id)
    clear_native_block()

    lines = ["# 🧹 レーン点検"]
    if removed:
        lines.append("## ❌ 除外")
        lines.extend(removed)
    if kept:
        lines.append("## ✅ 維持")
        lines.extend(kept)
    if not removed:
        lines.append("-# 除外したレーンはありません。")
    lines.append(f"\n🛰 稼働 {len(get_pool(interaction.user.id).senders)}レーン（メイン込み）")
    await safe_reply(interaction, "\n".join(lines))

# ==============================
# /mytokens
# ==============================
@tree.command(name="mytokens", description="登録したトークンを一覧表示します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_mytokens(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    if not c["tokens"]:
        await interaction.response.send_message(
            "# ℹ️ **登録トークンなし（メインのみで稼働）**", ephemeral=True
        )
        return
    pool = get_pool(interaction.user.id)
    cid = getattr(interaction.channel, "id", None)

    def state_of(token: str) -> str:
        s = next((x for x in pool.senders if x.token == token), None)
        if s is None:
            return "未接続"
        if not s.ready:
            return "ログイン不可"
        if not s.ok:
            return "失効"
        if pool.is_dead(s.label, cid):
            return "このchで回避中"
        return "OK"

    lines = [f"{i}. {t.get('label') or 'sub'} — `{mask(t['token'])}` [{state_of(t['token'])}]"
             for i, t in enumerate(c["tokens"], 1)]
    await interaction.response.send_message(
        "# 🛰 登録レーン\n" + "\n".join(lines)
        + f"\n\n合計 {len(c['tokens']) + 1}レーン（メイン込み）"
        + "\n-# 解除: `/deltoken` / `/deltokenbylabel` / `/cleartokens` / 点検: `/fixpool`",
        ephemeral=True,
    )

# ==============================
# /addrole / /delrole / /myroles
# ==============================
@tree.command(name="addrole", description="踏みつけ用ロールIDを登録します（1通ごとに巡回）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(role="ロール（サーバーのロールから選択 or ID）")
async def cmd_addrole(interaction: discord.Interaction, role: str):
    rid = None
    txt = role.strip()
    if txt.startswith("<@&") and txt.endswith(">"):
        txt = txt[3:-1]
    if txt.isdigit():
        rid = int(txt)
    if rid is None:
        await interaction.response.send_message(
            "# ❌ **ロールIDが読めません。**\n`@ロール` を選択するか、IDを貼ってください。",
            ephemeral=True,
        )
        return
    c = cfg(interaction.user.id)
    if rid in c["roles"]:
        await interaction.response.send_message("# ⚠️ **登録済みです。**", ephemeral=True)
        return
    c["roles"].append(rid)
    save_cfg()
    await interaction.response.send_message(
        f"# ✅ **登録: <@&{rid}>**\n現在 {len(c['roles'])}件", ephemeral=True
    )

@tree.command(name="delrole", description="登録したロールを削除します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.describe(number="番号（/myroles で確認）")
async def cmd_delrole(interaction: discord.Interaction, number: int):
    c = cfg(interaction.user.id)
    if not 1 <= number <= len(c["roles"]):
        await interaction.response.send_message(
            f"# ❌ **1〜{len(c['roles'])} で指定してください。**", ephemeral=True
        )
        return
    rid = c["roles"].pop(number - 1)
    save_cfg()
    await interaction.response.send_message(
        f"# ✅ **削除: <@&{rid}>**\n残り {len(c['roles'])}件", ephemeral=True
    )

@tree.command(name="myroles", description="登録したロールを一覧表示します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_myroles(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    if not c["roles"]:
        await interaction.response.send_message("# ℹ️ **登録ロールなし**", ephemeral=True)
        return
    lines = [f"{i}. <@&{r}> (`{r}`)" for i, r in enumerate(c["roles"], 1)]
    await interaction.response.send_message("# 🎯 登録ロール\n" + "\n".join(lines), ephemeral=True)

# ==============================
# /cleanwh（送信には使わない。残留削除用）
# ==============================
@tree.command(name="cleanwh", description="過去に作ったウェブフック(raid)を一括削除します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_cleanwh(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild is None:
        await safe_reply(interaction, "## ❌ サーバー内で実行してください。")
        return
    n = await cleanup_webhooks(interaction.guild)
    for lst in SEEDS.values():
        for s in lst:
            s["webhook_id"] = s["webhook_token"] = None
    save_seeds()
    await safe_reply(interaction, f"# ✅ **{n}件のウェブフックを削除しました。**")

# ==============================
# /myconfig
# ==============================
@tree.command(name="myconfig", description="自分の全設定を表示します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_myconfig(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    await interaction.response.send_message(
        f"# ⚙️ 自分の設定\n"
        f"モード: **{'🧑 自動' if c['auto'] else '🛰 手動(seed)'}**\n"
        f"直送: **{'ON' if NATIVE_ENABLED else 'OFF'}**\n"
        f"火力: **{c['power']}**\n"
        f"回数: **{c['count']}**\n"
        f"間隔: **{c['interval']}秒**\n"
        f"@everyone: **{c['mention']}**\n"
        f"🧑 ユーザートークン: **{len(c['usertokens'])}件**\n"
        f"🛰 サブBot: **{len(c['tokens'])}本**\n"
        f"🎯 ロール: **{len(c['roles'])}件**\n"
        f"🚫 除外: **{', '.join(c['ignore']) or 'なし'}**",
        ephemeral=True,
    )

# ==============================
# /resetconfig
# ==============================
@tree.command(name="resetconfig", description="自分の設定を初期値に戻します（トークンは残す）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def cmd_resetconfig(interaction: discord.Interaction):
    c = cfg(interaction.user.id)
    tokens = c["tokens"]
    usertokens = c["usertokens"]
    c.clear()
    c.update(_blank_cfg())
    c["tokens"] = tokens
    c["usertokens"] = usertokens
    save_cfg()
    await interaction.response.send_message("# ✅ **設定をリセットしました。**", ephemeral=True)

# ==============================
# /permcheck
# ==============================
@tree.command(name="permcheck", description="権限判定の生データを表示します（デバッグ用）")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_permcheck(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    if guild is None:
        await safe_reply(interaction, "DMです（判定は常に「つける」）")
        return

    ch = await _resolve_mention_channel(interaction)
    user = await _resolve_member(guild, interaction.user)
    me = cached_bot_member(guild)

    def fmt(label, fn):
        try:
            return f"{label}: {fn()}"
        except Exception as e:
            return f"{label}: ERR {type(e).__name__}: {e}"

    c = cfg(interaction.user.id)
    pool = get_pool(interaction.user.id)
    cid = getattr(ch, "id", None)
    gid = getattr(guild, "id", None)
    now = time.monotonic()
    caps = channel_caps(ch, me, user)
    lines = [
        f"channel: {ch} ({type(ch).__name__}) id={cid}",
        f"user: {user} ({type(user).__name__})",
        f"bot(cache): {me} ({type(me).__name__})",
        f"guild.me: {getattr(guild, 'me', None)}",
        f"直送: {'ON' if NATIVE_ENABLED else 'OFF'}",
        f"モード: {'自動' if c['auto'] else '手動'} / ユーザートークン {len(c['usertokens'])}件",
        f"owner一致: {guild.owner_id == getattr(user, 'id', None)}",
        f"caps: send={caps['send']} attach={caps['attach']} embed={caps['embed']}",
        f"native可否(火力{c['power']}): {native_ok(caps, c['power'])}",
        f"直送不可記憶: ch={native_blocked(cid)} guild={native_blocked(None, gid)}",
        fmt("payload(user)", lambda: interaction.permissions.value),
        fmt("payload(app)", lambda: interaction.app_permissions.value),
        fmt("payload(user).mention_everyone", lambda: interaction.permissions.mention_everyone),
        fmt("user.guild_permissions", lambda: user.guild_permissions.value),
        fmt("ch.perms_for(user).mention_everyone", lambda: ch.permissions_for(user).mention_everyone),
        fmt("ch.perms_for(bot).mention_everyone", lambda: ch.permissions_for(me).mention_everyone),
        fmt("guild.perms_for(user).mention_everyone", lambda: guild.permissions_for(user).mention_everyone),
    ]
    sendable = await get_sendable_text_channels(guild, me, user, interaction.user.id)
    lines.append(f"送信可能ch数(参考): {len(sendable)}")
    lines.append(f"設置ch数: {len({s['channel_id'] for s in user_seeds(interaction.guild_id, interaction.user.id)})}")
    lines.append(f"総容量: {sum(seed_remaining(s) for s in user_seeds(interaction.guild_id, interaction.user.id))}")
    lines.append(f"実行中: {active_of(interaction.user.id)}")
    lines.append(f"このchの弾倉: {len(stock_live(interaction.user.id, cid))}発")
    lines.append(f"send_message: params方式={_accepts(bot.http.send_message, 'params')} / "
                 f"content方式={_accepts(bot.http.send_message, 'content')}")
    lines.append(f"discord.py: {discord.__version__}")
    lines.append(f"プール: 全{len(pool.senders)}レーン / このchで使用可={len(pool.candidates(cid))} / "
                 f"回避中={len([k for k, v in pool._dead.items() if k[1] == cid and v > now])}")
    user_ok = judge_mention_for(ch, user, getattr(interaction, "permissions", None))
    bot_ok = judge_mention_for(ch, me, getattr(interaction, "app_permissions", None))
    lines.append(f"最終: user_ok={user_ok} / bot_ok={bot_ok} / 判定={decide_mention(user_ok, bot_ok)}")
    await safe_reply(interaction, "```\n" + "\n".join(lines) + "\n```")

# ==============================
# 認証ロール自動付与
# ==============================
VERIFIED_KEYWORDS = ["認証済", "verified", "メンバー", "member", "認証", "verify", "✅", "承認"]

async def auto_grant_verified_role(guild):
    me = await get_bot_member(guild)
    if me is None:
        return []
    granted = []
    for role in guild.roles:
        if role.is_default():
            continue
        try:
            if any(kw in role.name.lower() for kw in VERIFIED_KEYWORDS):
                if role < me.top_role and role not in me.roles:
                    try:
                        await me.add_roles(role, reason="認証ロール自動付与")
                        granted.append(role.name)
                    except Exception as e:
                        print(f"[{guild.name}] ロール付与失敗 ({role.name}): {type(e).__name__}: {e}")
        except Exception:
            continue
    return granted

@bot.event
async def on_guild_join(guild):
    print(f"サーバー追加: {guild.name} (ID: {guild.id})")
    await asyncio.sleep(2)
    granted = await auto_grant_verified_role(guild)
    if granted:
        print(f"[{guild.name}] 認証ロール付与完了: {granted}")

@tree.command(name="getverified", description="認証ロールをBotに自動付与します")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
async def cmd_getverified(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    granted = await auto_grant_verified_role(interaction.guild)
    if granted:
        await safe_reply(interaction, f"# ✅ **付与しました**\n## {', '.join(granted)}")
    else:
        await safe_reply(interaction, "## ℹ️ **付与できる認証ロールが見つかりませんでした。**")

# ==============================
# 起動
# ==============================
@bot.event
async def on_ready():
    try:
        synced = await tree.sync()
        print(f"Bot起動: {bot.user}")
        print(f"同期完了: {[c.name for c in synced]}")
        print(f"直送: {'ON' if NATIVE_ENABLED else 'OFF（外部モード）'}")
    except Exception as e:
        print(f"コマンド同期エラー: {type(e).__name__}: {e}")

    for uid_str, c in _CFG.items():
        load_userpool(int(uid_str))
        if c["usertokens"]:
            print(f"[user] {uid_str}: {len(c['usertokens'])}件復元")
        if not c["tokens"]:
            continue
        try:
            await rebuild_pool(int(uid_str))
            print(f"[pool] {uid_str}: {len(POOLS[int(uid_str)].senders)}レーン復元")
        except Exception as e:
            print(f"[pool] {uid_str} 復元失敗: {type(e).__name__}: {e}")

    for guild in bot.guilds:
        await auto_grant_verified_role(guild)

start_keep_alive()

while True:
    try:
        print("Bot起動中...")
        bot.run(BOT_TOKEN)
    except KeyboardInterrupt:
        print("Bot終了")
        break
    except Exception as e:
        print(f"Bot停止: {type(e).__name__}: {e}")
        print("5秒後に再接続します...")
        time.sleep(5)