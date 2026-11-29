# -*- coding: utf-8 -*-
"""SAGAR FF Dashboard v5 - account_id lookup + 15min cache + force refresh"""
import asyncio, json, os, time
from typing import Dict, List, Any, Optional
from aiohttp import web
import urllib3, requests, httpx, jwt
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
import ReqCLan_pb2, QuitClanReq_pb2, encode_id_clan_pb2, data_pb2

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

OB = "OB55"
KEY = bytes([89,103,38,116,99,37,68,69,117,104,54,37,90,99,94,56])
IV  = bytes([54,111,121,90,68,114,50,50,69,51,121,99,104,106,77,37])

TEMPLATE_PATH     = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")
TARGET_GUILD_FILE = "target_guild.json"
TOKEN_CACHE_FILE  = "token_cache.json"
ACCOUNTS_FILE     = "accounts.json"
GUILD_CACHE_FILE  = "guild_exp_cache.json"
JWT_API_URL       = "https://ff-jwt-api.lovable.app/api/public/token"

CLAN_CACHE_TTL = 900        # 15 minutes for clan info
CLAN_ID_CACHE_TTL = 900     # 15 minutes for account→clan_id resolution

GAME_HEADERS = {
    "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 9)",
    "Connection": "Keep-Alive", "Accept-Encoding": "gzip",
    "Content-Type": "application/octet-stream",
    "X-Unity-Version": "2018.4.11f1", "X-GA": "v1 1",
    "ReleaseVersion": OB, "Expect": "100-continue",
}

REGION_MAP = {
    "IND": ("https://client.ind.freefiremobile.com",  "client.ind.freefiremobile.com"),
    "BD":  ("https://clientbp.ggblueshark.com",       "clientbp.ggblueshark.com"),
    "PK":  ("https://clientbp.ggblueshark.com",       "clientbp.ggblueshark.com"),
    "ME":  ("https://clientbp.ggblueshark.com",       "clientbp.ggblueshark.com"),
    "SG":  ("https://clientbp.ggpolarbear.com",       "clientbp.ggpolarbear.com"),
    "VN":  ("https://clientbp.ggpolarbear.com",       "clientbp.ggpolarbear.com"),
    "ID":  ("https://clientbp.ggpolarbear.com",       "clientbp.ggpolarbear.com"),
    "TH":  ("https://clientbp.ggpolarbear.com",       "clientbp.ggpolarbear.com"),
    "RU":  ("https://clientbp.ggpolarbear.com",       "clientbp.ggpolarbear.com"),
    "BR":  ("https://client.us.freefiremobile.com",   "client.us.freefiremobile.com"),
    "NA":  ("https://client.us.freefiremobile.com",   "client.us.freefiremobile.com"),
    "US":  ("https://client.us.freefiremobile.com",   "client.us.freefiremobile.com"),
    "SAC": ("https://client.us.freefiremobile.com",   "client.us.freefiremobile.com"),
    "TW":  ("https://client.tw.freefiremobile.com",   "client.tw.freefiremobile.com"),
    "CIS": ("https://client.cis.freefiremobile.com",  "client.cis.freefiremobile.com"),
}
DEFAULT_SERVER = ("https://client.ind.freefiremobile.com", "client.ind.freefiremobile.com")

# === CACHES ===
_CLAN_INFO_CACHE: Dict[str, dict] = {}   # clan_id -> {data, ts}
_CLAN_ID_CACHE:   Dict[str, dict] = {}   # account_id -> {clan_id, ts, via, region}
_JWT_CACHE:       Dict[str, dict] = {}   # uid -> {token, region, account_id, ts, ...}

def _cache_valid(entry: dict, ttl: int) -> bool:
    return bool(entry) and (time.time() - entry.get("ts", 0)) < ttl

def _cache_age(entry: dict) -> int:
    if not entry: return -1
    return int(time.time() - entry.get("ts", 0))

def aes_encrypt(data: bytes) -> bytes:
    return AES.new(KEY, AES.MODE_CBC, IV).encrypt(pad(data, AES.block_size))

def decode_jwt(tok: str) -> dict:
    try: return jwt.decode(tok, options={"verify_signature": False})
    except Exception: return {}

def load_json(p):
    if not os.path.exists(p): return {}
    try:
        with open(p, "r", encoding="utf-8") as f: return json.load(f)
    except Exception: return {}

def save_json(p, d):
    try:
        with open(p, "w", encoding="utf-8") as f: json.dump(d, f, indent=2)
    except Exception: pass

def load_accounts_file() -> List[dict]:
    d = load_json(ACCOUNTS_FILE)
    if isinstance(d, dict): d = d.get("accounts", [])
    if not isinstance(d, list): return []
    return [a for a in d if isinstance(a, dict) and a.get("uid") and a.get("password")]

# ============================================================
# JWT API
# ============================================================
async def _fetch_jwt_api(uid: str, password: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=20.0) as c:
            r = await c.get(JWT_API_URL, params={"uid": str(uid), "password": str(password)})
    except Exception as e:
        return {"error": f"network: {e}"}
    if r.status_code != 200:
        return {"error": f"HTTP {r.status_code}"}
    try: d = r.json()
    except Exception as e: return {"error": f"json: {e}"}
    if not d.get("success"): return {"error": str(d)[:150]}
    tok = d.get("token")
    if not tok: return {"error": "no token"}
    reg = str(d.get("region") or "IND").upper()
    srv, _ = REGION_MAP.get(reg, DEFAULT_SERVER)
    return {
        "token": tok,
        "account_id": str(d.get("account_id") or uid),
        "region": reg, "server_url": srv,
    }

