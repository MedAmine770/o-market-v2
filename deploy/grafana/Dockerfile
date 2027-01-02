# The official image plus the Alpine security updates released since. Grafana
# itself is the base image's.
FROM grafana/grafana:12.4.18@sha256:89a5cff883122647a8e6bedd628d747264cc657c0bdedc04e9e281388bff8dcc
USER root
RUN apk upgrade --no-cache
USER 472
