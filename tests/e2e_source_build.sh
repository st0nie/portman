#!/usr/bin/env bash
set -euo pipefail

echo "=== [1/4] Setup portman & migrate (retire pacman) ==="
cat >/usr/local/bin/portman <<'EOF'
#!/usr/bin/env python3
import sys
sys.path.insert(0, "/workspace")
from portman.cli import main
raise SystemExit(main())
EOF
chmod +x /usr/local/bin/portman

if [[ -f /var/cache/portman/sync/core.db && -f /var/cache/portman/sync/extra.db ]]; then
    portman sync --no-download
else
    portman sync
fi
portman migrate --retire-pacman

echo "=== [2/4] Install arch/gcc + arch/pkgconf from official Arch binary cache (USE=-source) ==="
emerge -v --oneshot arch/gcc arch/pkgconf
gcc --version | sed -n '1p'
pkg-config --version

echo "=== [3/4] Build real C AUR package (arch/tty-clock::aur) with custom CFLAGS=-O3 -pipe ==="
portman aur add tty-clock
CFLAGS="-O3 -pipe" emerge -v --oneshot arch/tty-clock::aur

echo "=== [4/4] Verify compiled C binary & VDB ==="
ls -lh /usr/bin/tty-clock
tty-clock -v || true
cat /var/db/pkg/arch/tty-clock-*/NEEDED.ELF.2
echo "=== REAL C AUR SOURCE BUILD TEST PASSED ==="