async def get_all_tokens() -> List[dict]:
    accounts = load_accounts_file()
    tc = load_json(TOKEN_CACHE_FILE)
    out: List[dict] = []
    seen = set()

    for acc in accounts:
        uid = str(acc["uid"]); pwd = str(acc["password"])
        seen.add(uid)

        cached = _JWT_CACHE.get(uid)
        if _cache_valid(cached, 1800):
            out.append(cached); continue

        tc_e = tc.get(uid)
        if isinstance(tc_e, dict) and tc_e.get("token"):
            reg = str(tc_e.get("region") or "IND").upper()
            srv, _ = REGION_MAP.get(reg, DEFAULT_SERVER)
            e = {"uid": uid, "token": tc_e["token"],
                 "account_id": str(tc_e.get("account_id") or uid),
                 "region": reg, "server_url": srv,
                 "ts": time.time(), "_src": "token_cache"}
            _JWT_CACHE[uid] = e; out.append(e); continue

        r = await _fetch_jwt_api(uid, pwd)
        if "error" in r:
            out.append({"uid": uid, "error": r["error"], "region": "?"}); continue
        r["uid"] = uid; r["ts"] = time.time(); r["_src"] = "jwt_api"
        _JWT_CACHE[uid] = r; out.append(r)

    for uid, c in tc.items():
        s = str(uid)
        if s in seen or not isinstance(c, dict): continue
        tok = c.get("token")
        if not tok: continue
        reg = str(c.get("region") or "IND").upper()
        srv, _ = REGION_MAP.get(reg, DEFAULT_SERVER)
        out.append({"uid": s, "token": tok,
                    "account_id": str(c.get("account_id") or s),
                    "region": reg, "server_url": srv,
                    "ts": time.time(), "_src": "token_cache"})
        seen.add(s)
    return out

# ============================================================
# CORE CLAN LOOKUP
# ============================================================
def _post_clan_info_sync(clan_id_or_account: int, region: str, tok: str) -> dict:
    """POST GetClanInfoByClanID with given field1. Returns full parsed response or error."""
    srv, host = REGION_MAP.get(region, DEFAULT_SERVER)
    url = f"{srv}/GetClanInfoByClanID"
    try:
        my = encode_id_clan_pb2.MyData()
        my.field1 = int(clan_id_or_account)
        my.field2 = 1
        payload = aes_encrypt(my.SerializeToString())
    except Exception as e:
        return {"error": f"proto: {e}"}
    h = GAME_HEADERS.copy()
    h["Authorization"] = tok if tok.startswith("Bearer ") else f"Bearer {tok}"
    h["Host"] = host
    try:
        r = requests.post(url, headers=h, data=payload, verify=False, timeout=15)
    except Exception as e:
        return {"error": f"conn: {e}"}
    if r.status_code != 200:
        return {"error": f"HTTP {r.status_code}",
                "body": (r.text or r.content.hex())[:150]}
    if len(r.content) < 4:
        return {"error": f"empty ({len(r.content)}B)"}
    try:
        resp = data_pb2.response()
        resp.ParseFromString(r.content)
    except Exception as e:
        return {"error": f"parse: {e}", "body": r.content.hex()[:150]}
    if not resp.id:
        return {"error": "no clan returned (id=0)"}
    return {
        "clan_id": int(resp.id),
        "clan_name": resp.special_code or f"Guild_{resp.id}",
        "level": int(resp.rank) if resp.rank else 0,
        "xp": int(resp.xp) if resp.HasField("xp") else 0,
        "score": int(resp.score) if resp.HasField("score") else 0,
        "region": resp.region or region,
        "welcome": resp.welcome_message or "",
        "last_active": int(resp.last_active) if resp.HasField("last_active") else 0,
        "raw_hex": r.content.hex(),
    }

def _try_lookup_by_account(account_id: int, region: str, tok: str) -> dict:
    """
    STRATEGY 1: GetClanInfoByClanID with field1 = account_id.
    Some FF shards return the player's clan. We accept the result only if
    the returned clan_id != account_id (i.e. it's a real clan, not a copy).
    """
    res = _post_clan_info_sync(account_id, region, tok)
    if "error" in res:
        return res
    if int(res["clan_id"]) == int(account_id):
        return {"error": "server echoed account_id (not a real clan)"}
    return res

def _try_lookup_self(region: str, tok: str) -> dict:
    """STRATEGY 2: GetClanInfoByClanID with field1 = 0 (self-query)."""
    return _post_clan_info_sync(0, region, tok)

