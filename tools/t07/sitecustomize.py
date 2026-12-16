"""ICPN-56 hosted acceptance observer v1; never installed in the product."""
import atexit
import json
import os
import sys
import threading

root = os.environ.get("ICPN56_TRACE") or "__ICPN56_DEFAULT_TRACE__"
if root and os.environ.get("ICPN56_OBSERVER_OFF") != "1":
    def emit(row):
        b = (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
        fd = os.open(os.path.join(root, f"python.{os.getpid()}.jsonl"),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, b)
        finally:
            os.close(fd)

    def start(kind="start"):
        emit([kind, os.getpid(), os.getppid(), os.path.basename(sys.executable),
              os.path.basename(sys.argv[0])])

    start()
    os.register_at_fork(after_in_child=lambda: start("fork-python"))
    atexit.register(lambda: emit(["exit", os.getpid()]))
    scopes = {}
    wanted = {
        "affected_source_qualification", "validate_accepted_catalog_delta", "publish_product_catalog",
        "_validate_l2_applicability", "_validate_locked_l2", "_validate_data_only_l2",
        "_admit_qualification", "_qualify", "qualification_rows",
        "admitted_nxp_k32l2_programming_routes", "validate_exact_icpn",
    }

    def observe(frame):
        code = frame.f_code
        path = code.co_filename.replace("\\", "/")
        if "catalog/" not in path:
            return False
        if "/tests/" in path:
            return False
        if not ("/qualification/" in path or path.endswith("/catalog_engineering_repository.py")):
            return False
        obj = frame.f_locals.get("self")
        owner = (type(obj).__name__ if obj is not None else frame.f_globals.get("__name__", ""))
        args = frame.f_locals
        name = code.co_name
        actor = "Registry" in owner or "Provider" in owner
        if not (name in wanted or (actor and name in ("__init__", "lookup", "describe", "_provider"))
                or (actor and any(k in name.lower() for k in ("qualif", "admit", "validat")))):
            return False
        catalog = args.get("catalog", args.get("canonical_catalog"))
        scope = tuple(getattr(catalog, k, None) for k in ("catalog_id", "status", "size"))
        if obj is not None:
            if scope[0]:
                scopes[id(obj)] = scope
            else:
                scope = scopes.get(id(obj), scope)
        record = args.get("record", args.get("row"))
        vendor = args.get("manufacturer", args.get("vendor", getattr(record, "vendor", "")))
        exact = args.get("exact_icpn", args.get("icpn", getattr(record, "identifier", "")))
        emit(["call", os.getpid(), path.rsplit("/catalog/", 1)[-1], owner, name,
              vendor if isinstance(vendor, str) else "", exact if isinstance(exact, str) else "",
              list(scope), os.getenv("PYTEST_CURRENT_TEST", "")])
        return True

    if hasattr(sys, "monitoring"):
        m = sys.monitoring
        m.use_tool_id(4, "ICPN56 v1")
        from types import CodeType
        def monitor(code, offset):
            observe(sys._getframe(1))
        def audit(event, args):
            if event != "exec" or not args or not isinstance(args[0], CodeType):
                return
            top = args[0]
            path = top.co_filename.replace("\\", "/")
            if "/catalog/qualification/" not in path and not path.endswith("/catalog/catalog_engineering_repository.py"):
                return
            seen = set()
            pending = [top]
            while pending:
                code = pending.pop()
                if id(code) in seen:
                    continue
                seen.add(id(code))
                m.set_local_events(4, code, m.events.PY_START)
                pending.extend(v for v in code.co_consts if isinstance(v, CodeType))
        m.register_callback(4, m.events.PY_START, monitor)
        sys.addaudithook(audit)
    else:
        def profile(frame, event, arg):
            if event == "call":
                observe(frame)
        sys.setprofile(profile)
        threading.setprofile(profile)
