#!/usr/bin/env bash
# Builds the Flatpak and writes a signed, static OSTree repository for GitHub Pages into release/site/.
# It never pushes: run the printed command yourself.
set -euo pipefail

: "${GPG_KEY:?Set GPG_KEY to the fingerprint of the signing key}"
BASE_URL=${BASE_URL:-https://nord1441.github.io/flatpak}
REMOTE=${REMOTE:-git@github.com:nord1441/flatpak.git}
APP_ID=uk.nordtek.CharacterChat
BRANCH=stable

cd "$(dirname "$0")/.."
out=${OUT_DIR:-release}
repo=$out/repo
site=$out/site

gpg --list-secret-keys "$GPG_KEY" >/dev/null

flatpak run org.flatpak.Builder --user --force-clean --install-deps-from=flathub \
  --default-branch="$BRANCH" --repo="$repo" "$out/build-dir" "$APP_ID.yml"

# Signing runs on the host so the build sandbox never needs the secret key.
flatpak build-sign "$repo" --gpg-sign="$GPG_KEY"
flatpak build-update-repo "$repo" --gpg-sign="$GPG_KEY" --title="Character Chat" \
  --default-branch="$BRANCH" --generate-static-deltas --prune --prune-depth=2

rm -rf "$site"
mkdir -p "$site"
cp -a "$repo" "$site/repo"
rm -rf "$site/repo/tmp" "$site/repo/state" "$site/repo/.lock"
touch "$site/.nojekyll"
key=$(gpg --export "$GPG_KEY" | base64 -w0)

cat > "$site/CharacterChat.flatpakref" <<REF
[Flatpak Ref]
Name=$APP_ID
Branch=$BRANCH
Title=Character Chat
Url=$BASE_URL/repo/
SuggestRemoteName=nordtek
IsRuntime=false
RuntimeRepo=https://dl.flathub.org/repo/flathub.flatpakrepo
GPGKey=$key
REF

cat > "$site/nordtek.flatpakrepo" <<REF
[Flatpak Repo]
Title=nordtek
Url=$BASE_URL/repo/
Homepage=$BASE_URL/
DefaultBranch=$BRANCH
GPGKey=$key
REF

cat > "$site/index.html" <<HTML
<!DOCTYPE html>
<html lang="ja">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Character Chat for Linux</title>
<h1>Character Chat for Linux</h1>
<p>自分のMMDキャラクターと、自分のLLM APIキーでおしゃべりするアプリです。MIT License。</p>
<pre>flatpak install --user $BASE_URL/CharacterChat.flatpakref</pre>
<p><a href="CharacterChat.flatpakref">CharacterChat.flatpakref</a></p>
</html>
HTML

# One commit per publish, so old builds do not pile up in git history.
git -C "$site" init -q -b main
git -C "$site" add -A
# A noreply identity: this history is public.
git -C "$site" -c user.name=nordtek -c user.email=nord1441@users.noreply.github.com -c commit.gpgsign=false \
  commit -q -m "Publish Character Chat"

du -sh --exclude=.git "$site"
echo "Publish with: git -C $(realpath "$site") push --force $REMOTE main"
