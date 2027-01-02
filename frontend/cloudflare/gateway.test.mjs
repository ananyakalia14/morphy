import test from "node:test";
import assert from "node:assert/strict";
import {handle} from "./gateway.mjs";
const env = {MORPHY_ENGINE_ORIGIN:"https://engine.example.test",ASSETS:{fetch:()=>new Response("SPA")}};
const noCall=()=>{throw Error("unexpected transport")};
const call=(path,options={})=>new Request("https://studio.example.test"+path,options);
test("SPA assets remain separate", async()=>assert.equal(await (await handle(call("/workspace"),env,noCall)).text(),"SPA"));
test("default disabled and invalid origins fail closed",async()=>{
  for(const origin of ["","http://engine.example.test","https://user:pw@engine.example.test","https://engine.example.test/api","https://studio.example.test"]) {
    let invoked=false;
    const res=await handle(call("/api/health"),{...env,MORPHY_ENGINE_ORIGIN:origin},()=>{invoked=true;});
    assert.equal(res.status,503);assert.equal(invoked,false);
  }
});
test("bearer, idempotency and body forwarded only to configured HTTPS origin",async()=>{
  const req=call("/api/v2/jobs?limit=3",{method:"POST",body:"{\"sql\":\"SELECT 1\"}",headers:{"Authorization":"Bearer synthetic-test","Content-Type":"application/json","Idempotency-Key":"synthetic-id","Cookie":"never-forward","X-Forwarded-Host":"untrusted.example","Origin":"https://studio.example.test"}});
  const res=await handle(req,env,async(url,options)=>{
    assert.equal(url,"https://engine.example.test/api/v2/jobs?limit=3");
    assert.equal(options.redirect,"manual");
    assert.equal(options.cache,"no-store");
    assert.equal(options.headers.get("authorization"),"Bearer synthetic-test");
    assert.equal(options.headers.get("idempotency-key"),"synthetic-id");
    assert.equal(options.headers.get("cookie"),null);
    assert.equal(options.headers.get("x-forwarded-host"),null);
    assert.equal(await new Response(options.body).text(),'{\"sql\":\"SELECT 1\"}');
    return new Response("created",{status:201,headers:{"Content-Type":"application/json","Cache-Control":"public","Set-Cookie":"secret=1"}});
  });
  assert.equal(res.status,201);assert.equal(res.headers.get("cache-control"),"private, no-store");assert.equal(res.headers.get("set-cookie"),null);
});
test("external origin, encoded path and unsupported method rejected",async()=>{
  assert.equal((await handle(call("/api/health",{headers:{Origin:"https://other.example"}}),env,noCall)).status,403);
  assert.equal((await handle(call("/api/a%2fb"),env,noCall)).status,400);
  assert.equal((await handle(call("/api/health",{method:"OPTIONS"}),env,noCall)).status,405);
});
test("upstream redirects and failures never leak destination or details",async()=>{
  const res=await handle(call("/api/health"),env,()=>new Response(null,{status:302,headers:{Location:"https://other.example"}}));
  assert.equal(res.status,502);assert.equal(res.headers.get("location"),null);
  assert.equal((await handle(call("/api/health"),env,()=>{throw new Error("secret");})).status,502);
});
test("download response streamed, private and original content type preserved",async()=>{
  const res=await handle(call("/api/v2/exports/a"),env,()=>new Response("x,y\n1,2",{headers:{"Content-Type":"text/csv","Content-Disposition":"attachment; filename=fixture.csv"}}));
  assert.equal(res.headers.get("content-disposition"),"attachment; filename=fixture.csv");assert.equal(await res.text(),"x,y\n1,2");
});

test("unexpected upstream HTML is never served on the frontend origin",async()=>{
  const res=await handle(call("/api/health"),env,()=>new Response("<script>bad</script>",{headers:{"Content-Type":"text/html"}}));
  assert.equal(res.status,502);assert.equal((await res.json()).detail,"Unexpected engine response.");
});


test("privacy headers are fixed on every API response and failure",async()=>{
  const expected={"x-content-type-options":"nosniff","x-frame-options":"DENY","referrer-policy":"no-referrer","x-robots-tag":"noindex, nofollow"};
  const responses=[
    await handle(call("/api/health"),env,()=>new Response('{"ok":true}',{headers:{"content-type":"application/json","referrer-policy":"unsafe-url","x-frame-options":"ALLOWALL","x-robots-tag":"index"}})),
    await handle(call("/api/health"),{...env,MORPHY_ENGINE_ORIGIN:""},noCall),
    await handle(call("/api/health",{headers:{Origin:"https://other.example"}}),env,noCall),
    await handle(call("/api/health"),env,()=>new Response(null,{status:302,headers:{location:"https://other.example"}}))
  ];
  for(const res of responses)for(const [name,value] of Object.entries(expected))assert.equal(res.headers.get(name),value);
});
