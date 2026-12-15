# ViewPay — real backend version

Post → share link on social media → every view is counted **on the server** and adds earnings.
Works across devices: a view from anyone's phone updates the one shared dashboard/database.

## Run
```
python3 viewpay-app/server.py          # add PORT=9000 to use another port
```
Open http://localhost:8000 — create a post, copy its link, open it (that's a paid view).

## How it works
- `server.py` — stdlib-only Python server + SQLite (`viewpay.db`, auto-created).
- `POST /api/views {id}` — increments views/earnings server-side. Anti-spam: 1 paid view
  per post per IP per 60s. Every paid view is written to the `events` ledger table.
- `GET /api/posts`, `POST /api/posts`, `DELETE /api/posts?id=` — CRUD for posts.
- `GET /api/stats`, `GET /api/events` — dashboard numbers + ledger.
- `POST /api/withdraw` — records a payout request (status in `payouts` table) once
  earnings reach $10; you then send it manually via PayPal to `CONFIG.PAYPAL_EMAIL`.

## Put it online (so social-media clicks can reach it)
Any host that runs Python works, e.g. Render / Railway / a VPS:
```
pip install nothing  # stdlib only, no dependencies
python3 server.py    # platform sets PORT
```
Note: free dynos can have ephemeral disks — `viewpay.db` may reset on redeploy.
For permanence, mount a persistent disk or swap SQLite for Postgres later.

## Real ad money (AdSense)
1. Apply at google.com/adsense and get approved.
2. Set `CONFIG.ADSENSE_CLIENT = "ca-pub-..."` and your real slot IDs in `CONFIG.AD_SLOTS`
   in `index.html`. The dashed AD boxes turn into live ads automatically.
3. Advertisers pay you per impression/click — this funds the per-view payouts.
   Tune `RATES` in `server.py` to your real CPM (good niches: $20–$50 per 1,000 views).

## Test the whole loop in 30 seconds
```
curl localhost:8000/api/stats
curl -X POST localhost:8000/api/views -d '{"id":"seed1"}' -H 'Content-Type: application/json'
curl localhost:8000/api/stats        # views +1, earned +0.04 (Tech rate)
```

## Crypto withdrawals
Payout panel now offers **PayPal or Crypto** (BTC, ETH, USDT ERC-20, SOL).
- `GET /api/rates` fetches live USD prices from CoinGecko (60s cache, labeled fallback if offline).
- `POST /api/withdraw {method:"crypto", coin, wallet}` — wallet format is validated per coin,
  the USD→crypto amount is computed **server-side** from the live price, and the claimed
  balance can't be double-withdrawn (same protection as PayPal).
- Your wallet is remembered per coin in the browser; set `CONFIG.CRYPTO_WALLETS` in
  `index.html` to pre-fill your own receiving addresses.

## Crypto payouts (manual send, timer-tracked)
Withdrawals are crypto-only (BTC, ETH, USDT, SOL, LTC, XRP): the exact crypto amount
is computed server-side from live rates and recorded against the user's saved wallet.
The actual send happens from the owner's exchange/wallet; recording the tx hash via
POST /api/payouts/action (action=send) starts the confirmation timer, and action=confirm
marks it confirmed. No API secrets are required by the app.
