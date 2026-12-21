#!/usr/bin/env python3
"""Integration tests for ViewPay server.py (stdlib only).

Spawns server.py against a throwaway DATA_DIR database, so tests never
touch the real viewpay.db. Run: python3 -m unittest tests.test_api -v
(or simply: python3 tests/test_api.py)
"""
import http.cookiejar
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Client:
    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method)
        if data:
            r.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(r, timeout=15) as resp:
                raw = resp.read().decode()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"raw": raw}

    def get(self, p):
        return self.req("GET", p)

    def post(self, p, b=None):
        return self.req("POST", p, b if b is not None else {})

    def delete(self, p):
        return self.req("DELETE", p)


class ViewPayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="viewpay-test-")
        cls.port = free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        env = dict(os.environ)
        env.pop("GH_DB_TOKEN", None)  # never sync test DB to GitHub
        env.update({"DATA_DIR": cls.tmp, "PORT": str(cls.port),
                    "PYTHONUNBUFFERED": "1"})
        env.pop("HOST", None)
        cls.log = open(os.path.join(cls.tmp, "server.log"), "w+")
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "server.py")],
            cwd=ROOT, env=env, stdout=cls.log, stderr=cls.log)
        cls.anon = Client(cls.base)
        cls.admin = Client(cls.base)
        cls.bob = Client(cls.base)
        cls.carol = Client(cls.base)
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if cls.anon.get("/api/health")[0] == 200:
                    break
            except Exception:
                pass
            time.sleep(0.3)
        else:
            raise RuntimeError("server did not start; see test temp log")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except Exception:
            cls.proc.kill()
        cls.log.close()

    # numbered so unittest's alphabetical order matches the scenario flow
    def test_01_health_and_frontend(self):
        code, body = self.anon.get("/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        with urllib.request.urlopen(self.base + "/", timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertIn(b"ViewPay", r.read())

    def test_02_public_posts_seeded(self):
        code, posts = self.anon.get("/api/posts")
        self.assertEqual(code, 200)
        ids = {p["id"] for p in posts}
        self.assertTrue({"seed1", "seed2", "seed3", "seed4", "seed5"} <= ids)

    def test_03_stats_requires_login(self):
        code, _ = self.anon.get("/api/stats")
        self.assertEqual(code, 401)

    def test_04_register_validation(self):
        code, _ = self.admin.post("/api/auth/register",
            {"username": "admin1", "email": "a@example.com", "password": "short"})
        self.assertEqual(code, 400)
        code, _ = self.admin.post("/api/auth/register",
            {"username": "x", "email": "a@example.com", "password": "longenough1"})
        self.assertEqual(code, 400)

    def test_05_register_first_user_is_admin(self):
        code, body = self.admin.post("/api/auth/register",
            {"username": "admin1", "email": "a@example.com", "password": "longenough1"})
        self.assertEqual(code, 201, body)
        self.assertTrue(body["user"]["is_admin"])
        type(self).admin_id = body["user"]["id"]
        code, me = self.admin.get("/api/auth/me")
        self.assertEqual(code, 200)
        self.assertEqual(me["user"]["username"], "admin1")

    def test_06_register_second_user_not_admin(self):
        code, body = self.bob.post("/api/auth/register",
            {"username": "bob", "email": "b@example.com", "password": "longenough1"})
        self.assertEqual(code, 201, body)
        self.assertFalse(body["user"]["is_admin"])
        type(self).bob_id = body["user"]["id"]

    def test_07_login_wrong_and_right(self):
        c = Client(self.base)
        code, _ = c.post("/api/auth/login",
            {"identifier": "b@example.com", "password": "wrongpassword"})
        self.assertEqual(code, 401)
        code, body = c.post("/api/auth/login",
            {"identifier": "b@example.com", "password": "longenough1"})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["user"]["username"], "bob")

    def test_08_create_post_requires_auth_and_works(self):
        code, _ = self.anon.post("/api/posts", {"title": "anon post"})
        self.assertEqual(code, 401)
        code, body = self.admin.post("/api/posts",
            {"title": "Test Post Alpha", "description": "hello", "cat": "Tech"})
        self.assertEqual(code, 201, body)
        type(self).post_id = body["id"]
        code, posts = self.anon.get("/api/posts?q=Alpha")
        self.assertEqual([p["id"] for p in posts], [type(self).post_id])

    def test_09_sponsor_post_needs_url_and_clicks_count(self):
        code, _ = self.admin.post("/api/posts",
            {"title": "Sponsored Thing", "kind": "sponsor", "cat": "Reviews/Deals"})
        self.assertEqual(code, 400)
        code, body = self.admin.post("/api/posts",
            {"title": "Sponsored Thing", "kind": "sponsor", "cat": "Reviews/Deals",
             "aff_url": "https://example.com/product", "cta_text": "Buy now"})
        self.assertEqual(code, 201, body)
        type(self).sponsor_id = body["id"]
        code, r1 = self.anon.post("/api/posts/click", {"id": type(self).sponsor_id})
        self.assertEqual((code, r1["counted"], r1["clicks"]), (200, True, 1))
        code, r2 = self.anon.post("/api/posts/click", {"id": type(self).sponsor_id})
        self.assertEqual((code, r2["counted"]), (200, False))  # 60s anti-spam/IP

    def test_10_view_counts_once_per_ip(self):
        # fraud check 1: bare POST without a server token is rejected
        code, r = self.bob.post("/api/views", {"id": type(self).post_id, "src": "tiktok"})
        self.assertEqual(code, 400, r)
        self.assertFalse(r["counted"])
        # fraud check 2: token used instantly fails the minimum-dwell requirement
        code, tok = self.bob.post("/api/view-token", {"id": type(self).post_id, "src": "tiktok"})
        self.assertEqual(code, 201, tok)
        code, r = self.bob.post("/api/views", {"id": type(self).post_id, "token": tok["token"]})
        self.assertEqual(code, 400, r)
        time.sleep(3.2)  # VIEW_MIN_DWELL_SEC=3
        code, r = self.bob.post("/api/views", {"id": type(self).post_id, "token": tok["token"]})
        self.assertEqual(code, 200, r)
        self.assertTrue(r["counted"])
        self.assertEqual(r["views"], 1)
        self.assertGreater(r["rate"], 0)
        # fraud check 3: tokens are single-use
        code, r = self.bob.post("/api/views", {"id": type(self).post_id, "token": tok["token"]})
        self.assertEqual(code, 400, r)
        # fraud check 4: fresh token+ dwell still blocked by per-post/IP cooldown (5 min)
        code, tok2 = self.bob.post("/api/view-token", {"id": type(self).post_id})
        time.sleep(3.2)
        code, r2 = self.bob.post("/api/views", {"id": type(self).post_id, "token": tok2["token"]})
        self.assertEqual(code, 200, r2)
        self.assertFalse(r2["counted"])

    def test_11_own_post_view_not_paid(self):
        code, r = self.admin.post("/api/views", {"id": type(self).post_id})
        self.assertEqual(code, 200)
        self.assertTrue(r.get("own_post"))

    def test_12_view_unknown_post_404(self):
        code, _ = self.bob.post("/api/views", {"id": "no-such-post"})
        self.assertEqual(code, 404)

    def test_13_like_toggle(self):
        code, r = self.bob.post("/api/posts/like", {"id": type(self).post_id})
        self.assertEqual((code, r["liked"], r["likes_count"]), (200, True, 1))
        code, r = self.bob.post("/api/posts/like", {"id": type(self).post_id})
        self.assertEqual((code, r["liked"], r["likes_count"]), (200, False, 0))

    def test_14_comment_and_notification(self):
        code, _ = self.bob.post("/api/comments",
            {"id": type(self).post_id, "body": "nice post!"})
        self.assertEqual(code, 201)
        code, comments = self.anon.get(f"/api/comments?id={type(self).post_id}")
        self.assertEqual(len(comments), 1)
        type(self).comment_id = comments[0]["id"]
        code, notifs = self.admin.get("/api/notifications")
        self.assertGreaterEqual(notifs["unread"], 1)
        # third party cannot delete bob's comment
        self.carol.post("/api/auth/register",
            {"username": "carol", "email": "c@example.com", "password": "longenough1"})
        code, _ = self.carol.delete(f"/api/comments?id={type(self).comment_id}")
        self.assertEqual(code, 403)
        code, _ = self.bob.delete(f"/api/comments?id={type(self).comment_id}")
        self.assertEqual(code, 200)

    def test_15_follow_and_profile(self):
        code, r = self.bob.post("/api/follow", {"user_id": type(self).admin_id})
        self.assertEqual((code, r["following"]), (200, True))
        code, prof = self.bob.get(f"/api/profile?user_id={type(self).admin_id}")
        self.assertEqual(code, 200)
        self.assertTrue(prof["following"])
        self.assertEqual(prof["stats"]["followers"], 1)

    def test_16_wallet_validation_and_withdraw_flow(self):
        code, _ = self.bob.post("/api/settings",
            {"method": "btc", "account": "not-a-wallet"})
        self.assertEqual(code, 400)
        valid_btc = "bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh"
        code, _ = self.bob.post("/api/settings",
            {"method": "btc", "account": valid_btc})
        self.assertEqual(code, 200)
        # below $0.50 minimum: bob has earned nothing yet
        code, body = self.bob.post("/api/withdraw", {"method": "btc"})
        self.assertEqual(code, 400, body)
        # seed $1.00 of earnings directly in the test DB, then withdraw works once
        db = sqlite3.connect(os.path.join(type(self).tmp, "viewpay.db"))
        db.execute("INSERT INTO events(t,postId,title,cat,rate,src,user_id) "
                   "VALUES(?,?,?,?,?,?,?)",
                   (int(time.time() * 1000), type(self).post_id, "seeded",
                    "Tech", 1.0, "direct", type(self).bob_id))
        db.commit()
        db.close()
        code, body = self.bob.post("/api/withdraw", {"method": "btc"})
        self.assertEqual(code, 200, body)
        type(self).payout_id = body["id"]
        self.assertEqual(body["amount"], 1.0)
        self.assertGreater(body["crypto_amount"], 0)
        code, body = self.bob.post("/api/withdraw", {"method": "btc"})
        self.assertEqual(code, 400, body)  # cannot double-withdraw

    def test_17_admin_users_endpoint(self):
        code, _ = self.bob.get("/api/admin/users")
        self.assertEqual(code, 403)
        code, users = self.admin.get("/api/admin/users")
        self.assertEqual(code, 200)
        self.assertEqual({u["username"] for u in users},
                         {"admin1", "bob", "carol"})

    def test_18_rates_endpoint(self):
        code, body = self.anon.get("/api/rates")
        self.assertEqual(code, 200)
        self.assertIn("BTC", body["prices"])
        self.assertIn("DOGE", body["prices"])
        self.assertGreater(body["prices"]["BTC"], 0)

    def test_19_delete_post_permissions(self):
        code, _ = self.bob.delete(f"/api/posts?id={type(self).post_id}")
        self.assertEqual(code, 403)
        code, _ = self.admin.delete(f"/api/posts?id={type(self).sponsor_id}")
        self.assertEqual(code, 200)
        code, posts = self.anon.get("/api/posts?q=Sponsored")
        self.assertEqual(posts, [])

    def test_21_payout_action_admin_only(self):
        pid = type(self).payout_id
        tx = "a" * 64
        code, _ = self.bob.post("/api/payouts/action",
                                {"id": pid, "action": "send", "tx_hash": tx})
        self.assertEqual(code, 403)  # payout owner cannot fake-send their own payout
        code, body = self.admin.post("/api/payouts/action",
                                     {"id": pid, "action": "send", "tx_hash": tx})
        self.assertEqual((code, body["status"]), (200, "confirming"))
        code, _ = self.bob.post("/api/payouts/action", {"id": pid, "action": "confirm"})
        self.assertEqual(code, 403)
        code, body = self.admin.post("/api/payouts/action", {"id": pid, "action": "confirm"})
        self.assertEqual((code, body["status"]), (200, "confirmed"))
        code, _ = self.admin.post("/api/payouts/action",
                                  {"id": pid, "action": "send", "tx_hash": tx})
        self.assertEqual(code, 400)  # already sent

    def test_22_video_view_needs_beacon_evidence(self):
        # seed4 is a video post owned by admin; bob watching it pays admin
        code, tok = self.bob.post("/api/view-token", {"id": "seed4"})
        self.assertEqual(code, 201, tok)
        self.assertEqual(tok["kind"], "video")
        code, r = self.bob.post("/api/views", {"id": "seed4", "token": tok["token"]})
        self.assertEqual(code, 400, r)  # no beacons yet
        code, b = self.bob.post("/api/watch-beacon", {"token": tok["token"], "pct": 70, "played": 6})
        self.assertEqual(code, 200, b)
        code, r = self.bob.post("/api/views", {"id": "seed4", "token": tok["token"]})
        self.assertEqual(code, 400, r)  # 70% claimed but 0s span: instant claim rejected
        time.sleep(5.2)  # beacon span must reach >=5s for the 65% path
        code, b = self.bob.post("/api/watch-beacon", {"token": tok["token"], "pct": 70, "played": 7})
        self.assertEqual(code, 200, b)
        self.assertGreaterEqual(b["span_sec"], 5)
        code, r = self.bob.post("/api/views", {"id": "seed4", "token": tok["token"]})
        self.assertEqual(code, 200, r)
        self.assertTrue(r["counted"])

    def test_23_doge_is_admin_only(self):
        doge_addr = "D" + "1" * 33  # valid-format Dogecoin address (34 chars, base58)
        # non-admin cannot save a DOGE wallet or withdraw in DOGE
        code, _ = self.bob.post("/api/settings", {"method": "doge", "account": doge_addr})
        self.assertEqual(code, 403)
        code, _ = self.bob.post("/api/withdraw", {"method": "doge", "wallet": doge_addr})
        self.assertEqual(code, 403)
        # admin wallet validation still applies
        code, _ = self.admin.post("/api/settings", {"method": "doge", "account": "X123notdoge"})
        self.assertEqual(code, 400)
        code, _ = self.admin.post("/api/settings", {"method": "doge", "account": doge_addr})
        self.assertEqual(code, 200)
        # seed $1.00 earnings for admin, then withdraw as DOGE using the saved wallet
        db = sqlite3.connect(os.path.join(type(self).tmp, "viewpay.db"))
        db.execute("INSERT INTO events(t,postId,title,cat,rate,src,user_id) "
                   "VALUES(?,?,?,?,?,?,?)",
                   (int(time.time() * 1000), type(self).post_id, "seeded",
                    "Tech", 1.0, "direct", type(self).admin_id))
        db.commit()
        db.close()
        code, body = self.admin.post("/api/withdraw", {"method": "doge"})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["coin"], "DOGE")
        self.assertEqual(body["wallet"], doge_addr)
        self.assertGreater(body["crypto_amount"], 0)
        self.assertGreater(body["usd_price"], 0)
        self.assertIn(body["rate_source"], ("coingecko", "kraken", "cache", "fallback-stale"))
        # operator send/confirm flow works, with the 60s DOGE block-time estimate
        doge_payout_id = body["id"]
        code, body = self.admin.post("/api/payouts/action",
                                     {"id": doge_payout_id, "action": "send", "tx_hash": "b" * 64})
        self.assertEqual((code, body["status"], body["eta_sec"]), (200, "confirming", 60))
        code, body = self.admin.post("/api/payouts/action",
                                     {"id": doge_payout_id, "action": "confirm"})
        self.assertEqual((code, body["status"]), (200, "confirmed"))

    def test_20_logout_revokes_session(self):
        c = Client(self.base)
        c.post("/api/auth/login",
               {"identifier": "carol", "password": "longenough1"})
        self.assertEqual(c.get("/api/auth/me")[1]["user"]["username"], "carol")
        c.post("/api/auth/logout")
        self.assertIsNone(c.get("/api/auth/me")[1]["user"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
