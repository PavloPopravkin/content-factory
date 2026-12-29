"""Acceptance of the Shabbat gate behind a real Caddy: forged headers, odd paths, a stopped and a hanging factory.

Everything is on 127.0.0.1, ports 18790-18793; both upstreams are fakes. Start Caddy with postiz-gate.caddy first
(docs/policy-api.md), then run: PYTHONPATH=src python ops/postiz-gate/stand.py <empty work dir>
"""
import json, os, socket, subprocess, sys, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
HERE=Path(sys.argv[1])
(HERE/"places.json").write_text(json.dumps({"schema":1,"places":[{"name":"Kyiv","lat":50.45,"lon":30.52,"tz":"Europe/Kyiv"}]}))
os.environ.update(CF_POSTIZ_HOSTS="postiz.test", CF_PLATFORM_PLACES=str(HERE/"places.json"))
import uvicorn
from content_factory.api.gate import create_app  # the application of prod
from hang import hanging_factory  # beside this file
NOW=[None]
hits=[]
sessions={}  # who was asked -> Cookie and Authorization of its last request
def upstream(port,name):
    class H(BaseHTTPRequestHandler):
        def any(self):
            hits.append((name,self.command,self.path))
            sessions[name]=(self.headers.get("cookie"),self.headers.get("authorization"))
            n=int(self.headers.get("content-length") or 0); self.rfile.read(n)
            body=name.encode(); self.send_response(200); self.send_header("content-length",str(len(body))); self.end_headers()
            if self.command!="HEAD": self.wfile.write(body)
        do_GET=do_POST=do_PUT=do_DELETE=do_HEAD=do_OPTIONS=do_PATCH=any
        def log_message(self,*a): pass
    s=ThreadingHTTPServer(("127.0.0.1",port),H); threading.Thread(target=s.serve_forever,daemon=True).start()
upstream(18792,"api4007"); upstream(18793,"fanout8912")
gate=create_app(tenants=[SimpleNamespace(slug="wwg",shabbat_locations=[])],clock=lambda:NOW[0])
async def app(scope,receive,send):
    if scope["type"]=="http":
        got={name.decode().lower():value.decode() for name,value in scope["headers"]}
        sessions["gate"]=(got.get("cookie"),got.get("authorization"))
    await gate(scope,receive,send)
srv=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=18791,log_level="warning",access_log=False))
th=threading.Thread(target=srv.run,daemon=True); th.start()
def raw(method,uri,*headers,host="postiz.test",body=b""):
    s=socket.create_connection(("127.0.0.1",18790),5); s.settimeout(8)
    lines=[f"{method} {uri} HTTP/1.1",f"Host: {host}","Connection: close",*headers]
    if body: lines.append(f"Content-Length: {len(body)}")
    s.sendall(("\r\n".join(lines)+"\r\n\r\n").encode()+body); d=b""
    while True:
        try: c=s.recv(65536)
        except socket.timeout: break
        if not c: break
        d+=c
    head,_,b=d.partition(b"\r\n\r\n"); hl=head.decode("latin1").split("\r\n")
    h={k.lower():v.strip() for k,_,v in (x.partition(":") for x in hl[1:])}
    return int(hl[0].split()[1]),h.get("x-cf-gate-code",""),h.get("retry-after",""),b[:60].decode("latin1")
bad=0
def check(label,got,status,where=None):
    global bad
    ok=got[0]==status and (where is None or got[3]==where)
    bad+=not ok
    print("ok  " if ok else "FAIL",label,got)
time.sleep(3)
WED=datetime(2026,11,4,12,tzinfo=timezone.utc); SAB=datetime(2026,11,7,12,tzinfo=timezone.utc)
NOW[0]=WED
check("weekday page",raw("GET","/launches"),200,"fanout8912")
check("weekday api post",raw("POST","/api/posts",body=b"{}"),200,"api4007")
check("weekday docs",raw("GET","/api/docs"),404)
check("foreign host at gate",raw("GET","/launches",host="evil.test"),503)
for uri,name in (("/launches","fanout8912"),("/api/posts","api4007")):
    sessions.clear(); check("session "+uri,raw("GET",uri,"Cookie: auth=T","Authorization: Bearer K"),200,name)
    ok=sessions=={"gate":(None,None),name:("auth=T","Bearer K")}; bad+=not ok
    print("ok  " if ok else "FAIL","Postiz gets the session, the gate does not",sessions)
NOW[0]=SAB; hits.clear()
check("window page",raw("GET","/launches"),200,"fanout8912")
check("window static",raw("GET","/_next/static/a/b.js"),200,"api4007")
check("window HEAD",raw("HEAD","/launches"),200)
opened=len(hits); 
for label,args in {
 "preview":("GET","/p/abc?share=true"), "publish":("POST","/api/posts"), "public api":("POST","/api/public/v1/posts"), "agent":("POST","/api/copilot/chat"),
 "invite":("GET","/launches?org=T"), "prefixed invite":("GET","/launches?nxtPorg=T"),
 "forged uri":("POST","/api/posts","X-Forwarded-Uri: /launches"), "forged method":("POST","/api/posts","X-Forwarded-Method: GET"),
 "forged both, twice":("POST","/api/posts","X-Forwarded-Uri: /launches","X-Forwarded-Uri: /p/a","X-Forwarded-Method: GET"),
 "forged host":("POST","/api/posts","X-Forwarded-Host: postiz.test"),
 "hop-by-hop strip":("POST","/api/posts","Connection: X-Forwarded-Uri, X-Forwarded-Method"),
 "underscore":("POST","/api/posts","X_Forwarded_Uri: /launches"),
 "dots":("POST","/uploads/../api/posts"), "encoded":("POST","/api/%70osts"), "double slash":("POST","//api/posts"),
 "encoded dots":("GET","/uploads/%2e%2e/api/integrations/social/x"), "absolute uri":("POST","http://postiz.test/api/posts"),
 "websocket upgrade":("GET","/api/copilot/chat","Upgrade: websocket"),
}.items(): check("window "+label,raw(*args),503)
print("closed requests that reached Postiz:",hits[opened:]); bad+=len(hits)>opened
r=raw("POST","/api/posts"); check("retry-after present",(200 if r[2].isdigit() else 0,)+r[1:],200)
NOW[0]=WED
n=200; t=time.perf_counter()
for _ in range(n): raw("GET","/_next/static/a.js")
print("with gate, ms a request:",round((time.perf_counter()-t)/n*1000,1))
srv.should_exit=True; th.join(15); hits.clear()
check("factory stopped, page",raw("GET","/launches"),502); check("factory stopped, post",raw("POST","/api/posts"),502)
print("reached Postiz while stopped:",hits); bad+=len(hits)
# a factory that accepts and never answers
hits.clear(); r,waited,problems=hanging_factory(18791,lambda: raw("GET","/launches"),hits)
print("FAIL" if problems else "ok  ","factory hangs",r,"seconds",round(waited,1),*problems); bad+=len(problems)
print("RESULT","PASS" if not bad else f"FAIL {bad}")
sys.exit(bool(bad))