# ============================================================
# HIGH-LEVEL: resolve clan_id for one account (with 15min cache)
# ============================================================
async def resolve_account_clan(t: dict, force: bool = False) -> dict:
    """
    Returns:
      {"clan_id": int, "region": str, "via": str, "cached": bool, "age": int}
      OR {"error": str}
    """
    if t.get("error"): return {"error": t["error"]}
    aid = str(t.get("account_id") or t["uid"])
    region = t["region"]
    tok = t["token"]
    key = f"{aid}:{region}"

    cached = _CLAN_ID_CACHE.get(key)
    if not force and _cache_valid(cached, CLAN_ID_CACHE_TTL):
        return {"clan_id": cached["clan_id"], "region": region,
                "via": cached["via"], "cached": True,
                "age": _cache_age(cached)}

    loop = asyncio.get_event_loop()

    # Strategy 1: field1 = account_id
    r1 = await loop.run_in_executor(None, _try_lookup_by_account, int(aid), region, tok)
    if "error" not in r1:
        _CLAN_ID_CACHE[key] = {"clan_id": r1["clan_id"], "ts": time.time(),
                                "via": "account_id_lookup"}
        return {"clan_id": r1["clan_id"], "region": region,
                "via": "account_id_lookup", "cached": False, "age": 0}

    # Strategy 2: field1 = 0
    r2 = await loop.run_in_executor(None, _try_lookup_self, region, tok)
    if "error" not in r2:
        _CLAN_ID_CACHE[key] = {"clan_id": r2["clan_id"], "ts": time.time(),
                                "via": "self_query"}
        return {"clan_id": r2["clan_id"], "region": region,
                "via": "self_query", "cached": False, "age": 0}

    return {"error": f"strategy1: {r1.get('error')}; strategy2: {r2.get('error')}"}

# ============================================================
# CLAN INFO (with 15min cache)
# ============================================================
async def fetch_clan_info(clan_id: int, preferred_region: str,
                          force: bool = False) -> dict:
    cid = str(clan_id)
    cached = _CLAN_INFO_CACHE.get(cid)
    if not force and _cache_valid(cached, CLAN_CACHE_TTL):
        d = dict(cached["data"])
        d["_cached"] = True
        d["_age"] = _cache_age(cached)
        return d

    tokens = await get_all_tokens()
    if not tokens:
        return {"error": "no accounts"}
    tokens.sort(key=lambda t: 0 if t.get("region") == preferred_region else 1)

    attempts = []
    loop = asyncio.get_event_loop()
    for t in tokens:
        if t.get("error"):
            attempts.append({"uid": t["uid"], "region": t.get("region", "?"),
                             "error": t["error"]}); continue
        res = await loop.run_in_executor(None, _post_clan_info_sync,
                                          int(clan_id), t["region"], t["token"])
        if "error" not in res:
            res["queried_by_uid"] = t["uid"]
            res["_cached"] = False
            res["_age"] = 0
            _CLAN_INFO_CACHE[cid] = {"data": res, "ts": time.time()}
            return res
        attempts.append({"uid": t["uid"], "region": t["region"],
                         "error": res.get("error", "?"),
                         "body": res.get("body", "")[:60]})

    return {"error": f"all {len(tokens)} accounts failed",
            "attempts": attempts[:10]}

# ============================================================
# AUTO-DETECT
# ============================================================
async def auto_detect_guild(force: bool = False) -> dict:
    tokens = await get_all_tokens()
    if not tokens:
        return {"error": "no accounts — add one via + Add Account"}

    attempts = []
    for t in tokens:
        r = await resolve_account_clan(t, force=force)
        if "error" in r:
            attempts.append({"uid": t.get("uid", "?"),
                             "region": t.get("region", "?"),
                             "error": r["error"]})
            continue
        return {"guild_id": str(r["clan_id"]),
                "region": r["region"], "uid": t["uid"],
                "via": r["via"], "cached": r.get("cached", False),
                "age": r.get("age", 0)}

    return {
        "error": "No account returned a clan via account_id-lookup or self-query. "
                 "Enter the Guild ID manually in the field above.",
        "attempts": attempts[:10],
        "manual_input_required": True,
    }

# ============================================================
# JOIN / LEAVE
# ============================================================
def _send_join_sync(tok: str, clan_id: int, region: str) -> dict:
    srv, host = REGION_MAP.get(region, DEFAULT_SERVER)
    url = f"{srv}/RequestJoinClan"
    try:
        msg = ReqCLan_pb2.MyMessage(); msg.field_1 = int(clan_id)
        payload = aes_encrypt(msg.SerializeToString())
    except Exception as e:
        return {"success": False, "message": f"proto: {e}"}
    h = GAME_HEADERS.copy()
    h["Authorization"] = tok if tok.startswith("Bearer ") else f"Bearer {tok}"
    h["Host"] = host
    try:
        r = requests.post(url, headers=h, data=payload, verify=False, timeout=15)
    except Exception as e:
        return {"success": False, "message": f"conn: {e}"}
    if r.status_code == 200 and len(r.content) == 0:
        return {"success": True, "message": "✅ join request sent"}
    if r.status_code == 200:
        return {"success": True, "message": f"✅ sent ({len(r.content)}B)"}
    emap = {400: "clan full / invalid ID / already requested",
            401: "JWT expired", 403: "not eligible",
            404: "clan not found", 409: "already in clan",
            429: "rate limited"}
    return {"success": False, "message": f"❌ {emap.get(r.status_code, f'HTTP {r.status_code}')}",
            "code": r.status_code}

