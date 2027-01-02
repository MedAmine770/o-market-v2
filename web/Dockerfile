# syntax=docker/dockerfile:1
FROM node:26.15.1-alpine AS build
WORKDIR /src
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM caddy:2.10.2-alpine
# Port 8000 needs no capability, and a file that has one can't start without it.
RUN setcap -r /usr/bin/caddy
COPY Caddyfile /etc/caddy/Caddyfile
COPY --from=build /src/dist /srv
USER 65534:65534
EXPOSE 8000
HEALTHCHECK --interval=2s --timeout=2s --retries=15 \
    CMD wget -q --spider http://127.0.0.1:8000/ || exit 1
