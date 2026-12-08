# Copyright 2026 portman authors
# Distributed under the terms of the GNU General Public License v2

# @ECLASS: arch.eclass
# @DESCRIPTION:
# Full PKGBUILD(5) compatible bridge into Gentoo Portage:
# - Default (`USE="-source"`): fetches & verifies Arch official `.pkg.tar.zst`
#   (SHA256 + Arch PGP `.sig`) and extracts straight into `${ED}` (zero daemon).
# - Source mode (`USE="source"` or `::aur`): executes upstream Arch/AUR `PKGBUILD`
#   with full `options=()` (`!lto`, `!buildflags`, `!makeflags`, `!libtool`,
#   `!staticlibs`, `!emptydirs`), dynamic `pkgver()` for VCS packages, split
#   packages (`package_<pkgname>()`), Portage `CFLAGS`/`package.env`, and
#   `/etc/portage/patches` (`eapply_user`).

if [[ -z ${_ARCH_ECLASS} ]]; then
_ARCH_ECLASS=1

EXPORT_FUNCTIONS src_unpack src_prepare src_compile src_test src_install pkg_postinst

RESTRICT="mirror network-sandbox strip"
PROPERTIES="live"

S="${WORKDIR}/src"

_arch_is_binpkg() {
	[[ "${ARCH_REPO:-aur}" != "aur" && -n "${ARCH_FILENAME:-}" ]] || return 1
	if has source ${IUSE:-}; then
		use source && return 1
	fi
	return 0
}

_arch_pkgbuild_dir() {
	echo "${WORKDIR}/pkgbuild"
}

_arch_cached_binpkg() {
	echo "/var/cache/portman/arch_pkgs/${ARCH_FILENAME}"
}

_arch_setup_env() {
	export CARCH="x86_64"
	export CHOST="${CHOST:-x86_64-pc-linux-gnu}"
	export srcdir="${WORKDIR}/src"
	export pkgdir="${ED%/}"
	export startdir="$(_arch_pkgbuild_dir)"
	export BUILDDIR="${WORKDIR}"
	export MAKEFLAGS="${MAKEFLAGS:-${MAKEOPTS:-}}"
	export DEBUG_CFLAGS=""
	export DEBUG_CXXFLAGS=""
	export DEBUG_RUSTFLAGS=""
	# Default Arch makepkg.conf options (overridden by PKGBUILD `options=()`):
	# strip docs !libtool !staticlibs emptydirs zipman purge !debug lto
}

_arch_apply_pkgbuild_options_to_flags() {
	# Inspect PKGBUILD `options=()` inside the subshell after sourcing PKGBUILD
	local opt
	for opt in "${options[@]:-}"; do
		case "${opt}" in
			'!buildflags')
				unset CFLAGS CXXFLAGS CPPFLAGS LDFLAGS
				;;
			'!makeflags')
				unset MAKEFLAGS
				;;
			'!lto')
				CFLAGS="${CFLAGS//-flto=auto/}"
				CFLAGS="${CFLAGS//-flto/}"
				CXXFLAGS="${CXXFLAGS//-flto=auto/}"
				CXXFLAGS="${CXXFLAGS//-flto/}"
				LDFLAGS="${LDFLAGS//-flto=auto/}"
				LDFLAGS="${LDFLAGS//-flto/}"
				;;
		esac
	done
}

_arch_run_pkgbuild_func() {
	local func_name="$1"
	local pb_dir="$(_arch_pkgbuild_dir)"
	local pb_file="${pb_dir}/PKGBUILD"

	[[ -f "${pb_file}" ]] || die "PKGBUILD not found at ${pb_file}"
	_arch_setup_env
	mkdir -p "${srcdir}" "${pkgdir}"

	# NOTE: Do NOT attach `|| die` directly to the subshell `( ... )`, because Bash
	# disables `set -e` inside any compound command that is part of an `||` / `&&` list!
	local rc=0
	(
		set -e
		export CARCH CHOST srcdir pkgdir startdir BUILDDIR
		export CFLAGS CXXFLAGS LDFLAGS MAKEFLAGS CPPFLAGS RUSTFLAGS GOFLAGS
		msg() { einfo "$*"; }
		msg2() { einfo "  $*"; }
		warning() { ewarn "$*"; }
		error() { eerror "$*"; }
		plain() { einfo "$*"; }

		# Arch makepkg default options
		options=()

		cd "${pb_dir}"
		# shellcheck disable=SC1090
		source "${pb_file}"

		# If dynamic pkgver() ran during src_prepare, restore the updated pkgver
		if [[ -f "${T}/arch_dyn_pkgver" ]]; then
			pkgver="$(cat "${T}/arch_dyn_pkgver")"
		fi

		# For split packages, set pkgname to the specific subpackage being built
		if [[ -n "${ARCH_PKGNAME:-}" ]]; then
			pkgname="${ARCH_PKGNAME}"
		fi

		_arch_apply_pkgbuild_options_to_flags

		if declare -F "${func_name}" >/dev/null 2>&1; then
			einfo "Running PKGBUILD ${func_name}() for ${ARCH_PKGNAME:-${PN}}"
			cd "${srcdir}"
			"${func_name}"
		fi

		# Record effective options & install script after package() completes
		if [[ "${func_name}" == package* ]]; then
			printf '%s\n' "${options[@]:-}" > "${T}/arch_effective_options"
			if [[ -n "${install:-}" && -f "${pb_dir}/${install}" ]]; then
				cp "${pb_dir}/${install}" "${T}/arch.install" || true
			fi
		fi
	)
	rc=$?
	[[ ${rc} -eq 0 ]] || die "PKGBUILD ${func_name}() failed for ${ARCH_PKGNAME:-${PN}} (exit ${rc})"
}

