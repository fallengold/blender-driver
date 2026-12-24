# syntax=docker/dockerfile:1.7

ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.9.26
ARG BASE_IMAGE=ubuntu:24.04
FROM ${UV_IMAGE} AS uv

FROM ${BASE_IMAGE}

ARG DRIVER_UID=1000
ARG DRIVER_GID=1000
ARG SYSTEM_DEPS_READY=0

RUN if [ "${SYSTEM_DEPS_READY}" != "1" ]; then \
        if [ -f /etc/apt/sources.list ]; then sed -i 's|security.ubuntu.com|archive.ubuntu.com|g' /etc/apt/sources.list; fi \
        && apt-get update \
        && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
            ca-certificates \
            libdbus-1-3 \
            libegl1 \
            libfontconfig1 \
            libfreetype6 \
            libgl1 \
            libglvnd0 \
            libglib2.0-0 \
            libice6 \
            libsm6 \
            libvulkan1 \
            libwayland-client0 \
            libx11-6 \
            libxcursor1 \
            libxext6 \
            libxfixes3 \
            libxi6 \
            libxinerama1 \
            libxkbcommon0 \
            libxrandr2 \
            libxrender1 \
            libxt6 \
            libxxf86vm1 \
            python3 \
            python3-venv \
            xvfb \
        && rm -rf /var/lib/apt/lists/*; \
    fi \
    && rm -rf /app /root/.config/blender

COPY docker/10_nvidia.json /usr/share/glvnd/egl_vendor.d/10_nvidia.json
COPY docker/nvidia_icd.json /etc/vulkan/icd.d/nvidia_icd.json
COPY docker/nvidia_layers.json /etc/vulkan/implicit_layer.d/nvidia_layers.json
COPY --from=uv /uv /uvx /usr/local/bin/

WORKDIR /opt/blender-driver
COPY pyproject.toml uv.lock README.md ./
COPY src/ ./src/

ENV UV_PROJECT_ENVIRONMENT=/opt/blender-driver/.venv \
    UV_PYTHON_DOWNLOADS=never

RUN uv sync \
        --frozen \
        --no-dev \
        --no-editable \
        --python /usr/bin/python3 \
    && uv cache clean \
    && existing_user="$(getent passwd "${DRIVER_UID}" | cut -d: -f1 || true)" \
    && if [ -n "${existing_user}" ] && [ "${existing_user}" != "driver" ]; then userdel "${existing_user}"; fi \
    && existing_group="$(getent group "${DRIVER_GID}" | cut -d: -f1 || true)" \
    && if [ -n "${existing_group}" ] && [ "${existing_group}" != "driver" ]; then groupdel "${existing_group}"; fi \
    && (getent group driver >/dev/null || groupadd --gid "${DRIVER_GID}" driver) \
    && (id -u driver >/dev/null 2>&1 || useradd --uid "${DRIVER_UID}" --gid "${DRIVER_GID}" --no-create-home driver) \
    && mkdir -p /workspace \
    && chown driver:driver /workspace

ENV PATH=/opt/blender-driver/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    BLENDER_ADDONS_PATH= \
    NVIDIA_DRIVER_CAPABILITIES=all \
    PYTHONNOUSERSITE=1 \
    PYTHONPATH=

USER driver:driver
WORKDIR /workspace
EXPOSE 8000
STOPSIGNAL SIGTERM

ENTRYPOINT ["blender-driver"]
CMD ["run", "--workspace", "/workspace", "--blender", "/opt/blender/blender", "--host", "0.0.0.0", "--port", "8000", "--state-dir", "/tmp/blender-driver-state"]
