#!/usr/bin/env bash
set -euo pipefail

echo "=== [1/8] Install portman CLI wrapper inside container ==="
cat >/usr/local/bin/portman <<'EOF'
#!/usr/bin/env python3
import sys
sys.path.insert(0, "/workspace")
from portman.cli import main
raise SystemExit(main())
EOF
chmod +x /usr/local/bin/portman
portman --version

echo "=== [2/8] portman sync (Arch official core + extra -> ::arch Portage repo) ==="
if [[ -f /var/cache/portman/sync/core.db && -f /var/cache/portman/sync/extra.db ]]; then
    portman sync --no-download
else
    portman sync
fi

echo "=== [3/8] Validate ALL generated Arch package names & versions against real Portage ==="
python3 - <<'PY'
import json
import portage.versions as pv

with open("/var/lib/portman/arch_index.json") as f:
    idx = json.load(f)

bad = [cpv for cpv in idx if pv.catpkgsplit(cpv) is None]
print(f"Validated {len(idx)} official Arch CPVs against portage.versions.catpkgsplit: {len(bad)} invalid")
if bad:
    print("INVALID SAMPLES:", bad[:20])
    raise SystemExit(1)
PY

echo "=== [4/8] portman migrate --retire-pacman ==="
portman migrate --retire-pacman
portman status

echo "=== Verify pacman mutating ops are retired while read-only -Q/-Qoq works via VDB shim ==="
if pacman -S jq >/dev/null 2>&1; then
    echo "ERROR: pacman -S should have been retired!"
    exit 1
else
    echo "OK: mutating pacman -S is retired; read-only pacman -Qoq /usr/bin/bash => $(pacman -Qoq /usr/bin/bash)"
fi

echo '=== [5/8] Verify native emerge --sync via portage.sync.modules.portman ==='
emerge --sync

echo "=== [6/8] E2E Test A: Zero-daemon official Arch binary install via plain 'emerge arch/jq' ==="
emerge -v --oneshot arch/jq
jq --version
echo '{"portman":"works","engine":"emerge","mode":"zero-daemon-arch-binpkg"}' | jq -r '.engine + " + " + .mode'

echo "=== [7/8] E2E Test B: Add & emerge a real AUR package from ::aur overlay ==="
portman aur add pfetch
emerge -v --oneshot arch/pfetch::aur
which pfetch
head -n 3 "$(which pfetch)"

echo "=== [8/8] E2E Test C: Verify Portage VDB ownership, unmerge, & ALPM hooks ==="
ls -d /var/db/pkg/arch/jq-* /var/db/pkg/arch/oniguruma-* /var/db/pkg/arch/pfetch-*
portman hooks list | head -n 8
emerge --unmerge -q arch/pfetch
if command -v pfetch >/dev/null 2>&1; then
    echo "ERROR: pfetch should have been unmerged!"
    exit 1
fi
echo "OK: emerge --unmerge cleanly removed arch/pfetch"

echo "=== ALL E2E TESTS PASSED ==="
