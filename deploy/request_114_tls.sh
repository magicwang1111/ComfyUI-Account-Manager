#!/bin/bash
# Root-owned server key stays on 114. Export only the public CSR.
set -euo pipefail
umask 077
[[ $EUID == 0 ]]
ip -o -4 addr show | grep -Eq ' inet 172\.16\.4\.114/'
base=/etc/comfy114-tls
if [[ ! -e $base ]]; then install -d -m 700 "$base"; fi
[[ ! -L $base && $(stat -c %u:%a "$base") == 0:700 ]]
cd "$base"
if [[ ! -f server.key ]]; then
    [[ ! -e server.csr && ! -e server.crt ]]
    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out server.key 2>/dev/null
fi
[[ ! -L server.key && $(stat -c %u:%a server.key) == 0:600 ]]
if [[ ! -f server.csr ]]; then
    openssl req -new -sha256 -key server.key -subj /CN=172.16.4.114 \
        -addext 'subjectAltName=IP:172.16.4.114' -out server.csr
fi
openssl req -in server.csr -noout -verify
cmp <(openssl req -in server.csr -noout -pubkey) <(openssl pkey -in server.key -pubout)
sha256sum server.csr
