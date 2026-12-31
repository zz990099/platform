FROM m.daocloud.io/docker.io/library/python:3.12.13-slim-bookworm

ARG VERSION=0.1.0
ARG VCS_REF=unknown
ARG PIP_INDEX_URL=https://pypi.mirrors.ustc.edu.cn/simple

LABEL org.opencontainers.image.title="command-platform-mock" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.base.name="m.daocloud.io/docker.io/library/python:3.12.13-slim-bookworm"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends supervisor=4.2.5-1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 router \
    && groupadd --system --gid 10002 resource-manager \
    && groupadd --system --gid 10003 device-manager \
    && groupadd --system --gid 10004 task-control \
    && groupadd --system --gid 10005 web-gateway \
    && useradd --system --uid 10001 --gid router --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin router \
    && useradd --system --uid 10002 --gid resource-manager --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin resource-manager \
    && useradd --system --uid 10003 --gid device-manager --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin device-manager \
    && useradd --system --uid 10004 --gid task-control --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin task-control \
    && useradd --system --uid 10005 --gid web-gateway --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin web-gateway

COPY requirements.txt /tmp/requirements.txt
RUN python -m venv /opt/platform/venv \
    && /opt/platform/venv/bin/pip install \
        --no-cache-dir \
        --require-hashes \
        --only-binary=:all: \
        --index-url "${PIP_INDEX_URL}" \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY bin/ /opt/platform/bin/
COPY wheels/ /tmp/wheels/
RUN /opt/platform/venv/bin/pip install --no-cache-dir --no-deps --no-compile /tmp/wheels/*.whl \
    && /opt/platform/venv/bin/pip check \
    && /opt/platform/venv/bin/python /opt/platform/bin/check_installed_packages.py /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels

COPY router/zenohd /opt/platform/bin/zenohd
COPY web/ /opt/platform/web/
COPY config/ /etc/command-platform/site/
COPY supervisord.conf /etc/command-platform/supervisord.conf

RUN chmod 0755 \
        /opt/platform/bin/zenohd \
        /opt/platform/bin/wait-for-port \
        /opt/platform/bin/check-site \
        /opt/platform/bin/stop-site \
        /opt/platform/bin/site-entrypoint \
    && mkdir -p \
        /run/command-platform/supervisor \
        /run/command-platform/site \
        /run/command-platform/resource-manager \
        /run/command-platform/device-manager \
        /run/command-platform/task-control \
        /run/command-platform/web-gateway \
    && chmod 0755 /run/command-platform \
    && chmod 0755 /run/command-platform/site \
    && chmod 0700 \
        /run/command-platform/supervisor \
        /run/command-platform/resource-manager \
        /run/command-platform/device-manager \
        /run/command-platform/task-control \
        /run/command-platform/web-gateway \
    && chown 10002:10002 /run/command-platform/resource-manager \
    && chown 10003:10003 /run/command-platform/device-manager \
    && chown 10004:10004 /run/command-platform/task-control \
    && chown 10005:10005 /run/command-platform/web-gateway

WORKDIR /opt/platform
EXPOSE 8080

ENTRYPOINT ["/opt/platform/bin/site-entrypoint"]
CMD ["/usr/bin/supervisord", "-n", "-c", "/etc/command-platform/supervisord.conf"]
