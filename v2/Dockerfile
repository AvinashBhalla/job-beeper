FROM node:22-bookworm-slim AS better-auth

WORKDIR /app/auth-better
COPY auth-better/package.json auth-better/package-lock.json ./
RUN npm ci --omit=dev
COPY auth-better/auth.mjs auth-better/server.mjs ./

FROM python:3.12-slim-bookworm

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

COPY v2/requirements.txt /app/v2/requirements.txt
RUN pip install --no-cache-dir -r /app/v2/requirements.txt

COPY v2 /app/v2
COPY v2/config.prod.json /app/v2/config.json
COPY dashboard /app/dashboard
COPY --from=better-auth /usr/local/bin/node /usr/local/bin/node
COPY --from=better-auth /app/auth-better /app/auth-better
RUN chmod -R a+rX /app/dashboard
RUN mkdir -p /data

ENV JOB_RADAR_DB=/data/jobs.db
EXPOSE 8000

CMD ["python", "-m", "v2.entrypoint"]
