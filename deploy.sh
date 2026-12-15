#!/usr/bin/env bash
# ViewPay one-command GitHub deploy. Run after signing in with:  gh auth login
set -euo pipefail
cd "$(dirname "$0")"
command -v gh >/dev/null || { echo "Install GitHub CLI first: pkg install gh (Termux)"; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "Not signed in. Run: gh auth login   (choose GitHub.com > HTTPS > Login with a web browser, then open the URL it prints and enter the code)"; exit 1; }
REPO="${1:-viewpay}"
if gh repo view "$REPO" >/dev/null 2>&1; then
  git remote get-url origin >/dev/null 2>&1 || git remote add origin "$(gh repo view "$REPO" --json url -q .url).git"
  git push -u origin master
else
  gh repo create "$REPO" --public --source=. --remote=origin --push
fi
echo "Pushed. Now: render.com -> sign in with GitHub -> New + -> Blueprint -> pick '$REPO' -> Apply"
echo "Live URL will be https://viewpay-xxxx.onrender.com — create your account there first."
