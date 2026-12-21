#!/usr/bin/env python3
"""ViewPay backend v3 — stdlib only. Accounts, per-user balances/payouts, crypto-only withdrawals.
Run: python3 server.py  (PORT env, default 8000; HOST env, default 127.0.0.1 local-only,
or 0.0.0.0 when the RENDER env var is present. Set HOST=0.0.0.0 to expose on the LAN.) FIRST registered user becomes admin
and inherits the legacy posts/earnings/payout info from earlier versions."""
import base64, gzip, hashlib, json, os, re, secrets, sqlite3, sys, threading, time, traceback, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(os.environ.get("DATA_DIR", HERE), "viewpay.db")  # persistent disk on hosts: set DATA_DIR
MIN_PAYOUT = 0.50
VIEW_MIN_DWELL_SEC = int(os.environ.get("VIEW_MIN_DWELL_SEC", "3"))  # image/sponsor posts
VIEW_TOKEN_TTL_MS = 10*60*1000
VIEW_COOLDOWN_MS = 5*60*1000  # per-post per-IP between counted views
IP_VIEW_MAX_PER_MIN = 20      # counted views per IP across all posts
MAX_BODY = 3_000_000
SESSION_TTL = 30*24*3600*1000
TRUST_PROXY = os.environ.get("TRUST_PROXY") == "1"
COINS = {"BTC":"bitcoin","ETH":"ethereum","SOL":"solana","USDT":"tether","LTC":"litecoin","XRP":"ripple","DOGE":"dogecoin"}
PAYOUT_METHODS = {"btc","eth","usdt","sol","ltc","xrp","doge"}  # crypto only; doge is admin-only (enforced below)
ADMIN_ONLY_METHODS = {"doge"}
WALLET_RE = {
 "BTC":  r'^(bc1[a-z0-9]{25,62}|[13][a-km-zA-HJ-NP-Z1-9]{25,34})$',
 "ETH":  r'^0x[a-fA-F0-9]{40}$',
 "USDT": r'^0x[a-fA-F0-9]{40}$',
 "SOL":  r'^[1-9A-HJ-NP-Za-km-z]{32,44}$',
 "LTC":  r'^(ltc1[a-z0-9]{25,62}|[LM3][a-km-zA-HJ-NP-Z1-9]{26,33})$',
 "XRP":  r'^r[1-9A-HJ-NP-Za-km-z]{25,34}$',
 "DOGE": r'^D[1-9A-HJ-NP-Za-km-z]{32,33}$',
}
RATES = {"Comedy":0.002,"Lifestyle":0.002,"Fitness":0.003,"Gaming":0.003,"Tech":0.004,"Reviews/Deals":0.004,"Finance":0.004};
FALLBACK_USD = {"BTC":97000,"ETH":3400,"SOL":190,"USDT":1.0,"LTC":110,"XRP":2.4,"DOGE":0.05}
BLOCK_SEC = {"BTC":600,"ETH":12,"USDT":12,"SOL":1,"LTC":150,"XRP":4,"DOGE":60}  # avg seconds to first confirmation (estimate; congestion varies)
SOURCES = {"tiktok","instagram","facebook","x","whatsapp","youtube","reddit","direct","other"}
SEED = [
 ("seed1","5 phone settings to turn off right now","Your battery and privacy will thank you. #3 is the one nobody knows.","Tech","https://picsum.photos/seed/phone9/700/420"),
 ("seed2","$20 weekly grocery flips that actually work","What I bought, what I sold, what I kept. Full list inside.","Finance","https://picsum.photos/seed/money7/700/420"),
 ("seed3","30-second dorm/apartment glow-up","Before/after with stuff you already own. No spending required.","Lifestyle","https://picsum.photos/seed/room4/700/420"),
]
_rates_cache, _rates_ts = {}, 0
_login_hits = {}
_token_hits = {}
_DB_READY=False
_INIT_LOCK=threading.Lock()

def live_rates():
    global _rates_cache, _rates_ts
    if _rates_cache and time.time()-_rates_ts < 60: return _rates_cache, "cache"
    url="https://api.coingecko.com/api/v3/simple/price?ids="+",".join(COINS.values())+"&vs_currencies=usd"
    headers={"User-Agent":"ViewPay/3"}
    if os.environ.get("COINGECKO_API_KEY"): headers["x-cg-demo-api-key"]=os.environ["COINGECKO_API_KEY"]
    for attempt in range(2):  # one retry: free-tier rate limits / transient egress failures are common
        try:
            req=urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=6) as r: data=json.loads(r.read())
            out={sym: float(data[cid]["usd"]) for sym,cid in COINS.items()}
            _rates_cache, _rates_ts = out, time.time(); return out, "coingecko"
        except Exception:
            if attempt==0: time.sleep(1)
    try:  # secondary source, no key needed (CoinGecko free tier rate-limits shared host IPs, e.g. Render)
        pairs={"BTC":["XXBTZUSD","XBTUSD"],"ETH":["XETHZUSD","ETHUSD"],"SOL":["SOLUSD"],"USDT":["USDTZUSD","USDTUSD"],
               "LTC":["XLTCZUSD","LTCUSD"],"XRP":["XXRPZUSD","XRPUSD"],"DOGE":["XDGUSD","DOGEUSD"]}
        kurl="https://api.kraken.com/0/public/Ticker?pair="+",".join(p[0] for p in pairs.values())
        req=urllib.request.Request(kurl, headers={"User-Agent":"ViewPay/3"})
        with urllib.request.urlopen(req, timeout=6) as r: data=json.loads(r.read())
        res=data.get("result") or {}
        out={}
        for sym,aliases in pairs.items():
            key=next((a for a in aliases if a in res), None)
            if not key: raise ValueError(f"kraken missing {sym}")
            out[sym]=float(res[key]["c"][0])
        if not all(v>0 for v in out.values()): raise ValueError("kraken non-positive price")
        _rates_cache, _rates_ts = out, time.time(); return out, "kraken"
    except Exception:
        pass
    return (_rates_cache or FALLBACK_USD), ("cache" if _rates_cache else "fallback-stale")

def hash_pw(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex(), hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000).hex()
def check_pw(pw, salt_hex, expected):
    _, got = hash_pw(pw, bytes.fromhex(salt_hex)); return secrets.compare_digest(got, expected)

