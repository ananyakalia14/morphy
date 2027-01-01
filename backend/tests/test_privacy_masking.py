import hashlib
import json

import pytest

from app.engine import privacy_assessment as pa,privacy_masking as pm,privacy_results as pr

ROWS=[["synthetic@example.test","private-value","secret data"]]*5
P=pa.PrivacyAssessment((pa.OutputAssessment(0,"PII",False,False,True),
                         pa.OutputAssessment(1,"CONFIDENTIAL_ORG",False,False,True),
                         pa.OutputAssessment(2,"AUTH_CREDENTIAL",False,False,True)),True,True)


def envelope(rows,columns=None):
    return json.dumps({"columns":columns or ["email","internal_notes","password"],
                       "rows":rows,"row_count":len(rows)}).encode()


def withheld(payload,assessment=P,policy=None):
    p=pm.transform_result(payload,assessment,policy)
    assert p.body==pr.protect_result(payload).body
    return p


def test_constant_mask_hides_type_length_null_and_labels():
    policy=pm.MaskingPolicy(mask_positions=(1,),permit_row_cardinality=True)
    rows=[["x","long raw content","hidden"],["x",None,"hidden"],["x",123,"hidden"],
          ["x",True,"hidden"],["x","tiny","hidden"]]
    output=pm.transform_result(envelope(rows),P,policy)
    assert json.loads(output.body)=={"status":"masked_local","columns":["field_1"],
                                      "rows":[["[MASKED]"]]*5,"row_count":5}
    assert b"long raw content" not in output.body and b"internal_notes" not in output.body
    assert output.sha256==hashlib.sha256(output.body).hexdigest()
    assert output.sha256!=hashlib.sha256(envelope(rows)).hexdigest()
    assert "raw content" not in repr(output)


def test_tokens_link_only_within_projection_and_position():
    policy=pm.MaskingPolicy(mask_positions=(1,),token_positions=(0,),
                            permit_row_cardinality=True,permit_within_projection_linkability=True)
    a=pm.transform_result(envelope(ROWS),P,policy)
    b=pm.transform_result(envelope(ROWS),P,policy)
    x,y=json.loads(a.body),json.loads(b.body)
    assert x["status"]==y["status"]=="masked_local"
    assert len({row[0] for row in x["rows"]})==1
    assert x["rows"][0][0].startswith("tok_") and len(x["rows"][0][0])==36
    assert x["rows"][0][0]!=y["rows"][0][0]
    assert all(row[1]=="[MASKED]" for row in x["rows"])
    assert b"synthetic@example.test" not in a.body and b"private-value" not in a.body
    assert b"secret data" not in a.body


def test_same_value_different_positions_and_joint_groups():
    assessment=pa.PrivacyAssessment((pa.OutputAssessment(0,"PII",False,False,True),
                                     pa.OutputAssessment(1,"PII",False,False,True)),True,True)
    policy=pm.MaskingPolicy(token_positions=(0,1),permit_row_cardinality=True,
                            permit_within_projection_linkability=True)
    cols=["name","contact"]
    p=pm.transform_result(envelope([["same","same"]]*5,cols),assessment,policy)
    row=json.loads(p.body)["rows"][0]
    assert row[0]!=row[1]
    # Each marginal value occurs at least five times; joint groups do not.
    rows=[["a","c"]]*3+[["a","d"]]*3+[["b","c"]]*3+[["b","d"]]*3
    withheld(envelope(rows,cols),assessment,policy)


def test_reorders_by_ephemeral_tokens_not_input_row_order():
    policy=pm.MaskingPolicy(token_positions=(0,),permit_row_cardinality=True,
                            permit_within_projection_linkability=True)
    rows=[["b","other","x"]]*5+[["a","other","x"]]*5
    result=json.loads(pm.transform_result(envelope(rows),P,policy).body)
    assert result["status"]=="masked_local"
    assert result["rows"]==sorted(result["rows"])


@pytest.mark.parametrize("policy",[
    None,pm.MaskingPolicy(mask_positions=(1,)),
    pm.MaskingPolicy(mask_positions=(2,),permit_row_cardinality=True),
    pm.MaskingPolicy(token_positions=(1,),permit_row_cardinality=True,permit_within_projection_linkability=True),
    pm.MaskingPolicy(token_positions=(0,),permit_row_cardinality=True),
    pm.MaskingPolicy(mask_positions=(True,),permit_row_cardinality=True),
    pm.MaskingPolicy(mask_positions=(1,1),permit_row_cardinality=True),
    pm.MaskingPolicy(mask_positions=(3,),permit_row_cardinality=True),
    pm.MaskingPolicy(mask_positions=(0,),token_positions=(0,),permit_row_cardinality=True,permit_within_projection_linkability=True),
    pm.MaskingPolicy(mask_positions=(1,),permit_row_cardinality=True,minimum_group_size=4),
])
def test_policy_denials_identical(policy):
    withheld(envelope(ROWS),P,policy)


@pytest.mark.parametrize("raw",[None,24,True,"", "x"*1025,"sk-fake-secretkey123", "\ud800"])
def test_unsupported_or_credential_token_fails_closed(raw):
    policy=pm.MaskingPolicy(token_positions=(0,),permit_row_cardinality=True,
                            permit_within_projection_linkability=True)
    withheld(envelope([[raw,"other","secret"]]*5),P,policy)


def test_unresolved_computed_or_small_groups_withheld():
    mask=pm.MaskingPolicy(mask_positions=(1,),permit_row_cardinality=True)
    token=pm.MaskingPolicy(token_positions=(0,),permit_row_cardinality=True,
                           permit_within_projection_linkability=True)
    withheld(envelope(ROWS[:4]),P,mask)
    withheld(envelope(ROWS),pa.PrivacyAssessment(),mask)
    computed=pa.PrivacyAssessment((pa.OutputAssessment(0,"PII",False,False,False),*P.columns[1:]),True,True)
    withheld(envelope(ROWS),computed,token)
    withheld(envelope(ROWS[:-1]+[["different","other","secret"]]),P,token)


def test_collision_withholds_and_live_never_releases(monkeypatch):
    policy=pm.MaskingPolicy(token_positions=(0,),permit_row_cardinality=True,
                            permit_within_projection_linkability=True)
    monkeypatch.setattr(pm,"_token",lambda *args:"tok_collision")
    payload=envelope(ROWS+[["different","other","secret"]]*5)
    withheld(payload,P,policy)
    assert pr.protect_assessed_result(envelope(ROWS),P)==pr.protect_result(envelope(ROWS))


def test_filtered_query_shape_blocks_local_masking():
    policy=pm.MaskingPolicy(mask_positions=(1,),permit_row_cardinality=True)
    withheld(envelope(ROWS),pa.PrivacyAssessment(P.columns,True,False),policy)
