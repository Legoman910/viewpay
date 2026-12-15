# Put ViewPay online (so social-media clicks can reach it)

The app is one Python file + one HTML file, stdlib only (no pip installs).

## Option A — Render (free, HTTPS included)
1. Push the `viewpay-app/` folder to a GitHub repo.
2. render.com → New → Blueprint → pick the repo (it reads `render.yaml`).
3. Deploy. You get `https://viewpay-xxxx.onrender.com` with HTTPS.
4. **Persistence warning:** the free plan's disk is ephemeral — `viewpay.db`
   (users, posts, earnings) resets on redeploy unless you attach a paid disk
   and set `DATA_DIR` to its mount path (see render.yaml comment).
5. Set secrets in the Render dashboard env vars:
   - `ONEPAY_TOKEN=sk_live_...` (enables real OnePay auto-pay)
   - optional `ONEPAY_WEBHOOK_SECRET=...`

## Option B — Any Docker host (Railway, Fly.io, a VPS)
    docker build -t viewpay .
    docker run -d -p 8000:8000 -v viewpay-data:/data -e ONEPAY_TOKEN=sk_live_... viewpay
The `/data` volume keeps the SQLite database across restarts.

## Option C — Your own server / Termux tunnel (quick test only)
    python3 server.py        # listens on $PORT (default 8000)
Expose it with a tunnel (e.g. Cloudflare Tunnel) for a public HTTPS URL.
Fine for testing with your own accounts; not for real payouts at scale.

## After deploying
1. Open the URL and **create your account first** (first user = admin).
2. Point OnePay's cashout webhook at `https://YOUR-DOMAIN/api/webhooks/onepay`.
3. Share post links (`?p=...&src=tiktok`) on social media.
Health check: `GET /api/health` → `{"ok": true, "service": "viewpay"}`.