arch_src_unpack() {
	mkdir -p "${WORKDIR}/src"

	if _arch_is_binpkg; then
		einfo "Fetching Arch official binary cache: ${ARCH_REPO}/${ARCH_FILENAME}"
		portman _fetch-binpkg \
			--repo "${ARCH_REPO}" \
			--filename "${ARCH_FILENAME}" \
			--sha256 "${ARCH_SHA256:-}" || die "Failed to fetch Arch binary package ${ARCH_FILENAME}"
		return 0
	fi

	local pb_dir="$(_arch_pkgbuild_dir)"
	local pkgbase="${ARCH_PKGBASE:-${ARCH_PKGNAME:-${PN}}}"
	local repo="${ARCH_REPO:-aur}"

	einfo "Fetching PKGBUILD for ${pkgbase} (repo=${repo}, ver=${ARCH_VER:-latest})..."
	portman _fetch-pkgbuild \
		--repo "${repo}" \
		--pkgbase "${pkgbase}" \
		--arch-ver "${ARCH_VER:-}" \
		--dest "${pb_dir}" \
		--srcdir "${WORKDIR}/src" || die "Failed to fetch/unpack PKGBUILD for ${pkgbase}"
}

arch_src_prepare() {
	if _arch_is_binpkg; then
		eapply_user
		return 0
	fi

	local pb_dir="$(_arch_pkgbuild_dir)"
	local pb_file="${pb_dir}/PKGBUILD"

	# Run dynamic pkgver() for VCS (-git/-hg/-svn) PKGBUILDs if defined
	if [[ -f "${pb_file}" ]]; then
		local dyn_ver
		dyn_ver="$(
			set -e
			export CARCH="x86_64" srcdir="${WORKDIR}/src" startdir="${pb_dir}"
			cd "${pb_dir}"
			source "${pb_file}"
			if declare -F pkgver >/dev/null 2>&1; then
				cd "${srcdir}"
				pkgver
			fi
		)" || true
		if [[ -n "${dyn_ver}" ]]; then
			einfo "Dynamic PKGBUILD pkgver() evaluated to: ${dyn_ver}"
			printf '%s' "${dyn_ver}" > "${T}/arch_dyn_pkgver"
		fi
	fi

	_arch_run_pkgbuild_func prepare
	if [[ -d "${WORKDIR}/src" ]]; then
		cd "${WORKDIR}/src" || die
		# Apply user patches from /etc/portage/patches/arch/<pn>/ (searches both srcdir and first subdir)
		eapply_user
	fi
}

arch_src_compile() {
	if _arch_is_binpkg; then
		return 0
	fi
	_arch_run_pkgbuild_func build
}

arch_src_test() {
	if _arch_is_binpkg; then
		return 0
	fi
	_arch_run_pkgbuild_func check
}

