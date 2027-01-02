# syntax=docker/dockerfile:1
FROM node:22.24.0-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS build
WORKDIR /src
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

# Caddy, built here because official builds keep the Go version and libraries of
# their release day. Dependabot updates Go and Caddy. To update a library Caddy
# uses, in web/caddy: go get MODULE@VERSION && go mod tidy
FROM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS caddy
WORKDIR /src
COPY caddy/go.mod caddy/go.sum caddy/main.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o /caddy .

FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
# The base is pinned, so security updates since then come from here. mailcap has
# the list of file types that Caddy reads.
RUN apk upgrade --no-cache && apk add --no-cache mailcap
ENV XDG_CONFIG_HOME=/config XDG_DATA_HOME=/data
COPY --from=caddy /caddy /usr/bin/caddy
COPY Caddyfile /etc/caddy/Caddyfile
COPY --from=build /src/dist /srv
WORKDIR /srv
USER 65534:65534
EXPOSE 8000
HEALTHCHECK --interval=2s --timeout=2s --retries=15 \
    CMD wget -q --spider http://127.0.0.1:8000/ || exit 1
CMD ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]