def db():
    c = sqlite3.connect(DB, timeout=30); c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA busy_timeout=30000")
    global _DB_READY
    if not _DB_READY:
        with _INIT_LOCK:
            if not _DB_READY:
                c.executescript("""
                CREATE TABLE IF NOT EXISTS posts(id TEXT PRIMARY KEY,title TEXT,description TEXT,cat TEXT,img TEXT,views INT DEFAULT 0,earned REAL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,t INT,postId TEXT,title TEXT,cat TEXT,rate REAL,src TEXT DEFAULT 'direct');
                CREATE TABLE IF NOT EXISTS payouts(id INTEGER PRIMARY KEY AUTOINCREMENT,t INT,email TEXT,amount REAL,status TEXT);
                CREATE TABLE IF NOT EXISTS hits(postId TEXT,ip TEXT,t INT,PRIMARY KEY(postId,ip));
                CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT,updated INT);
                CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,email TEXT UNIQUE,pass_salt TEXT,pass_hash TEXT,is_admin INT DEFAULT 0,created INT);
                CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY,user_id INT,expires INT);
                CREATE TABLE IF NOT EXISTS likes(user_id INT,post_id TEXT,created INT,PRIMARY KEY(user_id,post_id));
                CREATE TABLE IF NOT EXISTS comments(id INTEGER PRIMARY KEY AUTOINCREMENT,post_id TEXT,user_id INT,body TEXT,created INT);
                CREATE TABLE IF NOT EXISTS follows(follower_id INT,followee_id INT,created INT,PRIMARY KEY(follower_id,followee_id));
                CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INT,type TEXT,text TEXT,post_id TEXT,is_read INT DEFAULT 0,created INT);
                CREATE TABLE IF NOT EXISTS watch_tokens(token_hash TEXT PRIMARY KEY,post_id TEXT,ip TEXT,user_id INT,kind TEXT,created INT,expires INT,first_beacon INT,last_beacon INT,max_pct REAL DEFAULT 0,beacons INT DEFAULT 0);
                """)
                def addcol(table,col,typ):
                    cols=[r[1] for r in c.execute(f"PRAGMA table_info({table})")]
                    if col not in cols: c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                addcol("events","src","TEXT DEFAULT 'direct'"); addcol("events","user_id","INT")
                addcol("posts","owner_id","INT"); addcol("posts","kind","TEXT DEFAULT 'image'"); addcol("posts","created","INT")
                addcol("posts","aff_url","TEXT"); addcol("posts","aff_price","REAL"); addcol("posts","cta_text","TEXT"); addcol("posts","clicks","INT DEFAULT 0")
                c.execute("UPDATE posts SET created=? WHERE created IS NULL",(int(time.time()*1000),))
                for col,typ in [("method","TEXT DEFAULT 'paypal'"),("coin","TEXT"),("wallet","TEXT"),("crypto_amount","REAL"),
                                ("provider","TEXT"),("provider_id","TEXT"),("provider_status","TEXT"),("external_id","TEXT"),("user_id","INT"),
                                ("tx_hash","TEXT"),("sent_at","INT"),("confirmed_at","INT"),("eta_sec","INT")]:
                    addcol("payouts",col,typ)
                if c.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0:
                    c.executemany("INSERT INTO posts(id,title,description,cat,img) VALUES(?,?,?,?,?)", SEED); c.commit()
                c.execute("INSERT OR IGNORE INTO posts(id,title,description,cat,img,kind) VALUES(?,?,?,?,?,?)",
                          ("seed4","Sample video — watch 65% to earn","A sample video post. On other people's posts, your view only counts (and pays the creator) after 65% watched or 10 seconds played.","Comedy","https://test-videos.co.uk/vids/bigbuckbunny/mp4/h264/720/Big_Buck_Bunny_720_10s_1MB.mp4","video"))
                c.execute("UPDATE posts SET img=? WHERE id='seed4' AND (img IS NULL OR img LIKE '%storage.googleapis.com%')", ("https://test-videos.co.uk/vids/bigbuckbunny/mp4/h264/720/Big_Buck_Bunny_720_10s_1MB.mp4",))
                c.execute("""INSERT OR IGNORE INTO posts(id,title,description,cat,img,kind) VALUES(?,?,?,?,?,?)""",
                          ("seed5","Welcome to ViewPay 🚀","This is your live site. Tap Share Kit on any post, paste the link on TikTok/IG/Facebook, and every view pays you. Set your crypto wallet under Crypto Ways to Pay.","Lifestyle","https://picsum.photos/seed/welcome9/700/420","image"))
                c.execute("UPDATE posts SET owner_id=(SELECT MIN(id) FROM users) WHERE id IN ('seed4','seed5') AND owner_id IS NULL")
                for _envk,_coin in [("BTC_WALLET","BTC"),("ETH_WALLET","ETH"),("DOGE_WALLET","DOGE")]:  # operator's own wallets by env; absence = no-op
                    _bw=os.environ.get(_envk,"").strip()
                    if not _bw: continue
                    _adm=c.execute("SELECT id FROM users WHERE is_admin=1 ORDER BY id LIMIT 1").fetchone()
                    if _adm:
                        _now=int(time.time()*1000)
                        for _k,_v in [(f"{_adm[0]}:wallet_{_coin}",_bw),(f"{_adm[0]}:account_{_coin.lower()}",_bw)]:
                            c.execute("INSERT OR IGNORE INTO settings(k,v,updated) VALUES(?,?,?)",(_k,_v,_now))
                c.commit()
                _DB_READY=True
    return c

