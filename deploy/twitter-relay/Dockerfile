ARG BASE_IMAGE=python:3.13-alpine@sha256:399babc8b49529dabfd9c922f2b5eea81d611e4512e3ed250d75bd2e7683f4b0
FROM ${BASE_IMAGE}

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src:/app
WORKDIR /app

COPY services/twitter_relay/requirements.txt services/twitter_relay/requirements.txt
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    --requirement services/twitter_relay/requirements.txt

COPY services/twitter_relay/*.py services/twitter_relay/
COPY src/wechatrebot_manager/__init__.py src/wechatrebot_manager/licensing-channel.json src/wechatrebot_manager/
COPY src/wechatrebot_manager/licensing/__init__.py src/wechatrebot_manager/licensing/protocol.py src/wechatrebot_manager/licensing/

USER 10002:10002
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import json,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8093/health',timeout=3); assert json.load(r)['data']['status']=='ok'"

ENTRYPOINT ["python", "-m", "services.twitter_relay"]
CMD ["--host", "0.0.0.0", "--port", "8093", "--cache-dir", "/cache/media"]
