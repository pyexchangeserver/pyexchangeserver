# Private recursive resolver for rspamd (DNSBL/URIBL lookups must not go through shared resolvers,
# which Spamhaus and DNSWL refuse). Runs only on the rspamd docker network; never published.
FROM alpine:3.24.2
RUN apk add --no-cache unbound dnssec-root
COPY unbound.conf /etc/unbound/unbound.conf
EXPOSE 53/udp 53/tcp
CMD ["unbound", "-d", "-c", "/etc/unbound/unbound.conf"]