def _send_leave_sync(tok: str, clan_id: int, region: str) -> dict:
    srv, host = REGION_MAP.get(region, DEFAULT_SERVER)
    url = f"{srv}/QuitClan"
    try:
        msg = QuitClanReq_pb2.QuitClanReq(); msg.field_1 = int(clan_id)
        payload = aes_encrypt(msg.SerializeToString())
    except Exception as e:
        return {"success": False, "message": f"proto: {e}"}
    h = GAME_HEADERS.copy()
    h["Authorization"] = tok if tok.startswith("Bearer ") else f"Bearer {tok}"
    h["Host"] = host
    try:
        r = requests.post(url, headers=h, data=payload, verify=False, timeout=15)
    except Exception as e:
        return {"success": False, "message": f"conn: {e}"}
    if r.status_code == 200: return {"success": True, "message": "✅ left clan"}
    return {"success": False, "message": f"❌ HTTP {r.status_code}"}

# ============================================================
# EXP TABLE + BOTSTATE (full)
# ============================================================
EXP_TABLE = {1:0,2:48,3:202,4:544,5:1012,6:1844,7:2792,8:3800,9:4870,10:6004,
11:7192,12:8448,13:9760,14:11140,15:12566,16:14060,17:15610,18:17224,19:18902,
20:20632,21:22424,22:24278,23:26192,24:28166,25:30200,26:32294,27:34448,28:37804,
29:41274,30:44870,31:48582,32:53394,33:58566,34:64096,35:69994,36:76460,37:83506,
38:91128,39:99322,40:108092,41:120144,42:133266,43:147472,44:162760,45:179126,
46:196572,47:215368,48:235516,49:257010,50:279860,51:304056,52:348318,53:394982,
54:444044,55:495508,56:549364,57:633756,58:721744,59:813336,60:908522,61:1041438,
62:1180352,63:1325266,64:1476184,65:1634300,66:1840946,67:2056594,68:2281242,
69:2514880,70:2757530,71:3059506,72:3372284,73:3699456,74:4041030,75:4397002,
76:4829104,77:5282204,78:5756304,79:6251408,80:6776502,81:7381324,82:8043154,
83:8752982,84:9510808,85:10316338,86:11277190,87:12291748,88:13360304,89:14482858,
90:15659418,91:17026708,92:18453950,93:19941280,94:21488570,95:23095858,96:24763138,
97:26490428,98:28378704,99:30124996,100:32032884}

def calc_progress(level, exp):
    level = max(1, level); nxt = min(100, level + 1)
    be = EXP_TABLE.get(level, 0); te = EXP_TABLE.get(nxt, be + 50000)
    need = max(1, te - be); earned = max(0, exp - be); remain = max(0, te - exp)
    pct = min(100.0, max(0.0, (earned / need) * 100.0))
    return {"next_level": nxt, "base_exp": be, "target_exp": te,
            "needed_for_level": need, "earned_in_level": earned,
            "remaining_exp": remain, "progress_pct": round(pct, 1)}

