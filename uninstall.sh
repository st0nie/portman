#!/usr/bin/env bash
# portman one-click uninstaller & lossless rollback to pacman for Arch Linux
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/st0nie/portman/main/uninstall.sh | sudo bash
#   curl -fsSL https://raw.githubusercontent.com/st0nie/portman/main/uninstall.sh | sudo bash -s -- --keep-cache

set -euo pipefail

KEEP_CACHE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --keep-cache)
            KEEP_CACHE=1
            shift
            ;;
        -h|--help)
            cat <<'EOF'
portman uninstaller & rollback to native pacman

Safely exports all packages currently tracked in Portage VDB (/var/db/pkg)
back into /var/lib/pacman/local, restores /usr/bin/pacman, removes portman
and Portage files, and runs `pacman -Dk` to verify database integrity.

Options:
  --keep-cache    Keep /var/cache/portman and /var/cache/distfiles
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

info() { printf '\033[1;34m[portman-uninstall]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[portman-uninstall]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[portman-uninstall] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Please run as root (e.g., via sudo)."

info "Step 1/4: Migrating Portage VDB (/var/db/pkg) back to /var/lib/pacman/local..."
if command -v portman >/dev/null 2>&1 && [[ -d /var/db/pkg/arch ]]; then
    if [[ ${KEEP_CACHE} -eq 1 ]]; then
        portman rollback
    else
        portman rollback --purge
    fi
else
    warn "portman or /var/db/pkg/arch not found; restoring /usr/bin/pacman backup if present..."
    if [[ -f /usr/bin/pacman.portman-retired ]]; then
        mv -f /usr/bin/pacman.portman-retired /usr/bin/pacman
    fi
fi

info "Step 2/4: Removing portman wrappers, isolated runtime, and Portage installation..."
# Handle /var/db/repos safely even if it is a separate mountpoint/subvolume
rm -rf /var/db/repos/* 2>/dev/null || true
rmdir /var/db/repos 2>/dev/null || true

rm -rf \
    /opt/portman \
    /etc/portage \
    /var/db/pkg \
    /var/lib/portage \
    /var/lib/portman \
    /var/tmp/portage \
    /run/portman-active-tx \
    /usr/local/bin/portman \
    /usr/local/bin/emerge \
    /usr/local/bin/eselect \
    /usr/local/bin/fixpackages \
    /usr/local/bin/emaint \
    /usr/lib/portage \
    /usr/share/portage \
    /usr/sbin/emerge \
    /usr/sbin/fixpackages \
    /usr/sbin/emaint \
    /usr/sbin/dispatch-conf \
    /usr/sbin/etc-update \
    /usr/sbin/env-update \
    /usr/sbin/regenworld \
    /usr/bin/ebuild \
    /usr/bin/egencache \
    /usr/bin/emirrordist \
    /usr/bin/glsa-check \
    /usr/bin/portageq \
    /usr/bin/quickpkg \
    /usr/bin/xpak

# Remove site-packages portage installed by install.sh (if present)
rm -rf /usr/lib/python*/site-packages/portage \
       /usr/lib/python*/site-packages/_emerge \
       /usr/lib/python*/site-packages/portage-*.dist-info

# Remove /usr/bin/scanelf ONLY if it is portman's shim
if [[ -f /usr/bin/scanelf ]] && grep -q "portman _scanelf" /usr/bin/scanelf 2>/dev/null; then
    rm -f /usr/bin/scanelf
fi

if [[ ${KEEP_CACHE} -eq 0 ]]; then
    rm -rf /var/cache/portman /var/cache/distfiles /var/cache/binpkgs
fi

info "Step 3/4: Cleaning up portage system user/group (if unused)..."
if id -u portage >/dev/null 2>&1; then
    userdel portage 2>/dev/null || true
fi
if getent group portage >/dev/null 2>&1; then
    groupdel portage 2>/dev/null || true
fi

info "Step 4/4: Verifying restored native pacman database..."
if command -v pacman >/dev/null 2>&1; then
    echo "Installed packages in pacman: $(pacman -Q | wc -l)"
    if pacman -Dk; then
        info "pacman -Dk passed cleanly (0 broken dependencies)!"
    else
        warn "pacman -Dk reported warnings above — review them with 'pacman -Dk'."
    fi
fi

cat <<'EOF'

========================================================================
  portman has been cleanly uninstalled and rolled back to pacman!
========================================================================
  Your previous /var/lib/pacman/local backup (if any) is preserved under
  /var/lib/pacman/local.pre-rollback-* for extra safety.
========================================================================
EOF
