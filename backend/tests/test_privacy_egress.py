import asyncio
from hashlib import sha256
import json

import httpx
import pytest

from app.engine import hosted_benchmark_provider as hosted
from app.engine.model_provider import ProviderUnavailable
from app.engine.privacy_egress import EgressBlocked, inspect_text, prepare_egress


def envelope(text):
    return {"model":"fixture", "messages":[{"role":"user","content":text}],
            "stream":False, "temperature":0, "max_tokens":1500}


@pytest.mark.parametrize("text,category", [
    ("email fixture@example.invalid", "email"),
    ("call +91 00000 00000", "phone_or_identifier"),
    ("PAN-like ABCDE0000Z", "pan_like"),
    ("password: synthetic-value", "secret"),
    ("fullwidth ｆｉｘｔｕｒｅ＠example.invalid", "email"),
    ("fixture\u200b@example.invalid", "email"),
])
def test_blocks_without_recording_value(text, category):
    with pytest.raises(EgressBlocked) as err:
        prepare_egress(envelope(text))
    receipt=err.value.receipt
    assert receipt.status=="blocked" and category in receipt.categories
    assert receipt.payload_sha256 is None and receipt.payload_bytes==0
    assert text not in repr(receipt) and text not in str(err.value)


def test_known_value_and_safe_message():
    assert inspect_text("Summarize fictional Alice",sensitive_values=["ALICE"])==("known_sensitive_value",)
    prepared=prepare_egress(envelope("Count orders from 2025"))
    assert prepared.receipt.payload_sha256==sha256(prepared.body).hexdigest()
    assert prepared.receipt.payload_bytes==len(prepared.body)
    assert json.loads(prepared.body)["messages"][0]["content"]=="Count orders from 2025"
    assert "Count orders" not in repr(prepared)


def test_invalid_message_and_policy():
    with pytest.raises(ValueError):
        prepare_egress(envelope("ok") | {"tools":[]})
    with pytest.raises(ValueError):
        inspect_text("ok",sensitive_values=[""])


def test_wire_receipt_and_zero_dispatch_on_block(monkeypatch):
    monkeypatch.setenv("MORPHY_HOSTED_BENCHMARK_ENABLED","1")
    monkeypatch.setenv("MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED","1")
    monkeypatch.setenv("MORPHY_GROQ_API_KEY","fixture-secret")
    monkeypatch.delenv("VERCEL",raising=False)
    events=[]
    requests=[]
    previews=[]
    def handle(req):
        requests.append(req.content)
        return httpx.Response(200,json={"choices":[{"message":{"content":"ok"}}]})
    original=httpx.AsyncClient
    monkeypatch.setattr(hosted.httpx,"AsyncClient",lambda **kw:original(transport=httpx.MockTransport(handle),**kw))
    provider=hosted.create_benchmark_provider("groq","openai/gpt-oss-20b",receipt_sink=events.append,synthetic_preview_sink=lambda rid,body:previews.append((rid,body)))
    with pytest.raises(ProviderUnavailable):
        asyncio.run(provider.complete([{"role":"user","content":"fixture@example.invalid"}]))
    assert not requests and not previews and [e.status for e in events]==["blocked"]
    assert asyncio.run(provider.complete([{"role":"user","content":"Count orders"}]))=="ok"
    assert len(requests)==1
    assert previews==[(events[-1].receipt_id,requests[0])]
    assert [e.status for e in events]==["blocked","dispatch_attempted","http_response_received"]
    assert events[-1].receipt_id==events[-2].receipt_id
    assert events[-1].payload_sha256==sha256(requests[0]).hexdigest()
    assert events[-1].payload_bytes==len(requests[0])
    assert "fixture-secret" not in repr(events)


@pytest.mark.parametrize("text,category",[
    ("Synthetic SSN 000-00-0000","ssn_like"),
    ("Synthetic ID 000000000","ssn_like"),
    ("Branch TEST0000001","ifsc_like"),
    ("Pay fixture@okaxis","upi_handle"),
    ("GSTIN 22AAAAA0000A1Z5","gstin_like"),
    ("Key AKIA0000000000000000","secret"),
    ("Bot xoxb-fixture000000","secret"),
    ("\u0410AAAA0000A","pan_like"),
])
def test_independent_audit_patterns_block(text,category):
    assert category in inspect_text(text)
    with pytest.raises(EgressBlocked):
        prepare_egress(envelope(text))

@pytest.mark.parametrize("text,known",[("\u0410da","Ada"),("Ada","\u0410da"),("\u1d00da","Ada")])
def test_known_confusables_block_in_both_directions(text,known):
    assert "known_sensitive_value" in inspect_text(text,sensitive_values=(known,))
    with pytest.raises(EgressBlocked):
        prepare_egress(envelope(text),sensitive_values=(known,))