class BotState:
    def __init__(self):
        self.accounts = {}; self.logs = []; self.max_logs = 200
        self.total_matches = 0; self.total_matches_started = 0
        self.total_gained_exp = 0; self.start_time = time.time()
        self.account_workers = {}; self.account_token_map = {}
        self.auth_to_game_id = {}; self.game_to_auth_id = {}
        self.paused_accounts = set(); self.refresh_callbacks = {}
        self.account_credentials = {}; self.active_writers = {}
        self.target_guild_id = ""; self.target_guild_region = "IND"

    def register_writer(self, uid, writer):
        s = str(uid); self.active_writers.setdefault(s, set()).add(writer)
    def unregister_writer(self, uid, writer):
        s = str(uid)
        if s in self.active_writers:
            self.active_writers[s].discard(writer)
            if not self.active_writers[s]: self.active_writers.pop(s, None)
    def close_writers_for_account(self, uid):
        s = str(uid); cands = {s}
        if s in self.auth_to_game_id: cands.add(str(self.auth_to_game_id[s]))
        if s in self.game_to_auth_id: cands.add(str(self.game_to_auth_id[s]))
        for c in list(cands):
            for w in list(self.active_writers.get(c, [])):
                try:
                    if hasattr(w, "close"):
                        if hasattr(w, "is_closing"):
                            if not w.is_closing(): w.close()
                        else: w.close()
                except Exception: pass
            self.active_writers.pop(c, None)
    def log(self, message, level="info", uid=None):
        self.logs.append({"time": time.strftime("%H:%M:%S"), "level": level,
                          "message": message, "uid": str(uid) if uid else None})
        if len(self.logs) > self.max_logs: self.logs.pop(0)

    def register_account(self, uid, nickname, region, level, exp,
                          likes=0, token=None, auth_uid=None):
        s = str(uid); a = str(auth_uid) if auth_uid else self.game_to_auth_id.get(s, "")
        if a:
            self.auth_to_game_id[a] = s; self.game_to_auth_id[s] = a
            self.account_token_map[a] = s; self.account_token_map[s] = a
        if token:
            self.account_token_map[s] = token
            self.account_token_map[token[:16]] = s
            if a: self.account_token_map[a] = token
        prog = calc_progress(level or 1, exp); lvl = level or 1
        if s not in self.accounts:
            self.accounts[s] = {
                "uid": s, "auth_uid": a or "",
                "nickname": nickname or f"Player_{s[:6]}",
                "region": region or "BD", "level": lvl,
                "next_level": prog["next_level"],
                "mode": "BR" if lvl < 3 else "LONE_WOLF",
                "mode_label": "Battle Royale" if lvl < 3 else "Lone Wolf",
                "initial_exp": exp, "current_exp": exp, "gained_exp": 0,
                "remaining_exp": prog["remaining_exp"],
                "target_exp": prog["target_exp"],
                "needed_for_level": prog["needed_for_level"],
                "earned_in_level": prog["earned_in_level"],
                "progress_pct": prog["progress_pct"],
                "likes": likes or 0,
                "status": "PAUSED" if self.is_paused(s) else "ONLINE",
                "matches_played": 0, "active_matches": 0,
                "last_match_time": None, "token": token or "",
                "start_time": time.time(), "is_paused": self.is_paused(s),
                "paused_at": time.time() if self.is_paused(s) else None,
                "total_pause_duration": 0.0,
                "last_updated": time.strftime("%H:%M:%S"),
            }
        else:
            acc = self.accounts[s]
            if a: acc["auth_uid"] = a
            if nickname: acc["nickname"] = nickname
            if region: acc["region"] = region
            if level: acc["level"] = level
            if token: acc["token"] = token
            acc["current_exp"] = exp
            acc["gained_exp"] = max(0, exp - acc["initial_exp"])
            acc["next_level"] = prog["next_level"]
            acc["remaining_exp"] = prog["remaining_exp"]
            acc["target_exp"] = prog["target_exp"]
            acc["needed_for_level"] = prog["needed_for_level"]
            acc["earned_in_level"] = prog["earned_in_level"]
            acc["progress_pct"] = prog["progress_pct"]
            acc["likes"] = likes
            if not acc.get("is_paused"): acc["status"] = "ONLINE"
            acc["last_updated"] = time.strftime("%H:%M:%S")
        self.recalc_totals()

    def get_account_uptime(self, uid):
        s = str(uid); acc = self.accounts.get(s)
        if not acc:
            m = self.game_to_auth_id.get(s) or self.auth_to_game_id.get(s)
            if m and m in self.accounts: acc = self.accounts[m]
        if not acc: return 0
        st = acc.get("start_time", time.time())
        tp = acc.get("total_pause_duration", 0.0)
        if acc.get("is_paused") and acc.get("paused_at"):
            return max(0, int(acc["paused_at"] - st - tp))
        return max(0, int(time.time() - st - tp))

    def is_paused(self, uid):
        s = str(uid)
        if s in self.paused_accounts: return True
        g = self.auth_to_game_id.get(s)
        if g and g in self.paused_accounts: return True
        a = self.game_to_auth_id.get(s)
        if a and a in self.paused_accounts: return True
        acc = self.accounts.get(s) or (self.accounts.get(g) if g else None)
        return bool(acc and acc.get("is_paused"))

    def toggle_pause(self, uid):
        s = str(uid); cands = {s}
        if s in self.auth_to_game_id: cands.add(self.auth_to_game_id[s])
        if s in self.game_to_auth_id: cands.add(self.game_to_auth_id[s])
        tgt = None; key = s
        for c in cands:
            if c in self.accounts: tgt = self.accounts[c]; key = c; break
        paused = not self.is_paused(s)
        if paused:
            for c in cands:
                self.paused_accounts.add(c); self.close_writers_for_account(c)
            if tgt:
                tgt["is_paused"] = True; tgt["paused_at"] = time.time()
                tgt["status"] = "PAUSED"
            self.log(f"⏸ {key} PAUSED", "warning", key)
        else:
            for c in cands: self.paused_accounts.discard(c)
            if tgt:
                tgt["is_paused"] = False
                if tgt.get("paused_at"):
                    d = time.time() - tgt["paused_at"]
                    tgt["total_pause_duration"] = tgt.get("total_pause_duration", 0.0) + d
                    tgt["paused_at"] = None
                tgt["status"] = "ONLINE"
            self.log(f"▶ {key} RESUMED", "success", key)
        return paused

    def toggle_pause_all(self):
        any_active = any(not self.is_paused(k) for k in self.accounts.keys())
        for k in list(self.accounts.keys()):
            cur = self.is_paused(k)
            if any_active and not cur: self.toggle_pause(k)
            elif not any_active and cur: self.toggle_pause(k)
        return any_active

    def update_exp(self, uid, exp, level=None):
        s = str(uid)
        if s not in self.accounts: return
        acc = self.accounts[s]; acc["current_exp"] = exp
        if level is not None and level > 0: acc["level"] = level
        acc["gained_exp"] = max(0, exp - acc["initial_exp"])
        p = calc_progress(acc["level"], exp)
        acc.update({"next_level": p["next_level"], "remaining_exp": p["remaining_exp"],
                    "target_exp": p["target_exp"], "needed_for_level": p["needed_for_level"],
                    "earned_in_level": p["earned_in_level"], "progress_pct": p["progress_pct"],
                    "last_updated": time.strftime("%H:%M:%S")})
        self.recalc_totals()

    def get_account_level(self, uid):
        s = str(uid); acc = self.accounts.get(s)
        if not acc:
            m = self.game_to_auth_id.get(s) or self.auth_to_game_id.get(s)
            if m and m in self.accounts: acc = self.accounts[m]
        return int(acc.get("level", 1) or 1) if acc else 1

    def get_account_mode(self, uid):
        return "BR" if self.get_account_level(uid) < 3 else "LONE_WOLF"

    def update_status(self, uid, status, active_matches=None):
        s = str(uid)
        if s in self.accounts:
            self.accounts[s]["status"] = status
            if active_matches is not None:
                self.accounts[s]["active_matches"] = active_matches
            self.accounts[s]["last_updated"] = time.strftime("%H:%M:%S")

    def increment_match_started(self): self.total_matches_started += 1
    def increment_match(self, uid):
        s = str(uid); self.total_matches += 1
        if s in self.accounts:
            self.accounts[s]["matches_played"] += 1
            self.accounts[s]["last_match_time"] = time.strftime("%H:%M:%S")
            self.log(f"⚔ Match #{self.accounts[s]['matches_played']} done for {s}", "info", s)
    def recalc_totals(self):
        self.total_gained_exp = sum(a.get("gained_exp", 0) for a in self.accounts.values())
    async def relogin_account(self, uid, account_data): return None

