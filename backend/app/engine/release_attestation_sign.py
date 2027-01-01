"""Offline interactive signing utility; never reads network or provider secrets."""
import argparse
import getpass
import hashlib
import json
from pathlib import Path
import sys
import time

from cryptography.hazmat.primitives.serialization import load_pem_private_key,Encoding,PublicFormat
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .release_attestation import decode,encode,canonical,MAX_CHALLENGE,VERSION,TTL


def main():
    parser=argparse.ArgumentParser(description="Sign independent review evidence (not a release grant).")
    parser.add_argument("--challenge-file",required=True,type=Path)
    parser.add_argument("--key-file",required=True,type=Path,help="Encrypted Ed25519 PEM held offline.")
    args=parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("Interactive terminal required.")
    try:
        with args.challenge_file.open("rb") as stream:
            token=stream.read(12000).decode("ascii").strip()
        raw=decode(token,MAX_CHALLENGE)
        scope=json.loads(raw)
        if (canonical(scope)!=raw or scope["version"]!=VERSION or scope["release_enabled"] is not False
            or scope["decision"]!="review_attestation_only" or scope["proposer_id"]==scope["reviewer_id"]
            or not scope["issued_at"]<=int(time.time())<scope["expires_at"]
            or scope["expires_at"]-scope["issued_at"]!=TTL):
            raise ValueError()
        with args.key_file.open("rb") as stream:
            pem=stream.read(16385)
        if len(pem)>16384:
            raise ValueError()
        password=getpass.getpass("Offline key passphrase: ")
        if not password:
            raise ValueError()
        key=load_pem_private_key(pem,password=password.encode())
        if not isinstance(key,Ed25519PrivateKey):
            raise ValueError()
        pub=key.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)
        if hashlib.sha256(pub).hexdigest()!=scope["key_fingerprint"]:
            raise ValueError()
        # Print canonical JSON to escape control characters; never print secret.
        print(json.dumps({k:v for k,v in scope.items() if k!="server_mac"},indent=2,ensure_ascii=True))
        print("Review the proposal independently. This signature does NOT permit disclosure.")
        phrase=f"ATTEST {scope['job_id']} {scope['revision']}"
        if input(f"Type {phrase} to sign: ")!=phrase:
            raise ValueError()
        if int(time.time())>=scope["expires_at"]:
            raise ValueError()
        print(json.dumps({"challenge":token,"signature":encode(key.sign(raw))}))
    except (ValueError,TypeError,KeyError,OSError,UnicodeError):
        parser.exit(1,"Review signing cancelled or invalid.\n")


if __name__=="__main__":
    main()
