"""Disposable localhost Mock diagnostics; attach explicitly before serving."""
import asyncio
import contextvars
import functools
import json
import os
from pathlib import Path
import threading
import time
import uuid
from urllib.parse import urlsplit

_DIR = Path(os.environ.get("PAL_TRACE_DIR", "pal-trace")).resolve()
_CONTEXT = contextvars.ContextVar("pal_trace_context", default={})
_DROP = 0
_INSTALLED = False
_PATHS = {"/api/health/ready", "/api/status", "/api/health/live"}
_FILE = None

def _now():
    return time.perf_counter_ns()

def _emit(event, **fields):
    # No diagnostic worker thread. Buffer writes in the caller; record any
    # write failure observably, and compare tracing off/on for timing distortion.
    global _DROP
    try:
        _FILE.write(json.dumps(dict(event=event, mono_ns=_now(), wall_ns=time.time_ns(),
                                    pid=os.getpid(), tid=threading.get_native_id(),
                                    **_CONTEXT.get(), **fields),separators=(",",":"))+"\n")
    except OSError:
        _DROP += 1

def _close():
    if _FILE is not None:
        _emit("trace_loss",drop_total=_DROP)
        _FILE.close()

def flush_for_smoke():
    _FILE.flush()

def _loopback(url):
    # Trace local incremental Mock traffic only; never touch auth or other calls.
    return urlsplit(url).hostname in {"127.0.0.1", "::1", "localhost"}

def install():
    global _INSTALLED, _FILE
    if _INSTALLED: return
    from plasma_manager.client import PPUHttpClient
    from plasma_web.gateway_base import PlasmaWebHandler
    from plasma_server.server import PlasmaServer
    from plasma_server.site_manager import SiteManager
    from plasma_client.client import PlasmaClient
    from weakref import WeakSet
    _INSTALLED=True
    import atexit
    _DIR.mkdir(parents=True,exist_ok=True)
    _FILE=(_DIR / f"trace-{os.getpid()}.jsonl").open("x",encoding="utf-8",buffering=32768)
    atexit.register(_close)
    _emit("trace_start")

    def manager_wrap(fn):
        @functools.wraps(fn)
        def traced(self, method, path, *args, **kwargs):
            if method!="GET" or path not in _PATHS or not _loopback(self.endpoint):
                return fn(self, method, path, *args, **kwargs)
            Rid=uuid.uuid4().hex
            headers=dict(kwargs.get("headers") or {})
            headers["X-PAL-Mock-Trace"]=Rid
            kwargs["headers"]=headers
            tok=_CONTEXT.set(dict(rid=Rid,route=path))
            start=_now(); _emit("manager_begin")
            try:
                result=fn(self,method,path,*args,**kwargs)
                _emit("manager_end",elapsed_ns=_now()-start,http=result[0])
                return result
            except Exception as exc:
                _emit("manager_error",elapsed_ns=_now()-start,error=type(exc).__name__)
                raise
            finally: _CONTEXT.reset(tok)
        return traced
    PPUHttpClient._request_json=manager_wrap(PPUHttpClient._request_json)
    PPUHttpClient._raw_relay=manager_wrap(PPUHttpClient._raw_relay)

    orig_handler=PlasmaWebHandler.do_GET
    @functools.wraps(orig_handler)
    def gateway(self):
        rid=self.headers.get("X-PAL-Mock-Trace","")
        if self.path not in _PATHS or len(rid)!=32 or any(c not in "0123456789abcdef" for c in rid):
            return orig_handler(self)
        if self.client_address[0] not in {"127.0.0.1","::1"}: return orig_handler(self)
        tok=_CONTEXT.set(dict(rid=rid,route=self.path))
        _emit("gateway_enter")
        try: return orig_handler(self)
        finally:
            _emit("gateway_exit"); _CONTEXT.reset(tok)
    PlasmaWebHandler.do_GET=gateway
    orig_headers=PlasmaWebHandler.end_headers
    @functools.wraps(orig_headers)
    def response_headers(self):
        if not _CONTEXT.get().get("rid"): return orig_headers(self)
        _emit("gateway_headers_begin")
        try:
            r=orig_headers(self); _emit("gateway_headers_end"); return r
        except OSError as e: _emit("gateway_headers_error",error=type(e).__name__); raise
    PlasmaWebHandler.end_headers=response_headers

    orig_status=PlasmaClient.status
    @functools.wraps(orig_status)
    async def client_status(self,*args,**kwargs):
        if not _CONTEXT.get().get("rid"): return await orig_status(self,*args,**kwargs)
        start=_now(); _emit("gateway_tcp_begin")
        try:
            r=await orig_status(self,*args,**kwargs)
            _emit("gateway_tcp_end",elapsed_ns=_now()-start); return r
        except Exception as e:
            _emit("gateway_tcp_error",elapsed_ns=_now()-start,error=type(e).__name__); raise
    PlasmaClient.status=client_status
    orig_open=asyncio.open_connection
    @functools.wraps(orig_open)
    async def open_tcp(*args,**kwargs):
        reader,writer=await orig_open(*args,**kwargs)
        if _CONTEXT.get().get("rid"):
            _emit("gateway_tcp_socket",tcp=[writer.get_extra_info("sockname"),writer.get_extra_info("peername")])
        return reader,writer
    asyncio.open_connection=open_tcp

    orig_handle=PlasmaServer._handle_connection
    @functools.wraps(orig_handle)
    async def handle(self,reader,writer):
        peer, local=writer.get_extra_info("peername"),writer.get_extra_info("sockname")
        tok=_CONTEXT.set(dict(tcp=[peer,local]))
        try: return await orig_handle(self,reader,writer)
        finally: _CONTEXT.reset(tok)
    PlasmaServer._handle_connection=handle

    orig_dispatch=PlasmaServer._dispatch
    @functools.wraps(orig_dispatch)
    async def dispatch(self,frame,peer):
        if frame.metadata.get("operation")!="status" or not _CONTEXT.get().get("tcp"):
            return await orig_dispatch(self,frame,peer)
        start=_now(); cpu=time.thread_time_ns(); _emit("runtime_status_begin")
        try: return await orig_dispatch(self,frame,peer)
        finally: _emit("runtime_status_end",elapsed_ns=_now()-start,thread_cpu_ns=time.thread_time_ns()-cpu)
    PlasmaServer._dispatch=dispatch

    orig_site=SiteManager.status
    @functools.wraps(orig_site)
    def site_status(self,*args,**kw):
        v=orig_site(self,*args,**kw)
        if _CONTEXT.get().get("tcp"):
            sites=v.get("sites",[])
            _emit("runtime_site_queues",queued=sum(s.get("queued_jobs",0) for s in sites),
                  sites=len(sites),pending_receipts=len(v.get("terminal_evidence",[])))
        return v
    SiteManager.status=site_status

    loops=WeakSet()
    orig_start=PlasmaServer.start
    @functools.wraps(orig_start)
    async def start(self):
        await orig_start(self)
        loop=asyncio.get_running_loop()
        if loop in loops:return
        loops.add(loop)
        def tick(due):
            lag=max(0,loop.time()-due)
            _emit("runtime_loop_lag",lag_ms=round(lag*1000,3))
            target=loop.time()+.25
            loop.call_at(target,tick,target)
        when=loop.time()+.25
        loop.call_at(when,tick,when)
    PlasmaServer.start=start