bot_state = BotState()

# ============================================================
# PERSISTENCE
# ============================================================
def load_target_guild():
    d = load_json(TARGET_GUILD_FILE)
    return str(d.get("guild_id", "")), str(d.get("region", "IND")).upper()

def save_target_guild(gid, reg):
    save_json(TARGET_GUILD_FILE, {"guild_id": str(gid), "region": str(reg).upper()})

def get_baseline(clan_id, cur):
    c = load_json(GUILD_CACHE_FILE); k = str(clan_id)
    if k not in c or "old_xp" not in c[k]:
        c[k] = {"old_xp": int(cur), "live_xp": int(cur), "gained_exp": 0}
        save_json(GUILD_CACHE_FILE, c)
        return int(cur)
    return int(c[k]["old_xp"])

def update_cache(clan_id, base, cur):
    c = load_json(GUILD_CACHE_FILE)
    c[str(clan_id)] = {"old_xp": int(base), "live_xp": int(cur),
                       "gained_exp": int(cur) - int(base)}
    save_json(GUILD_CACHE_FILE, c)

# ============================================================
# HANDLERS
# ============================================================
async def handle_index(request):
    content = "<h1>SAGAR FF</h1>"
    if os.path.exists(TEMPLATE_PATH):
        try:
            with open(TEMPLATE_PATH, "r", encoding="utf-8") as f: content = f.read()
        except Exception: pass
    return web.Response(text=content, content_type="text/html", charset="utf-8")

async def handle_stats(request):
    accs = list(bot_state.accounts.values())
    accs.sort(key=lambda x: x.get("gained_exp", 0), reverse=True)
    up = max(1, int(time.time() - bot_state.start_time))
    for a in accs:
        u = str(a.get("uid", ""))
        a["uptime_seconds"] = bot_state.get_account_uptime(u)
        a["is_paused"] = bot_state.is_paused(u)
    return web.json_response({
        "total_accounts": len(bot_state.accounts),
        "total_matches": bot_state.total_matches,
        "total_matches_started": bot_state.total_matches_started,
        "total_active_matches": sum(a.get("active_matches", 0) for a in accs),
        "total_gained_exp": bot_state.total_gained_exp,
        "exp_per_hour": int((bot_state.total_gained_exp / up) * 3600),
        "accounts": accs, "logs": bot_state.logs[-80:], "uptime": up,
    })

async def handle_logs(request):
    out = []
    for e in bot_state.logs[-80:]:
        t, m, lv = e.get("time", ""), e.get("message", ""), e.get("level", "info")
        c = "#34d399" if lv == "success" else ("#f87171" if lv in ("warning", "error") else "#38bdf8")
        out.append(f'<span style="color:{c}">[{t}] {m}</span>')
    return web.json_response({"logs": out})

async def handle_clear_logs(request):
    bot_state.logs.clear()
    return web.json_response({"status": "ok"})

