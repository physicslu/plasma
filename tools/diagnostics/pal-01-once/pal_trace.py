"""Disposable localhost Mock diagnostics; attach explicitly before serving."""
import asyncio
import contextvars
import functools
import hashlib
import ipaddress
import re
import sys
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

# PAL-01 E0 addendum (R6): bounded loss without a diagnostic thread. Flush at
# most every 250 ms from the emitting caller; a heartbeat rides on activity.
_FLUSH_NS = 250_000_000
_HEARTBEAT_NS = 1_000_000_000
_LAST_FLUSH = 0
_LAST_HEARTBEAT = 0
_COUNT = 0
_WLOCK = threading.Lock()

def _emit(event, **fields):
    # No diagnostic worker thread. Buffer writes in the caller; record any
    # write failure observably, and compare tracing off/on for timing distortion.
    global _DROP, _LAST_FLUSH, _LAST_HEARTBEAT, _COUNT
    now = _now()
    try:
        record = dict(event=event, mono_ns=now, wall_ns=time.time_ns(),
                      pid=os.getpid(), tid=threading.get_native_id(),
                      **{k:v for k,v in _CONTEXT.get().items() if k in {"rid","route","tcp"}})
        record.update(fields)  # explicit fields win; never a duplicate-keyword TypeError
        line = json.dumps(record,separators=(",",":"),default=str)+"\n"
        with _WLOCK:
            _FILE.write(line)
            _COUNT += 1
            if now - _LAST_HEARTBEAT >= _HEARTBEAT_NS:
                _LAST_HEARTBEAT = now
                _FILE.write(json.dumps(dict(event="heartbeat", mono_ns=now, wall_ns=time.time_ns(),
                                            pid=os.getpid(), count=_COUNT, drop_total=_DROP),
                                       separators=(",",":"))+"\n")
            if now - _LAST_FLUSH >= _FLUSH_NS:
                _LAST_FLUSH = now
                _FILE.flush()
    except (OSError, ValueError):
        _DROP += 1

def _close():
    if _FILE is not None:
        _emit("trace_loss",drop_total=_DROP)
        _FILE.close()

def flush_for_smoke():
    _FILE.flush()

def _is_loopback(host):
    # PAL-01 E0 addendum (R0): the Mock fleet uses 127.0.80.0/24; the literal
    # set {127.0.0.1, ::1} traced only ppu-01 on Windows and none on Linux.
    if host == "localhost": return True
    try: return ipaddress.ip_address(host).is_loopback
    except (TypeError, ValueError): return False

def _loopback(url):
    # Trace local incremental Mock traffic only; never touch auth or other calls.
    return _is_loopback(urlsplit(url).hostname)

