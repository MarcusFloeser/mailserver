# rspamd aus dem offiziellen rspamd-Repository (aktueller als das Debian-Paket)
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg sqlite3 \
    && curl -fsSL https://rspamd.com/apt-stable/gpg.key | gpg --dearmor -o /usr/share/keyrings/rspamd.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/rspamd.gpg] http://rspamd.com/apt-stable/ bookworm main" \
         > /etc/apt/sources.list.d/rspamd.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends rspamd \
    && apt-get purge -y gnupg && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh dkim-keys.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/dkim-keys.sh

# 11332 = Milter (Postfix), 11334 = Weboberfläche/Controller (Lernen)
EXPOSE 11332 11334
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
