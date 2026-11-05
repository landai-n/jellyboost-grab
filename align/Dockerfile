# jellyboost-align: the heavy tools of the subtitle and dub alignment (ffsubsync, alass, mkvmerge), in one
# throwaway container with no network. The Python package inside is still called arr_align.
# Build: docker build -t jellyboost-align align
FROM rust:1.79-slim-bookworm AS alass
RUN cargo install alass-cli --version 2.0.0 --locked --root /opt/alass

FROM python:3.12.7-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg mkvtoolnix \
 && rm -rf /var/lib/apt/lists/*
# webrtcvad (an ffsubsync dependency) builds from source (gcc only for the install) and
# imports pkg_resources (setuptools)
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
 && pip install --no-cache-dir numpy==1.26.4 scipy==1.13.1 ffsubsync==0.4.25 setuptools==69.5.1 \
 && apt-get purge -y gcc libc6-dev && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
COPY --from=alass /opt/alass/bin/alass-cli /usr/local/bin/alass-cli
COPY arr_align /opt/arr-align/arr_align
COPY test /opt/arr-align/test
ENV PYTHONPATH=/opt/arr-align HOME=/tmp PYTHONDONTWRITEBYTECODE=1
WORKDIR /tmp
ENTRYPOINT ["python3", "-m", "arr_align"]