def install():
    global _INSTALLED, _FILE
    if _INSTALLED: return
    from plasma_manager.client import PPUHttpClient
    from plasma_web.gateway_base import PlasmaWebHandler
    from plasma_server import server as runtime
    from plasma_core import protocol
    from plasma_server.server import PlasmaServer
    from plasma_server.site_manager import SiteManager
    from plasma_client.client import PlasmaClient
    from weakref import WeakSet
    _INSTALLED=True
    import atexit
    _DIR.mkdir(parents=True,exist_ok=True)
    _FILE=(_DIR / f"trace-{os.getpid()}.jsonl").open("x",encoding="utf-8",buffering=32768)
    atexit.register(_close)
    clock = time.get_clock_info("perf_counter")
    _emit("trace_start", clock=clock.implementation, resolution_ns=round(clock.resolution*1e9),
          argv=sys.argv[:3])
    _FILE.flush()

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
        if not _is_loopback(self.client_address[0]): return orig_handler(self)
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

    # One TCP frame per _exchange(). Keep the HTTP RID off the product wire.
    orig_write=asyncio.StreamWriter.write
    orig_drain=asyncio.StreamWriter.drain
    @functools.wraps(orig_write)
    def write(self,data):
        ctx=_CONTEXT.get()
        if ctx.get("rid") and not ctx.get("tcp_write_started"):
            ctx["tcp_write_started"]=True
            _emit("gateway_request_write_begin")
        return orig_write(self,data)
    @functools.wraps(orig_drain)
    async def drain(self):
        result=await orig_drain(self)
        ctx=_CONTEXT.get()
        if ctx.get("tcp_write_started") and not ctx.get("tcp_sent"):
            ctx["tcp_sent"]=True
            _emit("gateway_request_sent")
        return result
    asyncio.StreamWriter.write=write
    asyncio.StreamWriter.drain=drain

    # Python 3.12 StreamReaderProtocol callback: application acceptance, not the
    # kernel TCP handshake / accept timestamp. Log even if no frame decodes.
    orig_made=asyncio.StreamReaderProtocol.connection_made
    orig_data=asyncio.StreamReaderProtocol.data_received
    @functools.wraps(orig_made)
    def connection_made(self,transport):
        cb=getattr(self,"_client_connected_cb",None)
        if isinstance(getattr(cb,"__self__",None),PlasmaServer):
            peer,local=transport.get_extra_info("peername"),transport.get_extra_info("sockname")
            if peer and local and _is_loopback(peer[0]):
                self._pal_tcp=[peer,local]
                tok=_CONTEXT.set(dict(tcp=self._pal_tcp))
                try: _emit("runtime_accept")
                finally: _CONTEXT.reset(tok)
        return orig_made(self,transport)
    @functools.wraps(orig_data)
    def data_received(self,data):
        if getattr(self,"_pal_tcp",None) and not getattr(self,"_pal_rx",False):
            self._pal_rx=True
            tok=_CONTEXT.set(dict(tcp=self._pal_tcp))
            try: _emit("runtime_first_data",n=len(data))
            finally: _CONTEXT.reset(tok)
        return orig_data(self,data)
    asyncio.StreamReaderProtocol.connection_made=connection_made
    asyncio.StreamReaderProtocol.data_received=data_received

    orig_handle=PlasmaServer._handle_connection
    @functools.wraps(orig_handle)
    async def handle(self,reader,writer):
        peer,local=writer.get_extra_info("peername"),writer.get_extra_info("sockname")
        if not peer or not local or not _is_loopback(peer[0]):
            return await orig_handle(self,reader,writer)
        tok=_CONTEXT.set(dict(tcp=[peer,local]))
        _emit("runtime_connection_task_begin")
        try: return await orig_handle(self,reader,writer)
        finally: _CONTEXT.reset(tok)
    PlasmaServer._handle_connection=handle

    orig_read=runtime.read_frame
    @functools.wraps(orig_read)
    async def read_frame(reader,limits):
        ctx=_CONTEXT.get()
        if not ctx.get("tcp"): return await orig_read(reader,limits)
        ctx["frame_pending"]=True
        try:
            result=await orig_read(reader,limits)
            _emit("runtime_request_decoded")
            return result
        finally: ctx.pop("frame_pending",None)
    runtime.read_frame=read_frame

    # In pinned protocol.py, the first _decode_json follows all readexactly()
    # awaits. This separates full frame consumption from decode/validation.
    orig_decode=protocol._decode_json
    @functools.wraps(orig_decode)
    def decode(raw,field):
        ctx=_CONTEXT.get()
        if field=="metadata" and ctx.pop("frame_pending",False):
            _emit("runtime_request_received")
        return orig_decode(raw,field)
    protocol._decode_json=decode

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
        if not _CONTEXT.get().get("tcp"): return orig_site(self,*args,**kw)
        _emit("runtime_status_handler_start")
        try: v=orig_site(self,*args,**kw)
        finally: _emit("runtime_status_handler_end")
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
    _addendum(PPUHttpClient, PlasmaWebHandler, PlasmaServer, SiteManager, PlasmaClient)


# ---------------------------------------------------------------------------
# PAL-01 E0 addendum on top of Love's patch (base 5eb9579, patch SHA-256 b0ae7c11).
# Diagnostic only: no product module, wire frame, header, timeout, retry or
# thread is added. Every event below is opt-in through PAL_TRACE_DIR.
#   R1  Manager connect / request-sent / headers split (http.client)
#   R2  Gateway accept per listener, handler begin/end, parsed request
#   R3  Runtime _dispatch begin/end for every operation
#   R4/R8 every PlasmaClient exchange: operation, args, Gateway route or caller
#   R10 Runtime loop occupancy per 50 ms: callbacks, CPU, idle, oversleep
#   R11 STATUS args plus full and stable response digests
# ---------------------------------------------------------------------------
# E0 overhead ablation only (comma list: loop,digest,caller); unset in E1/E2.
_ABLATE = set(filter(None, os.environ.get("PAL_E0_ABLATE", "").split(",")))
_GW = contextvars.ContextVar("pal_gw", default=None)
_EXC = contextvars.ContextVar("pal_exc", default=None)
_MCALL = contextvars.ContextVar("pal_mcall", default=None)
_SKIP = ("pal_trace", "/plasma_client/", "/asyncio/", "/http/", "/urllib/",
         "plasma_manager/client.py", "/threading.py", "/socketserver.py", "/concurrent/",
         "/anyio/", "/starlette/", "/fastapi/")
