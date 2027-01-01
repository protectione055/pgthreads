# pgthreads itself in a container.  Use it through compose.yaml at the top
# of the repository: `docker compose up -d`, then open http://localhost:8765.
#
# Sandboxes are sibling containers on the host's Docker, reached through the
# socket that compose.yaml mounts.  Whoever controls this container can use
# that socket, so it is as powerful as root on the Docker host.

FROM docker:29-cli AS docker-cli

FROM python:3.12-slim
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY pgthreads /app/pgthreads
COPY docker /app/docker
COPY bin /app/bin
RUN ln -s /app/bin/pgthreads /usr/local/bin/pgthreads \
    && useradd --create-home --uid 1000 --shell /usr/sbin/nologin pgthreads \
    && mkdir -p /data \
    && chown -R pgthreads:pgthreads /data /app

ENV PGTHREADS_DATA=/data \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8765
USER pgthreads

# 0.0.0.0 inside the container; compose publishes the port on the host's
# 127.0.0.1 only.
CMD ["pgthreads", "serve", "--host", "0.0.0.0", "--port", "8765"]
