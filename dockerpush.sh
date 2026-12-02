#!/bin/bash
VER=1.0.1
docker push ghcr.io/marcusfloeser/mailserver:$VER
docker push ghcr.io/marcusfloeser/mailserver-radicale:$VER
docker push ghcr.io/marcusfloeser/mailserver-rspamd:$VER
docker push ghcr.io/marcusfloeser/mailserver-admin:$VER
