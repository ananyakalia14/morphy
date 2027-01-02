"""Canonical offline reviewer challenges; signatures are evidence, not grants."""
import base64
import binascii
import hashlib
import hmac
import json
import secrets
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

VERSION="morphy-release-attestation-v1"
TTL=300
MAX_CHALLENGE=8192


class AttestationDenied(ValueError):
    def __init__(self):
        super().__init__("Release review attestation unavailable.")


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode()


def encode(data):
    return base64.b64encode(data).decode("ascii")


def decode(value,limit):
    if not isinstance(value,str) or len(value)>4*((limit+2)//3):
        raise AttestationDenied()
    try:
        data=base64.b64decode(value,validate=True)
    except (ValueError,binascii.Error):
        raise AttestationDenied() from None
    if len(data)>limit or encode(data)!=value:
        raise AttestationDenied()
    return data


def reviewer_key(config,org,reviewer):
    """Operator-pinned keys only. No request-provided or TOFU keys."""
    try:
        if not isinstance(config,str) or len(config)>65536:
            raise AttestationDenied()
        def reject_duplicates(pairs):
            result={}
            for key,value in pairs:
                if key in result:
                    raise AttestationDenied()
                result[key]=value
            return result
        keys=json.loads(config,object_pairs_hook=reject_duplicates)
        if type(keys) is not dict or len(keys)>256:
            raise AttestationDenied()
        seen=set()
        validated={}
        for identity,value in keys.items():
            o,a=identity.split(":")
            if str(UUID(o))!=o or str(UUID(a))!=a:
                raise AttestationDenied()
            key=decode(value,32)
            if len(key)!=32 or key in seen:
                raise AttestationDenied()
            seen.add(key)
            validated[identity]=key
        return validated[f"{org}:{reviewer}"]
    except (ValueError,TypeError,KeyError,AttributeError,RecursionError):
        raise AttestationDenied() from None


def _scope(review,reviewer,key):
    if str(review["actor_id"])==str(reviewer) or review["status"]!="proposed":
        raise AttestationDenied()
    return {"version":VERSION,"org_id":str(review["org_id"]),"job_id":str(review["job_id"]),
            "proposer_id":str(review["actor_id"]),"reviewer_id":str(reviewer),
            "revision":review["revision"],"output_positions":list(review["output_positions"]),
            "request_row_cardinality":review["request_row_cardinality"],
            "key_fingerprint":hashlib.sha256(key).hexdigest(),
            "decision":"review_attestation_only","release_enabled":False}


def _mac(secret,review,scope):
    return hmac.new(secret,canonical([review["binding_hmac"],scope]),hashlib.sha256).hexdigest()


def issue(secret,review,reviewer,key,now):
    scope=_scope(review,reviewer,key)
    scope.update(issued_at=now,expires_at=now+TTL,nonce=secrets.token_hex(16))
    return encode(canonical({**scope,"server_mac":_mac(secret,review,scope)}))


def verify(secret,review,reviewer,key,challenge,signature,now):
    try:
        raw=decode(challenge,MAX_CHALLENGE)
        proof=decode(signature,64)
        if len(proof)!=64:
            raise AttestationDenied()
        decoded=json.loads(raw)
        if type(decoded) is not dict or canonical(decoded)!=raw:
            raise AttestationDenied()
        mac=decoded.pop("server_mac")
        expected=_scope(review,reviewer,key)
        if set(decoded)!=set(expected)|{"issued_at","expires_at","nonce"}:
            raise AttestationDenied()
        if any(type(decoded[k]) is not type(v) or decoded[k]!=v for k,v in expected.items()):
            raise AttestationDenied()
        issued,expires,nonce=decoded["issued_at"],decoded["expires_at"],decoded["nonce"]
        if (type(issued) is not int or type(expires) is not int or not issued<=now<expires
            or expires-issued!=TTL or not isinstance(nonce,str) or len(nonce)!=32
            or any(c not in "0123456789abcdef" for c in nonce)):
            raise AttestationDenied()
        if not isinstance(mac,str) or not hmac.compare_digest(mac,_mac(secret,review,decoded)):
            raise AttestationDenied()
        Ed25519PublicKey.from_public_bytes(key).verify(proof,raw)
        return raw,proof
    except (ValueError,TypeError,KeyError,InvalidSignature,OverflowError,RecursionError):
        raise AttestationDenied() from None
