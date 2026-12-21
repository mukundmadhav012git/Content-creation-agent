FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .
COPY config ./config
COPY assets ./assets

RUN useradd --create-home app && mkdir -p /app/data && chown -R app /app
USER app

EXPOSE 8000
# The host sets PORT, so 8000 is only the fallback - this check asked for port 8000 while the
# service listened on 10000, so it could never pass. It also asked /health, which builds the
# whole pipeline; /ping answers from nothing.
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://localhost:%s/ping' % os.environ.get('PORT','8000'))"
ENTRYPOINT ["shoonya-agent"]
CMD ["serve"]
