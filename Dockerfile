# Pinned by digest for reproducibility; Dependabot bumps the digest when the tag moves,
# and the apt upgrade below covers Debian security uploads inside the same base.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# The official slim image often lags security uploads in its Debian base; the Trivy
# gate fails on fixable HIGH/CRITICAL findings, so pull the patched packages at build
# time instead of shipping a known-vulnerable OpenSSL. Dependabot keeps the tag fresh.
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 voicekit \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin voicekit

WORKDIR /app

COPY pyproject.toml README.md trunks.yaml.example ./
COPY src/ ./src/
COPY sample/ ./sample/

RUN pip install --no-cache-dir .

# Ship the example as the default config so the image runs out of the box; mount your
# real trunks.yaml over it at runtime (it is gitignored and excluded by .dockerignore).
COPY trunks.yaml.example /app/trunks.yaml

USER 10001:10001

EXPOSE 9100

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('VOICEKIT_HTTP_PORT', '9100'); urllib.request.urlopen(f'http://127.0.0.1:{port}/readyz', timeout=2)"

CMD ["voicekit", "serve"]
