# jellyboost-grab: Python standard library only, plus ffmpeg (ffprobe measures the files).
#   docker build -t jellyboost-grab .
FROM python:3.12.7-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

# 1001:1002 owns the library and Deluge's files on the NAS: files we write there are theirs too.
RUN groupadd --gid 1002 grab \
 && useradd --uid 1001 --gid 1002 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin grab \
 && mkdir /data && chown 1001:1002 /data

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

WORKDIR /app
COPY service/jellyboost_grab /app/jellyboost_grab

USER 1001:1002
VOLUME /data
EXPOSE 7980

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:7980/health', timeout=4).read()"]

CMD ["python", "-m", "jellyboost_grab"]
