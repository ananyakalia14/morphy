import json
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.engine import release_attestation as ra


def fixture():
    owner,reviewer,org,job=map(str,(uuid4(),uuid4(),uuid4(),uuid4()))
    review={"actor_id":owner,"org_id":org,"job_id":job,"status":"proposed","revision":1,
            "output_positions":[1],"request_row_cardinality":True,"binding_hmac":"a"*64}
    key=Ed25519PrivateKey.generate()
    pub=key.public_key().public_bytes_raw()
    secret=b"s"*32
    token=ra.issue(secret,review,reviewer,pub,100)
    proof=ra.encode(key.sign(ra.decode(token,ra.MAX_CHALLENGE)))
    return review,reviewer,key,pub,secret,token,proof


def test_valid_proof_and_key_registry():
    r,a,k,p,s,t,proof=fixture()
    registry=json.dumps({f"{r['org_id']}:{a}":ra.encode(p)})
    assert ra.reviewer_key(registry,r["org_id"],a)==p
    raw,sig=ra.verify(s,r,a,p,t,proof,101)
    assert len(sig)==64 and json.loads(raw)["release_enabled"] is False
    with pytest.raises(ra.AttestationDenied):
        ra.reviewer_key(registry,r["org_id"],r["actor_id"])
    with pytest.raises(ra.AttestationDenied):
        ra.reviewer_key(json.dumps({f"{r['org_id']}:{a}":ra.encode(p),
                                   f"{r['org_id']}:{r['actor_id']}":ra.encode(p)}),r["org_id"],a)


@pytest.mark.parametrize("field,new", [("revision",2),("status","revoked"),("binding_hmac","b"*64),
                                       ("output_positions",[0]),("request_row_cardinality",False),
                                       ("job_id",str(uuid4())),("org_id",str(uuid4())),
                                       ("actor_id",str(uuid4()))])
def test_proof_bound_to_exact_review(field,new):
    r,a,k,p,s,t,proof=fixture()
    with pytest.raises(ra.AttestationDenied):
        ra.verify(s,{**r,field:new},a,p,t,proof,101)


def test_expiry_wrong_key_self_attestation_and_forgery():
    r,a,k,p,s,t,proof=fixture()
    for now in (99,400,401):
        with pytest.raises(ra.AttestationDenied):
            ra.verify(s,r,a,p,t,proof,now)
    with pytest.raises(ra.AttestationDenied):
        ra.issue(s,r,r["actor_id"],p,100)
    with pytest.raises(ra.AttestationDenied):
        ra.verify(s,r,a,Ed25519PrivateKey.generate().public_key().public_bytes_raw(),t,proof,101)
    with pytest.raises(ra.AttestationDenied):
        ra.verify(s,r,a,p,t,ra.encode(b"z"*64),101)
    scope=json.loads(ra.decode(t,ra.MAX_CHALLENGE))
    scope["output_positions"]=[0]
    fake=ra.canonical(scope)
    with pytest.raises(ra.AttestationDenied):
        ra.verify(s,r,a,p,ra.encode(fake),ra.encode(k.sign(fake)),101)
