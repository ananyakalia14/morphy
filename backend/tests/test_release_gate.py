import json
from datetime import datetime,timezone
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.engine import release_gate as gate,release_attestation as ra,privacy_assessment as pa


def fixture():
    org,job,owner,reviewer=map(str,(uuid4(),uuid4(),uuid4(),uuid4()))
    review={"org_id":org,"job_id":job,"actor_id":owner,"status":"proposed","revision":1,
            "output_positions":[0],"request_row_cardinality":True,"binding_hmac":"a"*64}
    signer=Ed25519PrivateKey.generate()
    key=signer.public_key().public_bytes_raw()
    secret=b"s"*32
    raw=ra.decode(ra.issue(secret,review,reviewer,key,100),ra.MAX_CHALLENGE)
    proof={"org_id":org,"job_id":job,"revision":1,"proposer_id":owner,"reviewer_id":reviewer,
           "attested_at":datetime.fromtimestamp(110,timezone.utc),"challenge":raw,
           "signature":signer.sign(raw),"reviewer_public_key":key}
    return review,proof,key,secret


def test_current_evidence_requires_exact_revision_key_and_freshness():
    review,evidence,key,secret=fixture()
    gate.verify_evidence(secret,review,evidence,key,500) # challenge expired; evidence still fresh
    for now in (109,1010):
        with pytest.raises(gate.GateDenied):
            gate.verify_evidence(secret,review,evidence,key,now)
    for field,value in (("revision",2),("status","revoked"),("binding_hmac","b"*64),
                        ("output_positions",[1]),("actor_id",str(uuid4()))):
        with pytest.raises(gate.GateDenied):
            gate.verify_evidence(secret,{**review,field:value},evidence,key,500)
    with pytest.raises(gate.GateDenied):
        gate.verify_evidence(secret,review,evidence,b"x"*32,500)
    with pytest.raises(gate.GateDenied):
        gate.verify_evidence(secret,review,{**evidence,"signature":b"x"*64},key,500)
    with pytest.raises(gate.GateDenied):
        gate.verify_evidence(secret,review,{**evidence,"attested_at":datetime.fromtimestamp(400,timezone.utc)},key,500)


def payload(rows):
    return json.dumps({"columns":["amount"],"rows":rows,"row_count":len(rows)}).encode()


def test_only_local_constant_mask_candidate_no_raw_projection():
    review,*_=fixture()
    assessment=pa.PrivacyAssessment((pa.OutputAssessment(0,"NONE",False,False,True),),True,True)
    assert gate.evaluate(payload([[20]]*5),assessment,review)=="dry_run_passed"
    assert gate.evaluate(payload([[20]]*4),assessment,review)=="withheld"
    assert gate.evaluate(payload([[123456789]]*5),assessment,review)=="withheld"
    assert gate.evaluate(payload([[20]]*5),pa.PrivacyAssessment(assessment.columns,True,False),review)=="withheld"
    assert gate.evaluate(payload([[20]]*5),pa.PrivacyAssessment(),review)=="withheld"
    assert gate.evaluate(payload([[20]]*5),assessment,{**review,"request_row_cardinality":False})=="withheld"
    assert gate.evaluate(b"bad",assessment,review)=="withheld"
