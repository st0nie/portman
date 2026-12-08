FROM docker.io/library/archlinux:latest

# Use fast domestic Arch mirrors (USTC + Aliyun + SJTU) directly without proxy
RUN printf 'Server = https://mirrors.ustc.edu.cn/archlinux/$repo/os/$arch\nServer = https://mirrors.aliyun.com/archlinux/$repo/os/$arch\nServer = https://mirror.sjtu.edu.cn/archlinux/$repo/os/$arch\n' > /etc/pacman.d/mirrorlist \
    && sed -i 's/^#DisableSandbox/DisableSandbox/; s/^DownloadUser/#DownloadUser/; s/^#ParallelDownloads.*/ParallelDownloads = 10/; s/^ParallelDownloads.*/ParallelDownloads = 10/' /etc/pacman.conf \
    && env -u http_proxy -u https_proxy -u all_proxy -u ftp_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY \
       pacman -Syu --noconfirm \
       python \
       meson \
       ninja \
       git \
       patch \
       make \
       fakeroot \
       which \
       rsync \
    && pacman -Scc --noconfirm

# Create portage system user/group expected by Portage
RUN groupadd -r -g 250 portage || groupadd -r portage \
    && useradd -r -u 250 -g portage -d /var/tmp/portage -s /usr/bin/nologin portage \
       || useradd -r -g portage -d /var/tmp/portage -s /usr/bin/nologin portage

# Build & install Gentoo Portage 3.0.83 (pure Python, system-wide)
ARG PORTAGE_VERSION=3.0.83
RUN curl -fsSL "https://github.com/gentoo/portage/archive/refs/tags/portage-${PORTAGE_VERSION}.tar.gz" -o /tmp/portage.tar.gz \
    && tar -xzf /tmp/portage.tar.gz -C /tmp \
    && cd "/tmp/portage-portage-${PORTAGE_VERSION}" \
    && python3 -c "p='meson.build'; s=open(p).read().replace(\"'c',\n\", ''); s=s.replace(\"cc = meson.get_compiler('c')\", 'if false\ncc = meson.get_compiler(\\'c\\')').replace(\"language : 'c'\n)\", \"language : 'c'\n)\nendif\"); open(p,'w').write(s)" \
    && meson setup build \
        --prefix=/usr \
        --sysconfdir=/etc \
        --localstatedir=/var \
        -Dsystem-wide=true \
        -Dnative-extensions=false \
        -Drsync-verify=false \
        -Ddoc=false \
        -Dapidoc=false \
    && ninja -C build \
    && ninja -C build install \
    && rm -rf /tmp/portage.tar.gz "/tmp/portage-portage-${PORTAGE_VERSION}"

# Verify emerge is callable (rootless podman maps only uid/gid 0 without subuids)
RUN PORTAGE_USERNAME=root PORTAGE_GRPNAME=root emerge --version \
    && python3 -c "import portage; print('portage imported:', portage.VERSION)"

WORKDIR /workspace
