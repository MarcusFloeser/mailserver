FROM python:3.13-alpine

# su-exec: Rechte beim Start als root korrigieren, dann als 'radicale' laufen
RUN apk add --no-cache su-exec \
    && pip install --no-cache-dir "radicale>=3.4,<4" ldap3 \
    && adduser -D -H -h /data -u 5232 radicale \
    && mkdir -p /etc/radicale /data

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

VOLUME /data
EXPOSE 5232
ENTRYPOINT ["/entrypoint.sh"]
