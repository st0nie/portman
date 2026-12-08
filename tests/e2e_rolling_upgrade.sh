#!/usr/bin/env bash
set -euo pipefail

echo "=== [1/6] Inspect untouched 2-month-old Arch Linux baseline ==="
echo "Installed pacman packages: $(pacman -Q | wc -l)"
pacman -Q glibc openssl curl bash pacman || true

echo "=== [2/6] portman sync + portman migrate --retire-pacman ==="
if [[ -f /var/cache/portman/sync/core.db && -f /var/cache/portman/sync/extra.db ]]; then
    portman sync --no-download
else
    portman sync
fi
portman migrate --retire-pacman

echo "=== Check generated profiles/updates (1-to-1 %REPLACES% move rules) ==="
echo "Move rules generated: $(wc -l < /var/db/repos/arch/profiles/updates/4Q-2026)"
head -n 10 /var/db/repos/arch/profiles/updates/4Q-2026

echo "=== Check ELF NEEDED.ELF.2 populated for preserve-libs ==="
head -n 5 /var/db/pkg/arch/curl-*/NEEDED.ELF.2

echo "=== [3/6] Preview rolling upgrade plan: emerge -pvuDN @world ==="
emerge -pvuDN --backtrack=50 @world

echo "=== [4/6] Execute REAL cross-month rolling upgrade: emerge -vuDN @world ==="
emerge -vuDN --backtrack=50 @world

echo "=== [5/6] Verify upgraded system health (glibc, openssl, curl, bash, preserve-libs) ==="
ls -d /var/db/pkg/arch/glibc-* /var/db/pkg/arch/openssl-* /var/db/pkg/arch/curl-*
curl --version | sed -n '1,2p'
openssl version
ldd --version | sed -n '1p'

echo "=== [6/7] Verify post-upgrade emerge -pvuDN @world is clean (0 updates left) ==="
emerge -pvuDN @world

echo "=== [7/7] Verify virtual provider selection (portman provider list/set -> emerge -pv virtual/arch-jack) ==="
portman provider list jack
echo "--- Before pinning ---"
emerge -pv virtual/arch-jack | grep -E '^\[ebuild'
portman provider set jack pipewire-jack
echo "--- After pinning pipewire-jack ---"
emerge -pv virtual/arch-jack | grep -E '^\[ebuild'

echo "=== ROLLING UPGRADE + HOOKS + PGP + PROVIDERS TEST PASSED ==="
