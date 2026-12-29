#!/bin/bash
# Publish a signed DER revocation list only. The HTTP responder has no CA access.
set -euo pipefail
umask 077
[[ $EUID == 0 ]]
cd /root/comfy114-ca
exec 8>crl.lock
flock -n 8
install -d -m 755 /var/lib/am114-crl
if [[ ! -f index.txt ]]; then
    [[ ! -e crlnumber ]]
    touch index.txt
    echo 1000 > crlnumber
fi
cat >crl.cnf <<'EOF'
[ca]
default_ca = root
[root]
database = index.txt
crlnumber = crlnumber
certificate = root.crt
default_md = sha384
default_crl_days = 7
crl_extensions = crl_ext
[crl_ext]
authorityKeyIdentifier = keyid:always
EOF
openssl ca -gencrl -config crl.cnf -keyfile <(systemd-creds decrypt --name=comfy114-root issuer.cred -) -out latest.pem
openssl crl -in latest.pem -verify -CAfile root.crt -noout
openssl crl -in latest.pem -outform DER -out /var/lib/am114-crl/next.der
chmod 644 /var/lib/am114-crl/next.der
mv -T /var/lib/am114-crl/next.der /var/lib/am114-crl/114.crl