arch_src_install() {
	# Arch packages/PKGBUILDs already manage man/doc compression
	docompress -x /usr/share/man /usr/share/doc /usr/share/info

	# Persist Arch identity into Portage VDB build-info (used by pacman shim & `portman rollback`)
	if [[ -n "${PORTAGE_BUILDDIR:-}" ]]; then
		mkdir -p "${PORTAGE_BUILDDIR}/build-info"
		printf '%s\n' "${ARCH_PKGNAME:-${PN}}" > "${PORTAGE_BUILDDIR}/build-info/ARCH_PKGNAME"
		printf '%s\n' "${ARCH_PKGBASE:-${ARCH_PKGNAME:-${PN}}}" > "${PORTAGE_BUILDDIR}/build-info/ARCH_PKGBASE"
		printf '%s\n' "${ARCH_VER:-${PVR}}" > "${PORTAGE_BUILDDIR}/build-info/ARCH_VER"
		if [[ ${#ARCH_OPTDEPENDS[@]} -gt 0 ]]; then
			printf '%s\n' "${ARCH_OPTDEPENDS[@]}" > "${PORTAGE_BUILDDIR}/build-info/ARCH_OPTDEPENDS"
		fi
	fi

	if _arch_is_binpkg; then
		local pkgfile="$(_arch_cached_binpkg)"
		[[ -f "${pkgfile}" ]] || die "Cached Arch binary package missing: ${pkgfile}"
		mkdir -p "${ED%/}"
		einfo "Extracting Arch binary package directly into Portage image..."
		bsdtar --no-same-owner -xpf "${pkgfile}" -C "${ED%/}" || die "bsdtar extraction failed"

		if [[ -f "${ED%/}/.PKGINFO" && -n "${PORTAGE_BUILDDIR:-}" ]]; then
			cp "${ED%/}/.PKGINFO" "${PORTAGE_BUILDDIR}/build-info/ARCH_PKGINFO" || true
		fi
		if [[ -f "${ED%/}/.INSTALL" ]]; then
			cp "${ED%/}/.INSTALL" "${T}/arch.install" || true
			[[ -n "${PORTAGE_BUILDDIR:-}" ]] && cp "${ED%/}/.INSTALL" "${PORTAGE_BUILDDIR}/build-info/arch.install" || true
		fi
		rm -f "${ED%/}"/.{PKGINFO,BUILDINFO,MTREE,INSTALL,CHANGELOG} 2>/dev/null || true
		return 0
	fi

	local pb_dir="$(_arch_pkgbuild_dir)"
	local pb_file="${pb_dir}/PKGBUILD"
	local arch_name="${ARCH_PKGNAME:-${PN}}"

	local target_func="package"
	if bash -c "source '${pb_file}' && declare -F 'package_${arch_name}' >/dev/null 2>&1"; then
		target_func="package_${arch_name}"
	fi

	_arch_run_pkgbuild_func "${target_func}"

	# Enforce Arch makepkg tidy options (`!libtool`, `!staticlibs`, `!emptydirs`)
	local keep_libtool=0 keep_staticlibs=0 rm_emptydirs=0
	if [[ -f "${T}/arch_effective_options" ]]; then
		grep -qx 'libtool' "${T}/arch_effective_options" && keep_libtool=1
		grep -qx 'staticlibs' "${T}/arch_effective_options" && keep_staticlibs=1
		grep -qx '!emptydirs' "${T}/arch_effective_options" && rm_emptydirs=1
	fi
	if [[ ${keep_libtool} -eq 0 ]]; then
		find "${ED%/}" -type f -name '*.la' -delete 2>/dev/null || true
	fi
	if [[ ${keep_staticlibs} -eq 0 ]]; then
		find "${ED%/}" -type f -name '*.a' -delete 2>/dev/null || true
	fi
	if [[ ${rm_emptydirs} -eq 1 ]]; then
		find "${ED%/}" -type d -empty -delete 2>/dev/null || true
	fi

	if [[ -f "${T}/arch.install" && -n "${PORTAGE_BUILDDIR:-}" ]]; then
		cp "${T}/arch.install" "${PORTAGE_BUILDDIR}/build-info/arch.install" || true
	fi
	rm -f "${ED%/}"/.{PKGINFO,BUILDINFO,MTREE,INSTALL,CHANGELOG} 2>/dev/null || true
}

_arch_print_optfeatures() {
	[[ ${#ARCH_OPTFEATURES[@]} -gt 0 ]] || return 0
	elog "Optional features for ${CATEGORY}/${PN}:"
	local entry atom desc status
	for entry in "${ARCH_OPTFEATURES[@]}"; do
		atom="${entry%%|*}"
		desc="${entry#*|}"
		if has_version "${atom}" 2>/dev/null; then
			status="installed"
		else
			status="not installed"
		fi
		if [[ -n "${desc}" && "${desc}" != "${entry}" ]]; then
			elog "  For ${desc}: ${atom} [${status}]"
		else
			elog "  ${atom} [${status}]"
		fi
	done
}

arch_pkg_postinst() {
	if [[ -f "${T}/arch.install" ]]; then
		local hook_fn="post_install"
		[[ -n "${REPLACING_VERSIONS:-}" ]] && hook_fn="post_upgrade"
		einfo "Running Arch .INSTALL ${hook_fn} for ${ARCH_PKGNAME:-${PN}}"
		# Arch .INSTALL scriptlets expect cwd=/ (e.g. `etc/shells`) per libalpm convention
		bash -c "cd / && source '${T}/arch.install' && if declare -F ${hook_fn} >/dev/null; then ${hook_fn} '${ARCH_VER:-}'; fi" || true
	fi
	_arch_print_optfeatures
}

fi
