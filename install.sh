#!/usr/bin/env bash
# portman one-click installer for Arch Linux (x86_64)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/st0nie/portman/main/install.sh | sudo bash
#   curl -fsSL https://raw.githubusercontent.com/st0nie/portman/main/install.sh | sudo bash -s -- --retire-pacman

set -euo pipefail

PORTMAN_REPO="${PORTMAN_REPO:-https://github.com/st0nie/portman.git}"
PORTMAN_BRANCH="${PORTMAN_BRANCH:-main}"
PORTAGE_VERSION="${PORTAGE_VERSION:-3.0.83}"
PORTMAN_PREFIX="/opt/portman"
RETIRE_PACMAN=0
SKIP_MIGRATE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --retire-pacman)
            RETIRE_PACMAN=1
            shift
            ;;
        --skip-migrate)
            SKIP_MIGRATE=1
            shift
            ;;
        --portage-version)
            PORTAGE_VERSION="$2"
            shift 2
            ;;
        --repo-url)
            PORTMAN_REPO="$2"
            shift 2
            ;;
        -h|--help)
            cat <<'EOF'
portman installer for Arch Linux (x86_64)

Options:
  --retire-pacman          Replace /usr/bin/pacman with portman notice after migration
  --skip-migrate           Install runtime & portman only, do not run sync/migrate yet
  --portage-version VER    Gentoo Portage version to install (default: 3.0.83)
  --repo-url URL           Git repository URL for portman
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

