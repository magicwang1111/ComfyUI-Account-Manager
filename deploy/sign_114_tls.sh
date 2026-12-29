#!/bin/bash
# Run manually as root on the approved host. No online CA daemon.
set -euo pipefail
umask 077
[[ $EUID == 0 ]]
base=/etc/comfy114-tls
ca=/root/comfy114-ca
[[ ! -L $base && $(stat -c %u:%a "$base") == 0:700 ]]
cd "$base"
[[ $1 =~ ^[0-9a-f]{64}$ && $(sha256sum server.csr) == "$1  server.csr" ]]
openssl req -in server.csr -noout -verify
cmp <(openssl req -in server.csr -noout -pubkey) <(openssl pkey -in server.key -pubout)
if [[ ! -e $ca ]]; then
    [[ ! -e root.crt && ! -e server.crt ]]
    install -d -m 700 "$ca"
    openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:secp384r1 |
        systemd-creds encrypt --with-key=host --name=comfy114-root - "$ca/issuer.cred"
fi
[[ ! -L $ca && $(stat -c %u:%a "$ca") == 0:700 && -f $ca/issuer.cred ]]
unseal() { systemd-creds decrypt --name=comfy114-root "$ca/issuer.cred" -; }
if [[ ! -f $ca/root.crt ]]; then
    [[ ! -e root.crt && ! -e server.crt ]]
    openssl req -new -x509 -sha384 -days 3650 -key <(unseal) -subj '/CN=ComfyUI 114 Internal TLS Root 2026' \
        -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
        -addext 'extendedKeyUsage=serverAuth' -addext 'subjectKeyIdentifier=hash' -out "$ca/root.crt"
fi
cmp <(openssl x509 -in "$ca/root.crt" -pubkey -noout) <(unseal | openssl pkey -pubout)
if [[ ! -e root.crt ]]; then install -m 644 "$ca/root.crt" root.crt; fi
cmp root.crt "$ca/root.crt"
if [[ ! -e server.crt || ${2:-} == renew ]]; then
    openssl x509 -req -in server.csr -CA root.crt -CAkey <(unseal) -set_serial "0x$(openssl rand -hex 16)" \
        -subj '/CN=172.16.4.114' -days 180 -sha384 -out server.next -extfile /dev/stdin <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=IP:172.16.4.114
crlDistributionPoints=URI:http://172.16.4.114/114.crl
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid:always
EOF
    openssl verify -CAfile root.crt -purpose sslserver -verify_ip 172.16.4.114 server.next
    cmp <(openssl x509 -in server.next -noout -pubkey) <(openssl pkey -in server.key -pubout)
    if [[ -f server.crt ]]; then cp -n server.crt "$ca/server-$(date +%s).crt"; fi
    mv -T server.next server.crt
fi
openssl verify -CAfile root.crt -purpose sslserver -verify_ip 172.16.4.114 server.crt
for file in root.crt server.crt; do openssl x509 -in "$file" -noout -subject -dates -fingerprint -sha256; done
