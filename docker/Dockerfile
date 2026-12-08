# syntax=docker/dockerfile:1

FROM debian:trixie-slim AS mesa-builder

ENV DEBIAN_FRONTEND=noninteractive \
    MESA_VERSION=25.0.7

RUN apt-get update && apt-get install -y --no-install-recommends \
    bison \
    build-essential \
    ca-certificates \
    curl \
    directx-headers-dev \
    flex \
    glslang-tools \
    libdrm-dev \
    libexpat1-dev \
    libvulkan-dev \
    libwayland-dev \
    libx11-dev \
    libx11-xcb-dev \
    libxcb-dri3-dev \
    libxcb-present-dev \
    libxcb-randr0-dev \
    libxcb-shm0-dev \
    libxcb-sync-dev \
    libxcb-xfixes0-dev \
    libxfixes-dev \
    libxrandr-dev \
    libxshmfence-dev \
    libzstd-dev \
    meson \
    ninja-build \
    pkg-config \
    python3-mako \
    python3-packaging \
    python3-pycparser \
    python3-yaml \
    wayland-protocols \
    xz-utils \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /tmp/mesa-src
RUN curl -fsSL "https://archive.mesa3d.org/mesa-${MESA_VERSION}.tar.xz" -o mesa.tar.xz \
    && tar -xf mesa.tar.xz --strip-components=1 \
    && rm -f mesa.tar.xz \
    && meson setup build \
        --prefix=/usr \
        --libdir=lib/x86_64-linux-gnu \
        -Dbuildtype=release \
        -Dplatforms=x11,wayland \
        -Dgallium-drivers="" \
        -Dvulkan-drivers=microsoft-experimental \
        -Dmicrosoft-clc=disabled \
        -Dllvm=disabled \
        -Dglx=disabled \
        -Degl=disabled \
        -Dgles1=disabled \
        -Dgles2=disabled \
        -Dopengl=false \
        -Dvalgrind=disabled \
        -Dbuild-tests=false \
    && ninja -C build -j"$(nproc)" \
    && DESTDIR=/opt/dzn-out ninja -C build install \
    && find /opt/dzn-out -type f -name '*.so*' -exec strip --strip-unneeded {} +

FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:1 \
    SCREEN_WIDTH=1280 \
    SCREEN_HEIGHT=720 \
    SCREEN_DEPTH=24 \
    HOME=/home/whale \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    NO_AT_BRIDGE=0 \
    GTK_MODULES=gail:atk-bridge \
    QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    at-spi2-core \
    ca-certificates \
    curl \
    dbus-x11 \
    ffmpeg \
    fonts-dejavu-core \
    fonts-liberation \
    fonts-noto-color-emoji \
    fonts-thai-tlwg \
    gir1.2-atspi-2.0 \
    gir1.2-gtk-3.0 \
    gir1.2-webkit2-4.1 \
    libegl-mesa0 \
    libgl1-mesa-dri \
    libgles2 \
    libglx-mesa0 \
    libturbojpeg0 \
    libvulkan1 \
    libxext6 \
    libxtst6 \
    mesa-utils \
    mesa-vulkan-drivers \
    mousepad \
    novnc \
    procps \
    python3 \
    python3-gi \
    python3-gi-cairo \
    python3-pil \
    python3-pip \
    python3-pyatspi \
    python3-venv \
    scrot \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-tha \
    thunar \
    vulkan-tools \
    websockify \
    wmctrl \
    x11-xserver-utils \
    x11vnc \
    xclip \
    xdotool \
    xfce4 \
    xfce4-terminal \
    xvfb \
    && python3 -m venv --system-site-packages /opt/whale-webview \
    && /opt/whale-webview/bin/pip install --no-cache-dir "pywebview>=5.0.0" \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Install Mesa Dozen (Vulkan-on-D3D12) ICD + shared libraries from builder stage
COPY --from=mesa-builder /opt/dzn-out/usr/lib/x86_64-linux-gnu/ /usr/lib/x86_64-linux-gnu/
COPY --from=mesa-builder /opt/dzn-out/usr/share/vulkan/ /usr/share/vulkan/
RUN ldconfig

# Create non-root desktop user with video/render group membership for GPU device nodes
RUN useradd -m -s /bin/bash whale \
    && usermod -aG video whale || true \
    && mkdir -p /home/whale/Desktop /home/whale/workspace /var/log/whale \
    && chown -R whale:whale /home/whale /var/log/whale

# Configure pywebview desktop browser wrapper and bind noVNC root cleanly
RUN ln -sf /usr/share/novnc/vnc.html /usr/share/novnc/index.html \
    && printf '#!/bin/sh\nexec /usr/local/bin/whale-webview "$@"\n' > /usr/local/bin/chromium-desktop \
    && chmod +x /usr/local/bin/chromium-desktop

# Desktop shortcuts for Whale WebView and Terminal
RUN printf '[Desktop Entry]\nVersion=1.0\nType=Application\nName=Whale WebView\nExec=/usr/local/bin/whale-webview %%U\nIcon=web-browser\nTerminal=false\nCategories=Network;WebBrowser;\n' > /home/whale/Desktop/webview.desktop \
    && printf '[Desktop Entry]\nVersion=1.0\nType=Application\nName=Terminal\nExec=xfce4-terminal\nIcon=utilities-terminal\nTerminal=false\nCategories=System;TerminalEmulator;\n' > /home/whale/Desktop/terminal.desktop \
    && chmod +x /home/whale/Desktop/webview.desktop /home/whale/Desktop/terminal.desktop \
    && chown -R whale:whale /home/whale/Desktop

COPY desktop_ctl.py /usr/local/bin/desktop_ctl.py
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY whale_webview.py /usr/local/bin/whale-webview
COPY whale_stream_proxy.py /usr/local/bin/whale_stream_proxy.py
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh /usr/local/bin/desktop_ctl.py /usr/local/bin/whale-webview /usr/local/bin/whale_stream_proxy.py \
    && chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/desktop_ctl.py /usr/local/bin/whale-webview /usr/local/bin/whale_stream_proxy.py

ENV LD_LIBRARY_PATH="/usr/lib/wsl/lib" \
    XDG_RUNTIME_DIR="/tmp/whale-runtime"

LABEL org.whale.name="whale-desktop" \
      org.whale.version="1.1" \
      org.whale.gpu="wsl2-d3d12-dozendzn"

EXPOSE 6080 5900

USER whale
WORKDIR /home/whale/workspace

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
