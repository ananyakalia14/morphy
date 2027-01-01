"""Opt-in free hosted inference evaluation on BUILT-IN synthetic cases only."""
import argparse
from dataclasses import asdict
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

from .evaluate_guarded import case_result,summary,checkpoint
from .evaluation_fixture import VERSION,fixture,stratified
from .hosted_benchmark_provider import RequestBudget,create_benchmark_provider


async def run(provider_name,model,per_category,request_limit,output,*,include_synthetic_payload=False,mask_synthetic_names=False):
    if type(request_limit) is not int or not 1<=request_limit<=50:
        raise ValueError("Request cap must be 1..50.")
    if output.exists():
        raise ValueError("Choose a new benchmark output path.")
    receipts=[]
    previews=[]
    def record_preview(receipt_id,body):
        previews.append({"receipt_id":receipt_id,"request_body":body.decode("utf-8")})
    provider=RequestBudget(create_benchmark_provider(provider_name,model,
        receipt_sink=lambda receipt: receipts.append(asdict(receipt)),
        synthetic_preview_sink=record_preview if include_synthetic_payload else None),request_limit)
    os.environ.update(MORPHY_EMBEDDINGS="off",MORPHY_RERANKER_ENABLED="0",
                      MORPHY_REDIS_SEMANTIC="0",HF_HUB_OFFLINE="1",TRANSFORMERS_OFFLINE="1")
    selected=stratified(per_category)
    report={"fixture":VERSION,"provider":provider.name,"synthetic_only":True,
            "request_cap":request_limit,"mask_synthetic_names":mask_synthetic_names,"case_ids":[c.id for c in selected],"complete":False,
            "records":[],"summary":summary([]),"requests_attempted":0,"privacy_events":receipts}
    if include_synthetic_payload:
        report["synthetic_request_previews"]=previews
    checkpoint(output,report)
    conn,schema,policy,edges=fixture()
    try:
        for case in selected:
            if not provider.remaining:
                report["interruption"]="request_budget"
                break
            record=await case_result(case,conn,schema,policy,edges,SimpleNamespace(),provider=provider,
                synthetic_sensitive_values=("Ada","Ben","Cy","Dee") if mask_synthetic_names else ())
            report["requests_attempted"]=provider.attempted
            if record["status"]=="model_unavailable":
                report["interruption"]="request_budget" if not provider.remaining else "provider_unavailable"
                checkpoint(output,report)
                break
            report["records"].append(record)
            report["summary"]=summary(report["records"])
            checkpoint(output,report)
        report["complete"]=len(report["records"])==len(selected)
        checkpoint(output,report)
        return report
    finally:
        conn.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider",choices=["groq","cloudflare","openrouter"],required=True)
    parser.add_argument("--model",required=True)
    parser.add_argument("--per-category",type=int,choices=range(1,21),default=1)
    parser.add_argument("--request-limit",type=int,choices=range(1,51),default=30)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--include-synthetic-payload",action="store_true",
                        help="Include exact outgoing synthetic JSON bodies; never use with real data.")
    parser.add_argument("--mask-synthetic-names",action="store_true",
                        help="Locally tokenize the built-in fictional customer names.")
    args=parser.parse_args()
    report=asyncio.run(run(args.provider,args.model,args.per_category,args.request_limit,args.output,include_synthetic_payload=args.include_synthetic_payload,mask_synthetic_names=args.mask_synthetic_names))
    print(json.dumps({"complete":report["complete"],"requests_attempted":report["requests_attempted"],
                      "summary":report["summary"]}))
    return 0 if report["complete"] else 2


if __name__=="__main__":
    raise SystemExit(main())
