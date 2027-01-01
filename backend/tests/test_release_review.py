import json
import pytest

from app.engine import release_review as rr, privacy_assessment as pa, privacy_results as pr


def payload(rows):
    return json.dumps({"columns":["label","metric"],"rows":rows,"row_count":len(rows)}).encode()


ASSESSMENT=pa.PrivacyAssessment((pa.OutputAssessment(0,"PII",False,False,True),
                                 pa.OutputAssessment(1,"NONE",False,False,True)),True,True)


def test_numeric_candidate_only_never_grants_release():
    data=payload([["synthetic",12]]*5)
    assert rr.candidate_positions(data,ASSESSMENT,(1,),True)==(1,)
    assert pr.protect_assessed_result(data,ASSESSMENT)==pr.protect_result(data)


@pytest.mark.parametrize("positions,cardinality",[((),True),((0,),True),((1,1),True),((True,),True),
                                                   ((2,),True),((-1,),True),((1,),False)])
def test_invalid_or_sensitive_positions_rejected(positions,cardinality):
    with pytest.raises(rr.ReviewDenied):
        rr.candidate_positions(payload([["synthetic",12]]*5),ASSESSMENT,positions,cardinality)


@pytest.mark.parametrize("value",[True,None,"12",123456789,1e10])
def test_not_safe_numeric_candidate(value):
    with pytest.raises(rr.ReviewDenied):
        rr.candidate_positions(payload([["synthetic",value]]*5),ASSESSMENT,(1,),True)


def test_unknown_empty_or_shape_mismatch_rejected():
    for assessment in (None,pa.PrivacyAssessment(),pa.PrivacyAssessment(ASSESSMENT.columns[:1],True)):
        with pytest.raises(rr.ReviewDenied):
            rr.candidate_positions(payload([["x",10]]*5),assessment,(1,),True)
    with pytest.raises(rr.ReviewDenied):
        rr.candidate_positions(payload([]),ASSESSMENT,(1,),True)


def test_binding_changes_with_scope_and_every_manifest_revision():
    fields=["org_id","id","actor_id","database_id","plan_hash","policy_version","schema_version",
            "manifest_epoch","plaintext_sha256","ciphertext_sha256","object_key","result_key_version"]
    row={key:"original" for key in fields}
    original=rr.binding_fields(row,(1,),True)
    for key in fields:
        assert rr.binding_fields({**row,key:"modified"},(1,),True)!=original
    assert rr.binding_fields(row,(0,),True)!=original
    assert rr.binding_fields(row,(1,),False)!=original

def test_small_or_complex_review_candidates_denied():
    for count in range(1,5):
        with pytest.raises(rr.ReviewDenied):
            rr.candidate_positions(payload([["x",10]]*count),ASSESSMENT,(1,),True)
    with pytest.raises(rr.ReviewDenied):
        rr.candidate_positions(payload([["x",10]]*5),pa.PrivacyAssessment(ASSESSMENT.columns,True,False),(1,),True)