def clean_str(v, limit):
    return str(v)[:limit].strip() if isinstance(v,(str,int,float)) else ""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_json(self, obj, code=200, cookie=None):
        b=json.dumps(obj).encode()
        try:
            self.send_response(code); self.send_header("Content-Type","application/json")
            self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(b)))
            self.send_header("X-Content-Type-Options","nosniff")
            if cookie: self.send_header("Set-Cookie", cookie)
            self.end_headers(); self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError): pass
    def body(self):
        try: n=int(self.headers.get("Content-Length") or 0)
        except ValueError: n=0
        if n<0: n=0
        if n>MAX_BODY: raise ValueError("payload too large (max 3MB)")
        try: return json.loads(self.rfile.read(n) or b"{}")
        except Exception: raise ValueError("invalid JSON body")
    def ip(self):
        if TRUST_PROXY:
            xff=self.headers.get("X-Forwarded-For","")
            if xff: return xff.split(",")[0].strip()
        return self.client_address[0]
    def _guard(self, fn):
        try: fn()
        except ValueError as e: self.send_json({"error":str(e)},400)
        except Exception:
            traceback.print_exc(); self.send_json({"error":"server error"},500)

    # ---------- auth helpers ----------
    def session_cookie(self, token):
        secure = " Secure" if (TRUST_PROXY and self.headers.get("X-Forwarded-Proto")=="https") else ""
        return f"vp_session={token}; HttpOnly;{secure} Path=/; Max-Age={SESSION_TTL//1000}; SameSite=Lax"
    def start_session(self, c, uid):
        c.execute("DELETE FROM sessions WHERE expires<?",(int(time.time()*1000),))
        token=secrets.token_urlsafe(32)
        c.execute("INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), uid, int(time.time()*1000)+SESSION_TTL))
        c.commit(); return token
    def current_user(self, c):
        token=""
        auth=self.headers.get("Authorization","")
        if auth.startswith("Bearer "): token=auth[7:].strip()
        if not token:
            for part in self.headers.get("Cookie","").split(";"):
                part=part.strip()
                if part.startswith("vp_session="): token=part.split("=",1)[1]
        if not token: return None
        row=c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>?",
                      (hashlib.sha256(token.encode()).hexdigest(), int(time.time()*1000))).fetchone()
        return dict(row) if row else None
    def require_user(self, c):
        u=self.current_user(c)
        if not u: self.send_json({"error":"login required"},401)
        return u
    def setting(self, c, uid, k):
        r=c.execute("SELECT v FROM settings WHERE k=?",(f"{uid}:{k}",)).fetchone(); return r[0] if r else None
    def notify(self, c, uid, typ, text, post_id=None):
        if uid: c.execute("INSERT INTO notifications(user_id,type,text,post_id,is_read,created) VALUES(?,?,?,?,0,?)",
                           (uid,typ,text[:200],post_id,int(time.time()*1000)))
    def earned_for(self, c, uid):
        return c.execute("SELECT COALESCE(SUM(rate),0) FROM events WHERE user_id=?",(uid,)).fetchone()[0]
    def available_for(self, c, uid):
        earned=self.earned_for(c,uid)
        paid=c.execute("SELECT COALESCE(SUM(amount),0) FROM payouts WHERE user_id=? AND status NOT IN ('cancelled','failed')",(uid,)).fetchone()[0]
        return round(earned-paid,4)
    def claim_legacy(self, c, uid):
        """First user inherits pre-account posts, earnings history and payout info."""
        c.execute("UPDATE posts SET owner_id=? WHERE owner_id IS NULL",(uid,))
        c.execute("UPDATE events SET user_id=? WHERE user_id IS NULL",(uid,))
        c.execute("UPDATE payouts SET user_id=? WHERE user_id IS NULL",(uid,))
        for r in c.execute("SELECT k,v,updated FROM settings WHERE k NOT LIKE '%:%'").fetchall():
            c.execute("INSERT OR IGNORE INTO settings(k,v,updated) VALUES(?,?,?)",(f"{uid}:{r['k']}",r["v"],r["updated"]))
        c.commit()

    def do_GET(self): self._guard(self._get)
    def _get(self):
        u=urlparse(self.path); q=parse_qs(u.query); c=db()
        try:
            if u.path=="/ads.txt":
                pub=os.environ.get("ADSENSE_PUB_ID","").strip()
                body=(f"google.com, {pub}, DIRECT, f08c47fec0942b38\n" if re.fullmatch(r"pub-\d{10,20}", pub or "") else "")
                code=200 if body else 404
                b=body.encode()
                self.send_response(code); self.send_header("Content-Type","text/plain; charset=utf-8")
                self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(b)))
                self.end_headers(); self.wfile.write(b); return
            if u.path=="/api/health":
                return self.send_json({"ok":True,"service":"viewpay"})
            if u.path=="/api/posts":
                me=self.current_user(c); myid=me["id"] if me else 0
                rows=[dict(r) for r in c.execute(
                    """SELECT p.*, COALESCE(u.username,'owner') AS owner,
                       (SELECT COUNT(*) FROM events WHERE postId=p.id AND t>=?) AS views_7d,
                       (SELECT COUNT(*) FROM likes WHERE post_id=p.id) AS likes_count,
                       (SELECT COUNT(*) FROM comments WHERE post_id=p.id) AS comments_count,
                       EXISTS(SELECT 1 FROM likes WHERE post_id=p.id AND user_id=?) AS liked_by_me
                       FROM posts p LEFT JOIN users u ON u.id=p.owner_id ORDER BY p.rowid DESC""",(int(time.time()*1000)-7*86400*1000,myid))]
                qq=q.get("q",[""])[0].lower()
                if qq: rows=[r for r in rows if qq in (r["title"]+" "+(r["description"] or "")+" "+r["cat"]+" "+r["owner"]).lower()]
                return self.send_json(rows)
            if u.path=="/api/comments":
                pid=clean_str(q.get("id",[""])[0],64)
                return self.send_json([dict(r) for r in c.execute(
                    "SELECT cm.id,cm.post_id,cm.user_id,cm.body,cm.created,u.username FROM comments cm JOIN users u ON u.id=cm.user_id WHERE cm.post_id=? ORDER BY cm.id",(pid,))])
            if u.path=="/api/profile":
                try: uid=int(q.get("user_id",["0"])[0])
                except Exception: return self.send_json({"error":"user_id required"},400)
                usr=c.execute("SELECT id,username,is_admin,created FROM users WHERE id=?",(uid,)).fetchone()
                if not usr: return self.send_json({"error":"no such user"},404)
                me=self.current_user(c)
                stats=c.execute("""SELECT (SELECT COUNT(*) FROM posts WHERE owner_id=?) AS posts,
                    (SELECT COUNT(*) FROM events WHERE user_id=?) AS views,
                    (SELECT ROUND(COALESCE(SUM(rate),0),2) FROM events WHERE user_id=?) AS earned,
                    (SELECT COUNT(*) FROM follows WHERE followee_id=?) AS followers,
                    (SELECT COUNT(*) FROM follows WHERE follower_id=?) AS following""",(uid,uid,uid,uid,uid)).fetchone()
                following = bool(me and c.execute("SELECT 1 FROM follows WHERE follower_id=? AND followee_id=?",(me["id"],uid)).fetchone())
                posts=[dict(r) for r in c.execute("SELECT id,title,kind,views FROM posts WHERE owner_id=? ORDER BY rowid DESC",(uid,))]
                return self.send_json({"user":dict(usr),"stats":dict(stats),"following":following,"posts":posts})
            if u.path=="/api/auth/me":
                me=self.current_user(c)
                return self.send_json({"user": {"id":me["id"],"username":me["username"],"email":me["email"],"is_admin":bool(me["is_admin"])} if me else None})
            if u.path=="/api/admin/users":
                me=self.require_user(c)
                if not me: return
                if not me["is_admin"]: return self.send_json({"error":"admin only"},403)
                rows=[dict(r) for r in c.execute("""
                    SELECT u.id,u.username,u.email,u.is_admin,u.created,
                      (SELECT COUNT(*) FROM posts WHERE owner_id=u.id) AS posts,
                      (SELECT COUNT(*) FROM events WHERE user_id=u.id) AS views,
                      (SELECT ROUND(COALESCE(SUM(rate),0),2) FROM events WHERE user_id=u.id) AS earned
                    FROM users u ORDER BY u.id""")]
                return self.send_json(rows)
            if u.path in ("/api/events","/api/sources","/api/daily","/api/stats","/api/settings","/api/payouts","/api/analytics","/api/notifications"):
                me=self.require_user(c)
                if not me: return
                uid=me["id"]
                if u.path=="/api/analytics":
                    global_scope = me["is_admin"] and q.get("scope",[""])[0]=="global"
                    tuid = -1 if global_scope else uid
                    posts_a=[dict(r) for r in c.execute(
                        """SELECT p.id,p.title,p.kind,p.views,p.earned,p.clicks,
                           (SELECT COUNT(*) FROM likes WHERE post_id=p.id) AS likes,
                           (SELECT COUNT(*) FROM comments WHERE post_id=p.id) AS comments
                           FROM posts p WHERE (?=-1 OR p.owner_id=?) ORDER BY p.earned DESC""",(tuid,uid))]
                    src_rows=c.execute(
                        "SELECT postId,src,COUNT(*) AS views,ROUND(SUM(rate),4) AS earned FROM events WHERE (?=-1 OR user_id=?) GROUP BY postId,src ORDER BY earned DESC",(tuid,uid)).fetchall()
                    by_post={}
                    for r in src_rows: by_post.setdefault(r["postId"],[]).append({"src":r["src"],"views":r["views"],"earned":r["earned"]})
                    for pa in posts_a: pa["sources"]=by_post.get(pa["id"],[])
                    daily_a=[dict(r) for r in c.execute(
                        "SELECT date(t/1000,'unixepoch','localtime') AS day, COUNT(*) AS views, ROUND(SUM(rate),4) AS earned FROM events WHERE (?=-1 OR user_id=?) AND t>=? GROUP BY day ORDER BY day",
                        (tuid,uid,(int(time.time())-14*86400)*1000))]
                    return self.send_json({"posts":posts_a,"daily":daily_a,"range_days":14,"scope":"global" if global_scope else "own"})
                if u.path=="/api/notifications":
                    rows=[dict(r) for r in c.execute("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 30",(uid,))]
                    unread=c.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0",(uid,)).fetchone()[0]
                    return self.send_json({"items":rows,"unread":unread})
                if u.path=="/api/events":
                    if me["is_admin"] and q.get("all",["0"])[0]=="1":
                        return self.send_json([dict(r) for r in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100")])
                    return self.send_json([dict(r) for r in c.execute("SELECT * FROM events WHERE user_id=? ORDER BY id DESC LIMIT 100",(uid,))])
                if u.path=="/api/sources":
                    return self.send_json([dict(r) for r in c.execute(
                        "SELECT COALESCE(src,'direct') AS src, COUNT(*) AS views, ROUND(SUM(rate),4) AS earned FROM events WHERE user_id=? GROUP BY src ORDER BY earned DESC",(uid,))])
                if u.path=="/api/daily":
                    return self.send_json([dict(r) for r in c.execute(
                        "SELECT date(t/1000,'unixepoch','localtime') AS day, ROUND(SUM(rate),4) AS earned FROM events WHERE user_id=? GROUP BY day ORDER BY day",(uid,))])
                if u.path=="/api/settings":
                    rows={r["k"].split(":",1)[1]:r["v"] for r in c.execute("SELECT k,v FROM settings WHERE k LIKE ?",(f"{uid}:%",))}
                    return self.send_json(rows)
                if u.path=="/api/payouts":
                    if me["is_admin"] and q.get("all",["0"])[0]=="1":
                        return self.send_json([dict(r) for r in c.execute("SELECT * FROM payouts ORDER BY id DESC LIMIT 10")])
                    return self.send_json([dict(r) for r in c.execute("SELECT * FROM payouts WHERE user_id=? ORDER BY id DESC LIMIT 10",(uid,))])
                # stats: own, or platform-wide for admin with ?scope=global
                if me["is_admin"] and q.get("scope",[""])[0]=="global":
                    views=c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                    earned=c.execute("SELECT COALESCE(SUM(rate),0) FROM events").fetchone()[0]
                    today=c.execute("SELECT COALESCE(SUM(rate),0) FROM events WHERE date(t/1000,'unixepoch','localtime')=date('now','localtime')").fetchone()[0]
                    n=c.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
                    paid=c.execute("SELECT COALESCE(SUM(amount),0) FROM payouts WHERE status NOT IN ('cancelled','failed')").fetchone()[0]
                    return self.send_json({"views":views,"earned":round(earned,4),"today":round(today,4),"available":round(earned-paid,4),"posts":n,"minPayout":MIN_PAYOUT,"scope":"global"})
                views=c.execute("SELECT COUNT(*) FROM events WHERE user_id=?",(uid,)).fetchone()[0]
                earned=self.earned_for(c,uid)
                today=c.execute("SELECT COALESCE(SUM(rate),0) FROM events WHERE user_id=? AND date(t/1000,'unixepoch','localtime')=date('now','localtime')",(uid,)).fetchone()[0]
                n=c.execute("SELECT COUNT(*) FROM posts WHERE owner_id=?",(uid,)).fetchone()[0]
                return self.send_json({"views":views,"earned":round(earned,4),"today":round(today,4),"available":self.available_for(c,uid),"posts":n,"minPayout":MIN_PAYOUT})
            if u.path=="/api/rates":
                prices,source=live_rates(); return self.send_json({"prices":prices,"source":source,"ts":int(time.time()*1000)})
            if u.path in ("/","/index.html"):
                with open(os.path.join(HERE,"index.html"),"rb") as f: b=f.read()
                self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
                self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(b)))
                self.end_headers(); self.wfile.write(b); return
            self.send_json({"error":"not found"},404)
        finally: c.close()

    def do_POST(self): self._guard(self._post)
    def _post(self):
        u=urlparse(self.path); data=self.body()
        if not isinstance(data,dict): raise ValueError("JSON object expected")
        c=db()
        try:
            if u.path in ("/api/auth/register","/api/auth/login"):
                ip=self.ip(); now=int(time.time()*1000)
                hits=[t for t in _login_hits.get(ip,[]) if now-t<60000]; _login_hits[ip]=hits
                if len(hits)>=20: return self.send_json({"error":"too many attempts, wait a minute"},429)
                hits.append(now)
                if u.path.endswith("register"):
                    username=clean_str(data.get("username"),32); email=clean_str(data.get("email"),254).lower(); pw=str(data.get("password") or "")
                    if not re.match(r'^[A-Za-z0-9_.-]{3,32}$', username): return self.send_json({"error":"username: 3-32 letters, numbers, _ . -"},400)
                    if "@" not in email or len(email)<5: return self.send_json({"error":"valid email required"},400)
                    if len(pw)<8: return self.send_json({"error":"password must be at least 8 characters"},400)
                    if c.execute("SELECT 1 FROM users WHERE lower(username)=lower(?) OR lower(email)=lower(?)",(username,email)).fetchone():
                        return self.send_json({"error":"username or email already taken"},400)
                    salt,h=hash_pw(pw)
                    c.execute("BEGIN IMMEDIATE")
                    is_first=c.execute("SELECT COUNT(*) FROM users").fetchone()[0]==0
                    try:
                        c.execute("INSERT INTO users(username,email,pass_salt,pass_hash,is_admin,created) VALUES(?,?,?,?,?,?)",
                                  (username,email,salt,h,1 if is_first else 0,now))
                    except sqlite3.IntegrityError:
                        c.rollback(); return self.send_json({"error":"username or email already taken"},400)
                    uid=c.execute("SELECT last_insert_rowid()").fetchone()[0]; c.commit()
                    if is_first: self.claim_legacy(c, uid)
                    token=self.start_session(c, uid)
                    return self.send_json({"user":{"id":uid,"username":username,"is_admin":is_first}},201,cookie=self.session_cookie(token))
                ident=clean_str(data.get("identifier") or data.get("username") or data.get("email"),254).lower()
                row=c.execute("SELECT * FROM users WHERE lower(username)=? OR lower(email)=?",(ident,ident)).fetchone()
                if not row or not check_pw(str(data.get("password") or ""), row["pass_salt"], row["pass_hash"]):
                    return self.send_json({"error":"invalid login"},401)
                token=self.start_session(c,row["id"])
                return self.send_json({"user":{"id":row["id"],"username":row["username"],"is_admin":bool(row["is_admin"])}},cookie=self.session_cookie(token))
            if u.path=="/api/auth/logout":
                me=self.current_user(c)
                if me:
                    auth=self.headers.get("Authorization","")
                    tok=auth[7:] if auth.startswith("Bearer ") else ""
                    if not tok:
                        for part in self.headers.get("Cookie","").split(";"):
                            part=part.strip()
                            if part.startswith("vp_session="): tok=part.split("=",1)[1]
                    if tok: c.execute("DELETE FROM sessions WHERE token_hash=?",(hashlib.sha256(tok.encode()).hexdigest(),)); c.commit()
                return self.send_json({"ok":True},cookie="vp_session=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax")
            if u.path=="/api/posts":
                me=self.require_user(c)
                if not me: return
                title=clean_str(data.get("title"),200)
                if not title: return self.send_json({"error":"title required"},400)
                cat=data.get("cat") if data.get("cat") in RATES else "Lifestyle"
                kind=data.get("kind") if data.get("kind") in ("image","video","sponsor") else "image"
                aff_url=clean_str(data.get("aff_url"),500); cta_text=clean_str(data.get("cta_text"),30) or "Check price"
                try: aff_price=float(data.get("aff_price")) if data.get("aff_price") not in (None,"") else None
                except Exception: aff_price=None
                if aff_price is not None and not (0<=aff_price<=100000): aff_price=None
                if kind=="sponsor":
                    if not re.match(r'^https?://', aff_url): return self.send_json({"error":"sponsor posts need a valid product/affiliate link (https://...)"},400)
                else:
                    aff_url=None; aff_price=None
                img=clean_str(data.get("img"),2_000_000)
                pat=r'^(https?://|data:video/)' if kind=="video" else r'^(https?://|data:image/)'
                if img and not re.match(pat, img): img=""
                if not img:
                    img="https://test-videos.co.uk/vids/bigbuckbunny/mp4/h264/720/Big_Buck_Bunny_720_10s_1MB.mp4" if kind=="video" else None
                for _ in range(5):
                    pid="p"+secrets.token_hex(5)+str(int(time.time()))[-4:]
                    try:
                        c.execute("BEGIN IMMEDIATE")
                        c.execute("INSERT INTO posts(id,title,description,cat,img,owner_id,kind,created,aff_url,aff_price,cta_text,clicks) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                                  (pid,title,clean_str(data.get("description"),500),cat,img or f"https://picsum.photos/seed/{pid}/700/420",me["id"],kind,int(time.time()*1000),aff_url,aff_price,cta_text if kind=="sponsor" else None))
                        c.commit(); break
                    except sqlite3.IntegrityError: c.rollback()
                else: return self.send_json({"error":"could not allocate post id"},500)
                return self.send_json(dict(c.execute("SELECT * FROM posts WHERE id=?",(pid,)).fetchone()),201)
            if u.path=="/api/view-token":  # server-issued, single-use, bound to post+IP; required by /api/views
                pid=clean_str(data.get("id"),64)
                row=c.execute("SELECT kind FROM posts WHERE id=?",(pid,)).fetchone()
                if not row: return self.send_json({"error":"no such post"},404)
                now=int(time.time()*1000); ip=self.ip()
                thits=[t for t in _token_hits.get(ip,[]) if now-t<60000]; _token_hits[ip]=thits
                if len(thits)>=30: return self.send_json({"error":"too many view tokens, wait a minute"},429)
                thits.append(now)
                c.execute("DELETE FROM watch_tokens WHERE expires<?",(now,)); c.commit()
                me_tok=self.current_user(c)
                token=secrets.token_urlsafe(24)
                c.execute("INSERT INTO watch_tokens(token_hash,post_id,ip,user_id,kind,created,expires) VALUES(?,?,?,?,?,?,?)",
                          (hashlib.sha256(token.encode()).hexdigest(),pid,ip,me_tok["id"] if me_tok else None,
                           "video" if row["kind"]=="video" else "image",now,now+VIEW_TOKEN_TTL_MS))
                c.commit()
                return self.send_json({"token":token,"kind":"video" if row["kind"]=="video" else "image","expires":now+VIEW_TOKEN_TTL_MS},201)
            if u.path=="/api/watch-beacon":  # video progress evidence: server clock spans first->last beacon
                token=clean_str(data.get("token"),128)
                if not token: return self.send_json({"error":"token required"},400)
                try: pct=float(data.get("pct"))
                except Exception: return self.send_json({"error":"pct required"},400)
                pct=max(0.0,min(100.0,pct)); now=int(time.time()*1000); ip=self.ip()
                th=hashlib.sha256(token.encode()).hexdigest()
                row=c.execute("SELECT * FROM watch_tokens WHERE token_hash=?",(th,)).fetchone()
                if not row or row["ip"]!=ip or row["expires"]<now:
                    return self.send_json({"error":"invalid or expired token"},400)
                c.execute("UPDATE watch_tokens SET first_beacon=COALESCE(first_beacon,?),last_beacon=?,max_pct=MAX(max_pct,?),beacons=beacons+1 WHERE token_hash=?",
                          (now,now,pct,th)); c.commit()
                row=c.execute("SELECT * FROM watch_tokens WHERE token_hash=?",(th,)).fetchone()
                span=((row["last_beacon"] or now)-(row["first_beacon"] or now))/1000
                return self.send_json({"ok":True,"max_pct":row["max_pct"],"span_sec":round(span,1),"beacons":row["beacons"]})
            if u.path=="/api/views":  # public: viewers don't need accounts; earnings credit the post owner.
                # Fraud-resistant: requires a single-use server token (post+IP bound). Images need
                # >=VIEW_MIN_DWELL_SEC since token issue; videos need beacon evidence spanning
                # >=10s, or >=65% watched with >=5s of beacons. Per-post/IP cooldown + IP velocity cap.
                pid=clean_str(data.get("id"),64)
                c.execute("BEGIN IMMEDIATE")
                row=c.execute("SELECT * FROM posts WHERE id=?",(pid,)).fetchone()
                if not row: c.rollback(); return self.send_json({"error":"no such post"},404)
                me_view=self.current_user(c)
                if me_view and row["owner_id"] is not None and me_view["id"]==row["owner_id"]:
                    c.rollback(); return self.send_json({"counted":False,"own_post":True,"views":row["views"],"earned":round(row["earned"],4),"rate":RATES.get(row["cat"],0.02)})
                now=int(time.time()*1000); ip=self.ip()
                rate=RATES.get(row["cat"],0.02)
                token=clean_str(data.get("token"),128)
                th=hashlib.sha256(token.encode()).hexdigest() if token else ""
                trow=c.execute("SELECT * FROM watch_tokens WHERE token_hash=?",(th,)).fetchone() if th else None
                if not trow or trow["post_id"]!=pid or trow["ip"]!=ip or trow["expires"]<now:
                    c.rollback(); return self.send_json({"counted":False,"error":"valid view token required — get one from /api/view-token first"},400)
                if trow["kind"]=="video":
                    span=((trow["last_beacon"] or 0)-(trow["first_beacon"] or 0))/1000 if trow["first_beacon"] else 0
                    evidence_ok=(trow["max_pct"]>=65 and span>=5) or span>=10
                else:
                    evidence_ok=(now-trow["created"])/1000>=VIEW_MIN_DWELL_SEC
                if not evidence_ok:  # keep token: caller may finish watching/dwelling and retry
                    c.rollback(); return self.send_json({"counted":False,"error":"watch requirements not met yet","views":row["views"],"earned":round(row["earned"],4),"rate":rate},400)
                c.execute("DELETE FROM watch_tokens WHERE token_hash=?",(th,))  # single-use from here on
                hit=c.execute("SELECT t FROM hits WHERE postId=? AND ip=?",(pid,ip)).fetchone()
                if hit and now-hit[0]<VIEW_COOLDOWN_MS:
                    c.commit(); return self.send_json({"counted":False,"views":row["views"],"earned":round(row["earned"],4),"rate":rate})
                recent=c.execute("SELECT COUNT(*) FROM hits WHERE ip=? AND t>=?",(ip,now-60000)).fetchone()[0]
                if recent>=IP_VIEW_MAX_PER_MIN:
                    c.commit(); return self.send_json({"counted":False,"error":"view rate limit for this network","views":row["views"],"earned":round(row["earned"],4),"rate":rate})
                src=clean_str(data.get("src"),32).lower()
                if src not in SOURCES: src="other"
                c.execute("INSERT OR REPLACE INTO hits(postId,ip,t) VALUES(?,?,?)",(pid,ip,now))
                c.execute("UPDATE posts SET views=views+1, earned=earned+? WHERE id=?",(rate,pid))
                c.execute("INSERT INTO events(t,postId,title,cat,rate,src,user_id) VALUES(?,?,?,?,?,?,?)",(now,pid,row["title"],row["cat"],rate,src,row["owner_id"]))
                c.commit()
                row=dict(c.execute("SELECT * FROM posts WHERE id=?",(pid,)).fetchone())
                return self.send_json({"counted":True,"views":row["views"],"earned":round(row["earned"],4),"rate":rate})
            if u.path=="/api/posts/click":
                pid=clean_str(data.get("id"),64)
                c.execute("BEGIN IMMEDIATE")
                row=c.execute("SELECT kind,clicks FROM posts WHERE id=?",(pid,)).fetchone()
                if not row: c.rollback(); return self.send_json({"error":"no such post"},404)
                if row["kind"]!="sponsor": c.rollback(); return self.send_json({"error":"not a sponsor post"},400)
                now=int(time.time()*1000); ip=self.ip(); hitkey="click:"+pid
                hit=c.execute("SELECT t FROM hits WHERE postId=? AND ip=?",(hitkey,ip)).fetchone()
                if hit and now-hit[0]<60000:
                    c.rollback(); return self.send_json({"counted":False,"clicks":row["clicks"]})
                c.execute("INSERT OR REPLACE INTO hits(postId,ip,t) VALUES(?,?,?)",(hitkey,ip,now))
                c.execute("UPDATE posts SET clicks=clicks+1 WHERE id=?",(pid,)); c.commit()
                n=c.execute("SELECT clicks FROM posts WHERE id=?",(pid,)).fetchone()[0]
                return self.send_json({"counted":True,"clicks":n})
            if u.path=="/api/posts/like":
                me=self.require_user(c)
                if not me: return
                pid=clean_str(data.get("id"),64)
                if not c.execute("SELECT 1 FROM posts WHERE id=?",(pid,)).fetchone():
                    return self.send_json({"error":"no such post"},404)
                c.execute("BEGIN IMMEDIATE")
                if c.execute("SELECT 1 FROM likes WHERE user_id=? AND post_id=?",(me["id"],pid)).fetchone():
                    c.execute("DELETE FROM likes WHERE user_id=? AND post_id=?",(me["id"],pid)); liked=False
                else:
                    c.execute("INSERT INTO likes(user_id,post_id,created) VALUES(?,?,?)",(me["id"],pid,int(time.time()*1000))); liked=True
                c.commit()
                n=c.execute("SELECT COUNT(*) FROM likes WHERE post_id=?",(pid,)).fetchone()[0]
                return self.send_json({"liked":liked,"likes_count":n})
            if u.path=="/api/comments":
                me=self.require_user(c)
                if not me: return
                pid=clean_str(data.get("id"),64); body=clean_str(data.get("body"),500)
                if not body: return self.send_json({"error":"comment empty"},400)
                if not c.execute("SELECT 1 FROM posts WHERE id=?",(pid,)).fetchone():
                    return self.send_json({"error":"no such post"},404)
                c.execute("INSERT INTO comments(post_id,user_id,body,created) VALUES(?,?,?,?)",(pid,me["id"],body,int(time.time()*1000)))
                orow=c.execute("SELECT owner_id FROM posts WHERE id=?",(pid,)).fetchone()
                if orow and orow["owner_id"] and orow["owner_id"]!=me["id"]:
                    self.notify(c, orow["owner_id"], "comment", f"@{me['username']} commented on your post", pid)
                c.commit()
                return self.send_json({"ok":True},201)
            if u.path=="/api/follow":
                me=self.require_user(c)
                if not me: return
                try: target=int(data.get("user_id"))
                except Exception: return self.send_json({"error":"user_id required"},400)
                if target==me["id"]: return self.send_json({"error":"you cannot follow yourself"},400)
                if not c.execute("SELECT 1 FROM users WHERE id=?",(target,)).fetchone():
                    return self.send_json({"error":"no such user"},404)
                c.execute("BEGIN IMMEDIATE")
                if c.execute("SELECT 1 FROM follows WHERE follower_id=? AND followee_id=?",(me["id"],target)).fetchone():
                    c.execute("DELETE FROM follows WHERE follower_id=? AND followee_id=?",(me["id"],target)); following=False
                else:
                    c.execute("INSERT INTO follows(follower_id,followee_id,created) VALUES(?,?,?)",(me["id"],target,int(time.time()*1000))); following=True
                    self.notify(c, target, "follow", f"@{me['username']} started following you")
                c.commit()
                return self.send_json({"following":following})
            if u.path=="/api/notifications/read":
                me=self.require_user(c)
                if not me: return
                if data.get("id"):
                    try: nid=int(data.get("id"))
                    except Exception: return self.send_json({"error":"bad id"},400)
                    c.execute("UPDATE notifications SET is_read=1 WHERE id=? AND user_id=?",(nid,me["id"]))
                else:
                    c.execute("UPDATE notifications SET is_read=1 WHERE user_id=?",(me["id"],))
                c.commit()
                return self.send_json({"ok":True})
            if u.path=="/api/settings":
                me=self.require_user(c)
                if not me: return
                method=clean_str(data.get("method"),32).lower(); account=clean_str(data.get("account"),200)
                if method not in PAYOUT_METHODS: return self.send_json({"error":"unknown payout method"},400)
                if method in ADMIN_ONLY_METHODS and not me["is_admin"]: return self.send_json({"error":"DOGE payouts are operator-only"},403)
                if not account: return self.send_json({"error":"account info required"},400)
                if method.upper() in COINS and not re.match(WALLET_RE[method.upper()], account):
                    return self.send_json({"error":f"invalid {method.upper()} wallet address"},400)
                now=int(time.time()*1000); uid=me["id"]
                c.execute("BEGIN IMMEDIATE")
                for k,v in [("pay_method",method),("pay_account",account),(f"account_{method}",account)] + \
                           ([(f"wallet_{method.upper()}",account)] if method.upper() in COINS else []):
                    c.execute("INSERT OR REPLACE INTO settings(k,v,updated) VALUES(?,?,?)",(f"{uid}:{k}",v,now))
                c.commit()
                return self.send_json({"ok":True,"method":method,"account":account})
            if u.path=="/api/payouts/action":
                me=self.require_user(c)
                if not me: return
                prow_id=data.get("id")
                try: prow_id=int(prow_id)
                except Exception: return self.send_json({"error":"payout id required"},400)
                action=clean_str(data.get("action"),16).lower()
                row=c.execute("SELECT * FROM payouts WHERE id=?",(prow_id,)).fetchone()
                if not row: return self.send_json({"error":"no such payout"},404)
                if not me["is_admin"]:
                    return self.send_json({"error":"admin only: the operator sends and confirms payouts"},403)
                if not row["coin"]:
                    return self.send_json({"error":"the confirmation timer applies to crypto payouts only"},400)
                if action=="send":
                    tx=clean_str(data.get("tx_hash"),256)
                    if not re.match(r'^[A-Za-z0-9]{32,128}$', tx): return self.send_json({"error":"enter a valid transaction hash"},400)
                    if not str(row["status"]).startswith("requested"): return self.send_json({"error":"this payout was already sent"},400)
                    eta=BLOCK_SEC.get(row["coin"],60)
                    c.execute("UPDATE payouts SET status='confirming', tx_hash=?, sent_at=?, eta_sec=? WHERE id=?",
                              (tx,int(time.time()*1000),eta,prow_id))
                    if row["user_id"]!=me["id"]: self.notify(c,row["user_id"],"payout",f"Your {row['coin']} payout is on its way — confirming now")
                    c.commit()
                    return self.send_json({"ok":True,"status":"confirming","eta_sec":eta,"coin":row["coin"]})
                if action=="confirm":
                    if row["status"]!="confirming": return self.send_json({"error":"cannot confirm before sending"},400)
                    c.execute("UPDATE payouts SET status='confirmed', confirmed_at=? WHERE id=?",(int(time.time()*1000),prow_id))
                    if row["user_id"]!=me["id"]: self.notify(c,row["user_id"],"payout",f"Your {row['coin']} payout is confirmed on the blockchain")
                    c.commit()
                    return self.send_json({"ok":True,"status":"confirmed"})
                return self.send_json({"error":"action must be send or confirm"},400)
            if u.path=="/api/withdraw":
                me=self.require_user(c)
                if not me: return
                uid=me["id"]
                method=clean_str(data.get("method"),32).lower() or "paypal"
                if method not in PAYOUT_METHODS: return self.send_json({"error":"unknown payout method"},400)
                if method in ADMIN_ONLY_METHODS and not me["is_admin"]: return self.send_json({"error":"DOGE payouts are operator-only"},403)
                coin=None; wallet=None; crypto_amount=None; email=clean_str(data.get("email"),254)
                if method.upper() in COINS:
                    coin=method.upper()
                    wallet=clean_str(data.get("wallet"),128) or self.setting(c,uid,f"wallet_{coin}") or self.setting(c,uid,f"account_{method}") or ""
                    if not re.match(WALLET_RE[coin], wallet):
                        return self.send_json({"error":f"add a valid {coin} wallet first"},400)
                else:
                    wallet=clean_str(data.get("account"),200)
                    if not wallet and method!="paypal": wallet=self.setting(c,uid,f"account_{method}") or ""
                    if not wallet: wallet=clean_str(data.get("email"),254)
                    if not wallet: wallet=self.setting(c,uid,f"account_{method}") or ""
                    if not wallet:
                        return self.send_json({"error":f"add your {method} info in the Ways to Pay section first"},400)
                    email=email or wallet
                prices_txn, rate_source = live_rates() if coin else ({}, None)
                c.execute("BEGIN IMMEDIATE")
                available=self.available_for(c,uid)
                if available<MIN_PAYOUT:
                    c.rollback(); return self.send_json({"error":f"need {MIN_PAYOUT-available:.2f} more"},400)
                if coin:
                    crypto_amount=round(available/prices_txn[coin],8)
                    status=f"requested - send {crypto_amount} {coin} to wallet"
                else:
                    status=f"requested - send via {method} to {wallet}"
                external_id=f"VP-{int(time.time()*1000)}-{secrets.token_hex(3)}"
                provider=None; provider_id=provider_status=provider_error=None; amount_cop=None
                cur=c.execute("INSERT INTO payouts(t,email,amount,status,method,coin,wallet,crypto_amount,provider,external_id,user_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (int(time.time()*1000),email or wallet,available,status,method,coin,wallet,crypto_amount,provider,external_id,uid))
                payout_id=cur.lastrowid
                c.commit()
                return self.send_json({"ok":True,"id":payout_id,"amount":available,"email":email,"method":method,"coin":coin,"crypto_amount":crypto_amount,"usd_price":(prices_txn.get(coin) if coin else None),"rate_source":rate_source,"wallet":wallet,"provider":provider,"provider_id":provider_id,"provider_status":provider_status,"provider_error":provider_error,"amount_cop":amount_cop,"external_id":external_id})
            self.send_json({"error":"not found"},404)
        finally: c.close()

    def do_DELETE(self): self._guard(self._del)
    def _del(self):
        pid=clean_str(parse_qs(urlparse(self.path).query).get("id",[""])[0],64)
        c=db()
        try:
            me=self.require_user(c)
            if not me: return
            if urlparse(self.path).path=="/api/comments":
                cid=clean_str(parse_qs(urlparse(self.path).query).get("id",[""])[0],32)
                try: cid=int(cid)
                except Exception: return self.send_json({"error":"comment id required"},400)
                cm=c.execute("SELECT user_id,post_id FROM comments WHERE id=?",(cid,)).fetchone()
                if not cm: return self.send_json({"error":"no such comment"},404)
                post=c.execute("SELECT owner_id FROM posts WHERE id=?",(cm["post_id"],)).fetchone()
                if cm["user_id"]!=me["id"] and not me["is_admin"] and not (post and post["owner_id"]==me["id"]):
                    return self.send_json({"error":"only the comment author, post owner or admin can delete"},403)
                c.execute("DELETE FROM comments WHERE id=?",(cid,)); c.commit()
                return self.send_json({"ok":True})
            row=c.execute("SELECT owner_id FROM posts WHERE id=?",(pid,)).fetchone()
            if not row: return self.send_json({"error":"no such post"},404)
            if row["owner_id"]!=me["id"] and not me["is_admin"]:
                return self.send_json({"error":"only the post owner (or admin) can delete this"},403)
            c.execute("DELETE FROM posts WHERE id=?",(pid,))
            c.execute("DELETE FROM hits WHERE postId=?",(pid,))
            c.execute("DELETE FROM likes WHERE post_id=?",(pid,))
            c.execute("DELETE FROM comments WHERE post_id=?",(pid,)); c.commit()
            self.send_json({"ok":True})
        finally: c.close()

# ---------- free persistence: sync SQLite DB to a private GitHub repo ----------
GH_TOKEN = os.environ.get("GH_DB_TOKEN","")
GH_REPO = os.environ.get("GH_DB_REPO","Legoman910/viewpay-db")
GH_PATH = "viewpay.db.gz.b64"
def _gh_api(method, path, data=None):
    req=urllib.request.Request("https://api.github.com"+path,
        data=json.dumps(data).encode() if data is not None else None, method=method,
        headers={"Authorization":"Bearer "+GH_TOKEN,"Accept":"application/vnd.github+json",
                 "Content-Type":"application/json","User-Agent":"viewpay-db-sync"})
    with urllib.request.urlopen(req, timeout=30) as r:
        b=r.read(); return json.loads(b) if b else {}
def _local_user_count():
    try:
        c=sqlite3.connect(DB); n=c.execute("SELECT COUNT(*) FROM users").fetchone()[0]; c.close(); return n
    except Exception: return 0
def restore_from_github():
    """On boot (ephemeral disk): if remote DB exists and local has no users, restore it."""
    if not GH_TOKEN: return
    try:
        # contents API returns empty "content" for files >1MB: use its signed download_url
        meta=_gh_api("GET", f"/repos/{GH_REPO}/contents/{GH_PATH}")
        with urllib.request.urlopen(meta["download_url"], timeout=60) as r: blob=r.read()
        try: raw=gzip.decompress(blob)  # repo file stores raw gzip (contents API decodes our b64 on PUT)
        except Exception: raw=gzip.decompress(base64.b64decode(blob))
        if not raw.startswith(b"SQLite format 3\x00"): raise ValueError("downloaded snapshot is not a SQLite database")
        if _local_user_count()==0:
            tmp=DB+".restore"; open(tmp,"wb").write(raw); os.replace(tmp,DB)
            print("db-sync: restored database from GitHub", flush=True)
    except Exception as e:
        print("db-sync: restore skipped:", str(e)[:160], flush=True)
_last_hash=[None]
def sync_to_github():
    if not GH_TOKEN: return
    if _local_user_count()==0: return  # never overwrite a good remote snapshot with an empty DB
    try:
        db().close()  # ensure schema exists before snapshot
        snap=DB+".snap"  # same dir as DB (writable); /tmp may not be on Android
        s1=sqlite3.connect(DB); d1=sqlite3.connect(snap); s1.backup(d1); d1.execute("VACUUM"); d1.commit(); d1.close(); s1.close()
        data=open(snap,"rb").read(); os.remove(snap)
        b64=base64.b64encode(gzip.compress(data)).decode()
        h=hashlib.sha256(b64.encode()).hexdigest()
        if h==_last_hash[0]: return
        sha=None
        try: sha=_gh_api("GET", f"/repos/{GH_REPO}/contents/{GH_PATH}").get("sha")
        except Exception: pass
        payload={"message":f"db sync {int(time.time())}","content":b64}
        if sha: payload["sha"]=sha
        _gh_api("PUT", f"/repos/{GH_REPO}/contents/{GH_PATH}", payload)
        _last_hash[0]=h; print("db-sync: pushed snapshot to GitHub", flush=True)
    except Exception as e:
        print("db-sync: push failed:", str(e)[:200], flush=True)
def sync_loop():
    interval=int(os.environ.get("GH_SYNC_SEC","60"))
    while True:
        sync_to_github(); time.sleep(interval)

if __name__=="__main__":
    if len(sys.argv)>=4 and sys.argv[1]=="reset-password":
        # operator recovery: python3 server.py reset-password <username> <new-password>
        _c=db(); _u=clean_str(sys.argv[2],254).lower()
        _row=_c.execute("SELECT id FROM users WHERE lower(username)=lower(?)",(_u,)).fetchone()
        if not _row: print("user not found"); sys.exit(1)
        if len(sys.argv[3])<8: print("password must be at least 8 characters"); sys.exit(1)
        _salt,_h=hash_pw(sys.argv[3]); _now=int(time.time()*1000)
        _c.execute("BEGIN IMMEDIATE")
        _c.execute("UPDATE users SET pass_salt=?,pass_hash=? WHERE id=?",(_salt,_h,_row["id"]))
        _c.execute("DELETE FROM sessions WHERE user_id=?",(_row["id"],)); _c.commit(); _c.close()
        print(f"password reset for {_u} (existing sessions revoked)"); sys.exit(0)
    host=os.environ.get("HOST","").strip()
    if not host: host="0.0.0.0" if os.environ.get("RENDER") else "127.0.0.1"  # Render injects RENDER=true; deploys must bind 0.0.0.0 even if HOST env arrives late
    port=int(os.environ.get("PORT","8000"))
    restore_from_github()
    if GH_TOKEN: threading.Thread(target=sync_loop, daemon=True).start()
    print(f"ViewPay v3 (accounts) running at http://{host}:{port} (db: {DB})")
    ThreadingHTTPServer((host,port),H).serve_forever()