# Whole underscore-separated segments only ("stage"/"image" are state, not clock).
_VOLATILE = re.compile(r"(^|_)(time|at|ns|ms|monotonic|uptime|age|timestamp|generated|observed|"
                       r"heartbeat|seq|lease|expires|nonce|elapsed|deadline)($|_)", re.I)
_DROPPED = set()

_CODE_TAG = {}

def _code_tag(code):
    # Per code object, decided once: the hot path is a dict hit per frame.
    tag = _CODE_TAG.get(code, False)
    if tag is False:
        name = code.co_filename.replace("\\", "/")
        tag = (Path(name).stem + ":" + getattr(code, "co_qualname", code.co_name)
               if "plasma_" in name and not any(s in name for s in _SKIP) else None)
        _CODE_TAG[code] = tag
    return tag

def _caller(limit=8, depth=64):
    f, out = sys._getframe(2), []
    while f is not None and depth and len(out) < limit:
        tag = _code_tag(f.f_code)
        if tag is not None:
            out.append(tag)
        f, depth = f.f_back, depth - 1
    return "|".join(out) or None

def _stable(value):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _VOLATILE.search(str(k)):
                if k not in _DROPPED:
                    _DROPPED.add(k)
                    _emit("status_stable_key_dropped", key=str(k))  # audit trail, once per key
            else:
                out[k] = _stable(v)
        return out
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value

def _digest(value):
    # Same producer, same key order: repr is deterministic for one Runtime build.
    return hashlib.blake2b(repr(value).encode(), digest_size=8).hexdigest()

def _cbname(handle):
    cb = getattr(handle, "_callback", None)
    owner = getattr(cb, "__self__", None)
    if isinstance(owner, asyncio.Future) and hasattr(owner, "get_coro"):
        coro = owner.get_coro()
        return str(getattr(coro, "__qualname__", type(coro).__name__))[:96]
    return str(getattr(cb, "__qualname__", type(cb).__name__))[:96]