async def handle_guild_info(request):
    try:
        force = request.query.get("force") in ("1", "true", "yes")
        cid = (request.query.get("guild_id") or bot_state.target_guild_id or "").strip()
        reg = (request.query.get("region") or bot_state.target_guild_region or "IND").upper()

        accounts = load_accounts_file()
        tc = load_json(TOKEN_CACHE_FILE)
        if not accounts and not tc:
            return web.json_response({"status": "error",
                "error": "No accounts — click + Add Account",
                "needs_accounts": True}, status=503)

        auto = False
        det_via = None
        if not cid or not cid.isdigit():
            bot_state.log("[GUILD] Auto-detecting…", "info")
            det = await auto_detect_guild(force=force)
            if "error" in det:
                return web.json_response({
                    "status": "error", "error": det["error"],
                    "attempts": det.get("attempts", [])[:10],
                    "manual_input_required": True,
                    "needs_target": True,
                }, status=400)
            cid = det["guild_id"]; reg = det["region"]
            bot_state.target_guild_id = cid
            bot_state.target_guild_region = reg
            save_target_guild(cid, reg)
            auto = True
            det_via = det.get("via", "?")
            bot_state.log(f"[GUILD] Detected {cid} ({reg}) via {det.get('uid')} [{det_via}]", "success")

        res = await fetch_clan_info(int(cid), reg, force=force)
        if "error" in res:
            return web.json_response({
                "status": "error", "error": res["error"],
                "attempts": res.get("attempts", [])[:10],
                "target_clan_id": cid, "target_region": reg,
            }, status=502)

        cur = res.get("xp", 0)
        base = get_baseline(cid, cur)
        res["old_xp"] = base
        res["gained_exp"] = cur - base
        update_cache(cid, base, cur)
        bot_state.target_guild_id = str(cid)
        bot_state.target_guild_region = reg
        save_target_guild(cid, reg)

        return web.json_response({
            "status": "success", "auto_detected": auto, "detected_via": det_via,
            "requested_region": reg, "queried_clan_id": str(cid),
            "cached": res.get("_cached", False), "cache_age": res.get("_age", 0),
            "api_response": {
                "TIME AND DATE": time.strftime("%I:%M %p, %A, %B %d, %Y"),
                "clan_basic_info": res,
            },
        })
    except Exception as e:
        import traceback; traceback.print_exc()
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_autodetect(request):
    try:
        force = request.query.get("force") in ("1", "true", "yes")
        accounts = load_accounts_file()
        tc = load_json(TOKEN_CACHE_FILE)
        if not accounts and not tc:
            return web.json_response({"status": "error", "error": "No accounts"}, status=400)
        det = await auto_detect_guild(force=force)
        if "error" in det:
            return web.json_response({
                "status": "error", "error": det["error"],
                "attempts": det.get("attempts", [])[:10],
                "manual_input_required": True,
            }, status=400)
        bot_state.target_guild_id = det["guild_id"]
        bot_state.target_guild_region = det["region"]
        save_target_guild(det["guild_id"], det["region"])
        return web.json_response({"status": "ok",
            "guild_id": det["guild_id"], "region": det["region"],
            "detected_via": det.get("via"), "detected_from_uid": det.get("uid"),
            "cached": det.get("cached", False), "cache_age": det.get("age", 0)})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_force_refresh(request):
    _CLAN_INFO_CACHE.clear()
    _CLAN_ID_CACHE.clear()
    _JWT_CACHE.clear()
    bot_state.log("[REFRESH] All caches cleared", "info")
    return web.json_response({"status": "ok", "cleared": True})

async def handle_clan_join(request):
    try:
        d = await request.json()
        cid = str(d.get("clan_id") or "").strip()
        reg = str(d.get("region") or "IND").upper()
        if not cid or not cid.isdigit():
            return web.json_response({"status": "error", "error": "valid clan_id required"}, status=400)
        bot_state.target_guild_id = cid; bot_state.target_guild_region = reg
        save_target_guild(cid, reg)
        tokens = await get_all_tokens()
        if not tokens:
            return web.json_response({"status": "error", "error": "No accounts"}, status=400)
        results = []; loop = asyncio.get_event_loop()
        for t in tokens:
            uid = t.get("uid", "?")
            if t.get("error"):
                results.append({"uid": uid, "region": "?", "success": False,
                                "message": f"❌ login: {t['error']}"}); continue
            r = await loop.run_in_executor(None, _send_join_sync, t["token"], int(cid), t["region"])
            r["uid"] = uid; r["region"] = t["region"]; results.append(r)
            bot_state.log(f"[JOIN] {uid}: {'OK' if r.get('success') else 'FAIL'} — {r.get('message','')}",
                          "success" if r.get("success") else "warning", uid)
        ok = sum(1 for x in results if x.get("success"))
        return web.json_response({"status": "ok",
            "message": f"Sent {ok}/{len(results)} join requests to guild {cid}",
            "success_count": ok, "total_count": len(results),
            "target_guild": cid, "target_region": reg, "results": results})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_clan_leave(request):
    try:
        d = await request.json()
        cid = str(d.get("clan_id") or "").strip()
        if not cid.isdigit():
            return web.json_response({"status": "error", "error": "clan_id required"}, status=400)
        tokens = await get_all_tokens(); results = []; loop = asyncio.get_event_loop()
        for t in tokens:
            if t.get("error"):
                results.append({"uid": t["uid"], "success": False, "message": f"❌ {t['error']}"})
                continue
            r = await loop.run_in_executor(None, _send_leave_sync, t["token"], int(cid), t["region"])
            r["uid"] = t["uid"]; r["region"] = t["region"]; results.append(r)
        ok = sum(1 for x in results if x.get("success"))
        return web.json_response({"status": "ok", "message": f"Left {ok}/{len(results)}", "results": results})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_player_info(request):
    try:
        tokens = await get_all_tokens()
        players = []
        loop = asyncio.get_event_loop()
        for t in tokens:
            uid = t.get("uid", "?")
            if t.get("error"):
                players.append({"uid": uid, "error": t["error"]}); continue
            info = decode_jwt(t["token"])
            aid = str(t.get("account_id") or uid)
            clan_res = await resolve_account_clan(t)
            players.append({
                "uid": uid, "account_id": aid,
                "nickname": info.get("nickname") or "Unknown",
                "region": t["region"],
                "clan_id": clan_res.get("clan_id"),
                "clan_via": clan_res.get("via"),
                "clan_cached": clan_res.get("cached", False),
                "source": t.get("_src", "jwt_api"),
                "is_paused": bot_state.is_paused(uid),
            })
        return web.json_response({"status": "ok", "players": players, "total": len(players)})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_target_get(request):
    return web.json_response({
        "guild_id": bot_state.target_guild_id,
        "region": bot_state.target_guild_region,
        "configured": bool(bot_state.target_guild_id),
    })