info() { printf '\033[1;34m[portman-install]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[portman-install]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[portman-install] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Please run as root (e.g., via sudo)."
[[ "$(uname -m)" == "x86_64" ]] || die "Only x86_64 is currently supported."
[[ -f /etc/arch-release ]] || warn "/etc/arch-release not found; proceeding anyway."

info "Step 1/6: Checking prerequisites..."
MISSING_PKGS=()
for dep in base-devel python meson ninja git curl zstd libarchive; do
    if ! pacman -Q "$dep" >/dev/null 2>&1; then
        MISSING_PKGS+=("$dep")
    fi
done

if [[ ${#MISSING_PKGS[@]} -gt 0 ]]; then
    info "Installing missing prerequisites via pacman: ${MISSING_PKGS[*]}"
    pacman -Sy --needed --noconfirm "${MISSING_PKGS[@]}"
fi

info "Step 2/6: Creating portage system user/group..."
if ! getent group portage >/dev/null 2>&1; then
    groupadd -r -g 250 portage || groupadd -r portage
fi
if ! id -u portage >/dev/null 2>&1; then
    useradd -r -u 250 -g portage -d /var/tmp/portage -s /usr/bin/nologin portage \
        || useradd -r -g portage -d /var/tmp/portage -s /usr/bin/nologin portage
fi

info "Step 3/6: Installing Gentoo Portage ${PORTAGE_VERSION}..."
TMP_DIR="$(mktemp -d /tmp/portman-install.XXXXXX)"
trap 'rm -rf "${TMP_DIR}"' EXIT

curl -4 -fsSL "https://github.com/gentoo/portage/archive/refs/tags/portage-${PORTAGE_VERSION}.tar.gz" \
    -o "${TMP_DIR}/portage.tar.gz"
tar -xzf "${TMP_DIR}/portage.tar.gz" -C "${TMP_DIR}"
pushd "${TMP_DIR}/portage-portage-${PORTAGE_VERSION}" >/dev/null

# Allow pure-Python Portage install without requiring gcc
python3 - <<'PY'
p = "meson.build"
s = open(p, encoding="utf-8").read()
s = s.replace("'c',\n", "")
s = s.replace("cc = meson.get_compiler('c')", "if false\ncc = meson.get_compiler('c')")
s = s.replace("language : 'c'\n)", "language : 'c'\n)\nendif")
open(p, "w", encoding="utf-8").write(s)
PY

meson setup build \
    --prefix=/usr \
    --sysconfdir=/etc \
    --localstatedir=/var \
    -Dsystem-wide=true \
    -Dnative-extensions=false \
    -Drsync-verify=false \
    -Ddoc=false \
    -Dapidoc=false >/dev/null
ninja -C build >/dev/null
ninja -C build install >/dev/null
popd >/dev/null

info "Step 4/6: Building isolated Python + Portage runtime under ${PORTMAN_PREFIX}..."
PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
mkdir -p "${PORTMAN_PREFIX}/bin" "${PORTMAN_PREFIX}/lib" "${PORTMAN_PREFIX}/src"

cp -a "/usr/bin/python${PY_VER}" "${PORTMAN_PREFIX}/bin/python${PY_VER}"
rm -rf "${PORTMAN_PREFIX}/lib/python${PY_VER}"
cp -a "/usr/lib/python${PY_VER}" "${PORTMAN_PREFIX}/lib/python${PY_VER}"

for libpat in \
    "/usr/lib/libpython${PY_VER}.so"* \
    "/usr/lib/libmpdec.so"* \
    "/usr/lib/libexpat.so"* \
    "/usr/lib/libffi.so"* \
    "/usr/lib/libssl.so"* \
    "/usr/lib/libcrypto.so"*; do
    # shellcheck disable=SC2086
    for f in $libpat; do
        [[ -e "$f" ]] && cp -a "$f" "${PORTMAN_PREFIX}/lib/"
    done
done

cp -a /usr/sbin/emerge "${PORTMAN_PREFIX}/bin/emerge.py"
cp -a /usr/bin/ebuild "${PORTMAN_PREFIX}/bin/ebuild.py"
cp -a /usr/sbin/fixpackages "${PORTMAN_PREFIX}/bin/fixpackages.py"
cp -a /usr/sbin/emaint "${PORTMAN_PREFIX}/bin/emaint.py"

cat > "${PORTMAN_PREFIX}/bin/python3" <<EOF
#!/bin/sh
export PYTHONHOME="${PORTMAN_PREFIX}"
export LD_LIBRARY_PATH="${PORTMAN_PREFIX}/lib\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
exec "${PORTMAN_PREFIX}/bin/python${PY_VER}" "\$@"
EOF
chmod +x "${PORTMAN_PREFIX}/bin/python3"

info "Step 5/6: Installing portman into ${PORTMAN_PREFIX}/src/portman..."
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

rm -rf "${PORTMAN_PREFIX}/src/portman"
if [[ -n "${SCRIPT_DIR}" && -d "${SCRIPT_DIR}/portman" ]]; then
    cp -a "${SCRIPT_DIR}" "${PORTMAN_PREFIX}/src/portman"
else
    git clone --depth=1 --branch "${PORTMAN_BRANCH}" "${PORTMAN_REPO}" "${PORTMAN_PREFIX}/src/portman"
fi

# Install /usr/local/bin wrappers (with deduplicated ALPM hook transaction flushing!)
cat > /usr/local/bin/portman <<EOF
#!/bin/sh
export PYTHONPATH="${PORTMAN_PREFIX}/src/portman\${PYTHONPATH:+:\$PYTHONPATH}"
exec "${PORTMAN_PREFIX}/bin/python3" -m portman.cli "\$@"
EOF

cat > /usr/local/bin/emerge <<EOF
#!/bin/sh
export PORTAGE_PYTHON="${PORTMAN_PREFIX}/bin/python3"
if command -v portman >/dev/null 2>&1; then
    portman _ensure-aur "\$@" || true
fi
TX_FILE="/run/portman-tx-\$\$.jsonl"
if [ -w /run ]; then
    printf '%s\n' "\$TX_FILE" > /run/portman-active-tx
    trap 'rm -f /run/portman-active-tx; if [ -f "\$TX_FILE" ] && command -v portman >/dev/null 2>&1; then portman hooks flush --tx-file "\$TX_FILE" || true; fi' EXIT
fi
"${PORTMAN_PREFIX}/bin/python3" "${PORTMAN_PREFIX}/bin/emerge.py" "\$@"
EOF

cat > /usr/local/bin/fixpackages <<EOF
#!/bin/sh
export PORTAGE_PYTHON="${PORTMAN_PREFIX}/bin/python3"
exec "${PORTMAN_PREFIX}/bin/python3" "${PORTMAN_PREFIX}/bin/fixpackages.py" "\$@"
EOF

cat > /usr/local/bin/emaint <<EOF
#!/bin/sh
export PORTAGE_PYTHON="${PORTMAN_PREFIX}/bin/python3"
exec "${PORTMAN_PREFIX}/bin/python3" "${PORTMAN_PREFIX}/bin/emaint.py" "\$@"
EOF

cat > /usr/local/bin/eselect <<EOF
#!/bin/sh
export PYTHONPATH="${PORTMAN_PREFIX}/src/portman\${PYTHONPATH:+:\$PYTHONPATH}"
exec "${PORTMAN_PREFIX}/bin/python3" -m portman.eselect "\$@"
EOF

chmod +x /usr/local/bin/portman /usr/local/bin/emerge /usr/local/bin/fixpackages /usr/local/bin/emaint /usr/local/bin/eselect

if [[ ${SKIP_MIGRATE} -eq 0 ]]; then
    info "Step 6/6: Syncing Arch repositories and migrating /var/lib/pacman/local -> Portage VDB..."
    portman sync
    if [[ ${RETIRE_PACMAN} -eq 1 ]]; then
        portman migrate --retire-pacman --skip-sync
    else
        portman migrate --skip-sync
    fi
else
    info "Step 6/6: Skipped sync/migrate (--skip-migrate)."
fi

cat <<'EOF'

========================================================================
  portman is installed! You can now manage Arch Linux with Portage:
========================================================================
  emerge --sync                       Sync ::arch and ::aur repositories
  emerge -avuDN @world                Rolling upgrade (official binaries)
  emerge -av arch/ripgrep             Install official Arch binary cache
  emerge -av pfetch                   Install AUR package directly (auto ::aur)
  USE="source" emerge -av arch/tree   Compile official pkg from PKGBUILD
  eselect provider list jack          List virtual package providers
  eselect provider set jack 2         Select provider by index or name
  eselect repository list             List configured repositories
  emerge --depclean                   Clean unused dependencies
  dispatch-conf                       Manage /etc config file updates
========================================================================
EOF