def _addendum(PPUHttpClient, PlasmaWebHandler, PlasmaServer, SiteManager, PlasmaClient):
    import http.client
    from http.server import ThreadingHTTPServer
    from urllib.parse import urlsplit as split
    from weakref import WeakSet

    # R1 / R8: every Manager -> loopback PPU call, with its caller chain.
    def manager_call(inner):
        @functools.wraps(inner)
        def call(self, method, path, *args, **kwargs):
            if _MCALL.get() is not None or not _loopback(self.endpoint):
                return inner(self, method, path, *args, **kwargs)
            cid = uuid.uuid4().hex[:16]
            url = split(self.endpoint)
            tok = _MCALL.set(cid); start = _now()
            _emit("manager_call_begin", cid=cid, method=method, path=path.split("?")[0],
                  host=url.hostname, port=url.port,
                  caller=None if "caller" in _ABLATE else _caller())
            try:
                result = inner(self, method, path, *args, **kwargs)
                _emit("manager_call_end", cid=cid, elapsed_ns=_now() - start, http=result[0])
                return result
            except Exception as exc:
                _emit("manager_call_error", cid=cid, elapsed_ns=_now() - start,
                      error=type(exc).__name__)
                raise
            finally:
                _MCALL.reset(tok)
        return call
    PPUHttpClient._request_json = manager_call(PPUHttpClient._request_json)
    PPUHttpClient._raw_relay = manager_call(PPUHttpClient._raw_relay)

    orig_connect = http.client.HTTPConnection.connect
    @functools.wraps(orig_connect)
    def connect(self):
        if not _is_loopback(self.host):
            return orig_connect(self)
        cid, start = _MCALL.get(), _now()
        _emit("manager_connect_begin", cid=cid, host=self.host, port=self.port)
        try:
            result = orig_connect(self)
        except Exception as exc:
            _emit("manager_connect_error", cid=cid, host=self.host, port=self.port,
                  elapsed_ns=_now() - start, error=type(exc).__name__,
                  errno=getattr(exc, "errno", None), winerror=getattr(exc, "winerror", None))
            raise
        local = self.sock.getsockname()[:2] if self.sock is not None else None
        _emit("manager_connect_end", cid=cid, host=self.host, port=self.port, local=local,
              elapsed_ns=_now() - start)
        return result
    http.client.HTTPConnection.connect = connect
    orig_getresponse = http.client.HTTPConnection.getresponse
    @functools.wraps(orig_getresponse)
    def getresponse(self):
        if not _is_loopback(self.host):
            return orig_getresponse(self)
        cid = _MCALL.get()
        local = self.sock.getsockname()[:2] if self.sock is not None else None
        _emit("manager_request_sent", cid=cid, local=local)
        try:
            response = orig_getresponse(self)
        except Exception as exc:
            _emit("manager_headers_error", cid=cid, local=local, error=type(exc).__name__)
            raise
        _emit("manager_headers_received", cid=cid, local=local, status=response.status)
        return response
    http.client.HTTPConnection.getresponse = getresponse

    # R2 / R7: per-listener accept, handler start and parsed request.
    orig_process = ThreadingHTTPServer.process_request
    @functools.wraps(orig_process)
    def process_request(self, request, client_address):
        handler = getattr(self, "RequestHandlerClass", None)
        if isinstance(handler, type) and issubclass(handler, PlasmaWebHandler):
            _emit("gateway_accept", listener=list(self.server_address[:2]),
                  client=list(client_address[:2]))
        elif _is_loopback(client_address[0]):
            # R6: lets the post-run probe flush roles without a Gateway (Bootstrap).
            _emit("http_accept", listener=list(self.server_address[:2]),
                  client=list(client_address[:2]))
        return orig_process(self, request, client_address)
    ThreadingHTTPServer.process_request = process_request

    orig_one = PlasmaWebHandler.handle_one_request
    @functools.wraps(orig_one)
    def handle_one_request(self):
        if not _is_loopback(self.client_address[0]):
            return orig_one(self)
        gw = dict(gid=uuid.uuid4().hex[:16], listener=list(self.server.server_address[:2]),
                  client=list(self.client_address[:2]))
        tok = _GW.set(gw); start = _now()
        _emit("gateway_handler_begin", **gw)
        try:
            return orig_one(self)
        finally:
            _emit("gateway_handler_end", gid=gw["gid"], method=gw.get("method"),
                  path=gw.get("path"), rid=gw.get("rid"), elapsed_ns=_now() - start)
            _GW.reset(tok)
    PlasmaWebHandler.handle_one_request = handle_one_request
    orig_parse = PlasmaWebHandler.parse_request
    @functools.wraps(orig_parse)
    def parse_request(self):
        ok = orig_parse(self)
        gw = _GW.get()
        if ok and gw is not None:
            gw.update(method=self.command, path=split(self.path).path,
                      rid=self.headers.get("X-PAL-Mock-Trace") or None)
            _emit("gateway_request_parsed", gid=gw["gid"], method=gw["method"],
                  path=gw["path"], rid=gw["rid"])
        return ok
    PlasmaWebHandler.parse_request = parse_request

    # R4 / R8 / R11: every PlasmaClient exchange, whoever the caller is.
    orig_exchange = PlasmaClient._exchange
    @functools.wraps(orig_exchange)
    async def exchange(self, frame, *args, **kwargs):
        meta = frame.metadata
        ex = dict(xid=uuid.uuid4().hex[:16], op=meta.get("operation"),
                  site_id=meta.get("site_id"), target_job_id=meta.get("target_job_id"))
        if _GW.get() is None and "caller" not in _ABLATE:
            ex["caller"] = _caller()
        tok = _EXC.set(ex); start = _now()
        try:
            result = await orig_exchange(self, frame, *args, **kwargs)
            _emit("client_exchange_end", xid=ex["xid"], elapsed_ns=_now() - start)
            return result
        except BaseException as exc:
            _emit("client_exchange_error", xid=ex["xid"], elapsed_ns=_now() - start,
                  error=type(exc).__name__)
            raise
        finally:
            _EXC.reset(tok)
    PlasmaClient._exchange = exchange
    inner_open = asyncio.open_connection
    @functools.wraps(inner_open)
    async def open_tcp(*args, **kwargs):
        ex, start = _EXC.get(), _now()
        reader, writer = await inner_open(*args, **kwargs)
        if ex is not None:
            gw = _GW.get() or {}
            _emit("client_tcp_socket", xid=ex["xid"], op=ex["op"], site_id=ex["site_id"],
                  target_job_id=ex["target_job_id"], caller=ex.get("caller"),
                  gid=gw.get("gid"), gw_method=gw.get("method"), gw_path=gw.get("path"),
                  gw_listener=gw.get("listener"), connect_ns=_now() - start,
                  tcp=[writer.get_extra_info("sockname"), writer.get_extra_info("peername")])
        return reader, writer
    asyncio.open_connection = open_tcp

    # R3: Runtime dispatch boundaries for every operation.
    inner_dispatch = PlasmaServer._dispatch
    @functools.wraps(inner_dispatch)
    async def dispatch(self, frame, peer):
        if not _CONTEXT.get().get("tcp"):
            return await inner_dispatch(self, frame, peer)
        meta = frame.metadata; op = meta.get("operation")
        start, cpu = _now(), time.thread_time_ns()
        _emit("runtime_dispatch_begin", op=op, site_id=meta.get("site_id"),
              target_job_id=meta.get("target_job_id"))
        try:
            return await inner_dispatch(self, frame, peer)
        finally:
            _emit("runtime_dispatch_end", op=op, elapsed_ns=_now() - start,
                  thread_cpu_ns=time.thread_time_ns() - cpu)
    PlasmaServer._dispatch = dispatch

    # R11: STATUS arguments and response digests (stable excludes clock fields).
    if "digest" in _ABLATE: return _addendum_loop(PlasmaServer)
    inner_status = SiteManager.status
    @functools.wraps(inner_status)
    def status(self, *args, **kwargs):
        value = inner_status(self, *args, **kwargs)
        ctx = _CONTEXT.get()
        if ctx.get("tcp"):
            # Off the request's critical path: runs on the next loop iteration,
            # after _handle_connection has written the STATUS response.
            site_id, job_id, done = kwargs.get("site_id"), kwargs.get("job_id"), _now()
            def digest():
                start = _now()
                try:
                    stable = _digest(_stable(value))
                except Exception:
                    stable = None
                tok = _CONTEXT.set(ctx)
                try:
                    _emit("runtime_status_digest", site_id=site_id, job_id=job_id, stable=stable,
                          digest_ns=_now() - start, status_done_ns=done)
                finally:
                    _CONTEXT.reset(tok)
            try:
                asyncio.get_running_loop().call_soon(digest)
            except RuntimeError:
                digest()
        return value
    SiteManager.status = status

    _addendum_loop(PlasmaServer)