async def handle_target_set(request):
    try:
        d = await request.json()
        gid = str(d.get("guild_id") or "").strip()
        reg = str(d.get("region") or "IND").upper()
        if gid and not gid.isdigit():
            return web.json_response({"status": "error", "error": "numeric ID required"}, status=400)
        bot_state.target_guild_id = gid; bot_state.target_guild_region = reg
        save_target_guild(gid, reg)
        return web.json_response({"status": "ok", "guild_id": gid, "region": reg})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_add_account(request):
    try:
        d = await request.json()
        uid = str(d.get("uid") or "").strip()
        pwd = str(d.get("password") or "").strip()
        if not uid or not pwd:
            return web.json_response({"status": "error", "error": "UID + password required"}, status=400)
        accs = load_accounts_file()
        accs = [a for a in accs if str(a.get("uid")) != uid]
        accs.append({"uid": uid, "password": pwd})
        save_json(ACCOUNTS_FILE, accs)
        _JWT_CACHE.pop(uid, None)
        bot_state.log(f"Account {uid} added", "success")
        if "on_account_added" in bot_state.refresh_callbacks:
            asyncio.create_task(bot_state.refresh_callbacks["on_account_added"](d))
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_delete_account(request):
    try:
        d = await request.json()
        uid = str(d.get("uid") or "").strip()
        if not uid:
            return web.json_response({"status": "error", "error": "UID required"}, status=400)
        accs = load_accounts_file()
        accs = [a for a in accs if str(a.get("uid")) != uid]
        save_json(ACCOUNTS_FILE, accs)
        tc = load_json(TOKEN_CACHE_FILE); tc.pop(uid, None); save_json(TOKEN_CACHE_FILE, tc)
        _JWT_CACHE.pop(uid, None); bot_state.accounts.pop(uid, None)
        bot_state.log(f"Account {uid} deleted", "warning")
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_pause(request):
    try:
        d = await request.json()
        uid = str(d.get("uid") or "").strip()
        if not uid: return web.json_response({"status": "error", "error": "UID required"}, status=400)
        return web.json_response({"status": "ok", "is_paused": bot_state.toggle_pause(uid)})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_pause_all(request):
    try: return web.json_response({"status": "ok", "all_paused": bot_state.toggle_pause_all()})
    except Exception as e: return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_restart_account(request):
    try:
        d = await request.json()
        uid = str(d.get("uid") or "").strip()
        bot_state.paused_accounts.discard(uid)
        if uid in bot_state.accounts: bot_state.accounts[uid]["is_paused"] = False
        _JWT_CACHE.pop(uid, None)
        if "on_restart_account" in bot_state.refresh_callbacks:
            asyncio.create_task(bot_state.refresh_callbacks["on_restart_account"](uid))
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

async def handle_refresh_account(request):
    try:
        d = await request.json()
        uid = str(d.get("uid") or "").strip()
        _JWT_CACHE.pop(uid, None)
        if "on_refresh_account" in bot_state.refresh_callbacks:
            asyncio.create_task(bot_state.refresh_callbacks["on_refresh_account"](uid))
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"status": "error", "error": str(e)}, status=500)

# ============================================================
# START
# ============================================================
async def start_web_dashboard(host: str = "0.0.0.0", port: int = 20333):
    gid, greg = load_target_guild()
    bot_state.target_guild_id = gid; bot_state.target_guild_region = greg

    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/stats", handle_stats)
    app.router.add_get("/api/logs", handle_logs)
    app.router.add_post("/api/logs/clear", handle_clear_logs)
    app.router.add_get("/api/guildinfo", handle_guild_info)
    app.router.add_post("/api/refresh", handle_force_refresh)
    app.router.add_post("/api/clanjoin", handle_clan_join)
    app.router.add_post("/api/clanleave", handle_clan_leave)
    app.router.add_get("/api/player/info", handle_player_info)
    app.router.add_post("/api/target/autodetect", handle_autodetect)
    app.router.add_get("/api/target/config", handle_target_get)
    app.router.add_post("/api/target/config", handle_target_set)
    app.router.add_post("/api/account/add", handle_add_account)
    app.router.add_post("/api/account/delete", handle_delete_account)
    app.router.add_post("/api/account/pause", handle_pause)
    app.router.add_post("/api/account/pause_all", handle_pause_all)
    app.router.add_post("/api/account/restart", handle_restart_account)
    app.router.add_post("/api/account/refresh", handle_refresh_account)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    return runner