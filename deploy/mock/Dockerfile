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
    && groupadd --system --gid 10001 platform \
    && useradd --system --uid 10001 --gid platform --home-dir /opt/platform --shell /usr/sbin/nologin platform

COPY requirements.txt /tmp/requirements.txt
RUN python -m venv /opt/platform/venv \
    && /opt/platform/venv/bin/pip install \
        --no-cache-dir \
        --require-hashes \
        --only-binary=:all: \
        --index-url "${PIP_INDEX_URL}" \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY wheels/ /tmp/wheels/
RUN /opt/platform/venv/bin/pip install --no-cache-dir --no-deps --no-compile /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels

COPY router/zenohd /opt/platform/bin/zenohd
COPY bin/ /opt/platform/bin/
COPY web/ /opt/platform/web/
COPY config/ /etc/command-platform/
COPY supervisord.conf /etc/command-platform/supervisord.conf

RUN chmod 0755 /opt/platform/bin/zenohd /opt/platform/bin/wait-for-port \
    && mkdir -p /run/command-platform \
    && chown platform:platform /run/command-platform

WORKDIR /opt/platform
EXPOSE 8080

CMD ["/usr/bin/supervisord", "-n", "-c", "/etc/command-platform/supervisord.conf"]