def _addendum_loop(PlasmaServer):
    from weakref import WeakSet
    # R10: Runtime loop occupancy. One loop per Runtime role process.
    if "loop" in _ABLATE: return
    probed = WeakSet()
    inner_start = PlasmaServer.start
    @functools.wraps(inner_start)
    async def start(self):
        await inner_start(self)
        loop = asyncio.get_running_loop()
        if loop not in probed:
            probed.add(loop)
            _probe_loop(loop)
    PlasmaServer.start = start

def _probe_loop(loop, bucket_ns=50_000_000):
    tid = threading.get_ident()
    st = {}
    def reset(now):
        st.update(b0=now // bucket_ns * bucket_ns, busy=0, cpu=0, n=0, max_ns=0, max_cb=None,
                  idle=0, over=0, polls=0, ready_max=0)
    def roll(now):
        if now - st["b0"] < bucket_ns:
            return
        if st["n"] or st["polls"]:
            _emit("runtime_loop_bucket", b0=st["b0"], busy_ns=st["busy"], cpu_ns=st["cpu"],
                  callbacks=st["n"], max_ns=st["max_ns"], max_cb=st["max_cb"],
                  idle_ns=st["idle"], oversleep_ns=st["over"], polls=st["polls"],
                  ready_max=st["ready_max"])
        reset(now)
    reset(_now())
    orig_run = asyncio.events.Handle._run
    def run(handle):
        if threading.get_ident() != tid:
            return orig_run(handle)
        st["ready_max"] = max(st["ready_max"], len(loop._ready))
        start, cpu = _now(), time.thread_time_ns()
        try:
            return orig_run(handle)
        finally:
            end = _now(); spent = end - start
            st["busy"] += spent; st["cpu"] += time.thread_time_ns() - cpu; st["n"] += 1
            if spent > st["max_ns"]:
                st["max_ns"] = spent
                if spent >= 1_000_000:
                    st["max_cb"] = _cbname(handle)
            roll(end)
    asyncio.events.Handle._run = run
    selector = loop._selector  # Proactor loops alias _selector to the proactor
    orig_select = selector.select
    def select(timeout=None):
        start = _now()
        try:
            return orig_select(timeout)
        finally:
            end = _now(); spent = end - start
            st["idle"] += spent; st["polls"] += 1
            if timeout is not None and timeout > 0:
                st["over"] += max(0, spent - int(timeout * 1e9))
            roll(end)
    selector.select = select
