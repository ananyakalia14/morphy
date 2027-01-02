import hashlib
import json

import pytest

from app.engine import privacy_results, export_codec


def payload(columns, rows):
    return json.dumps({"columns":columns,"rows":rows,"row_count":len(rows)}).encode()


def test_unclassified_is_constant_and_does_not_leak_shape_labels_or_raw_digest():
    a=payload(["name","private@example.invalid"],[["Ada",123],["Ben",456]])
    b=payload(["other"],[])
    first=privacy_results.protect_result(a)
    second=privacy_results.protect_result(b)
    assert first==second
    assert json.loads(first.body)=={"status":"withheld","columns":[],"rows":[]}
    assert first.sha256==hashlib.sha256(first.body).hexdigest()
    assert first.sha256!=hashlib.sha256(a).hexdigest()
    assert "Ada" not in repr(first)


def test_explicit_positional_numeric_projection_omits_names_and_unapproved_cells():
    data=payload(["public_total","public_total","secret@example.invalid"],
                 [["Ada",12,999],["Ben",2.5,888]])
    preview=privacy_results.protect_result(data,approved_numeric_positions=(1,),
                                           allow_row_cardinality=True)
    assert json.loads(preview.body)=={"status":"projected","columns":["metric_1"],
                                      "rows":[[12],[2.5]],"row_count":2}
    assert b"public_total" not in preview.body and b"Ada" not in preview.body
    assert b"999" not in preview.body and b"secret" not in preview.body
    assert preview.sha256==hashlib.sha256(preview.body).hexdigest()
    assert privacy_results.protect_result(data,approved_numeric_positions=(1,))==privacy_results.protect_result(data)


@pytest.mark.parametrize("value",["Ada","123",True,None,123456789,123456789.0,1234567890,1e20])
def test_approved_column_type_or_sensitive_id_failure_withholds_entire_result(value):
    data=payload(["metric"],[[5],[value]])
    preview=privacy_results.protect_result(data,approved_numeric_positions=(0,),
                                          allow_row_cardinality=True)
    assert preview==privacy_results.protect_result(data)
    assert b"row_count" not in preview.body


@pytest.mark.parametrize("positions",[(True,),(0,0),(-1,),(1,),[0],("0",)])
def test_invalid_position_policy(positions):
    with pytest.raises(privacy_results.ResultPrivacyError):
        privacy_results.protect_result(payload(["metric"],[[2]]),
            approved_numeric_positions=positions,allow_row_cardinality=True)


@pytest.mark.parametrize("bad",[b'{"columns":["a"],"rows":[[1,2]],"row_count":1}',
    b'{"columns":["a"],"rows":[[NaN]],"row_count":1}',b"invalid"])
def test_malformed_artifacts_rejected(bad):
    with pytest.raises(export_codec.ExportError):
        privacy_results.protect_result(bad)
