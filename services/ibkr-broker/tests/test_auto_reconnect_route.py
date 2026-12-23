"""20-23/12: a helper was inserted between the route decorator and auto_reconnect(), so the route
served the helper and every call returned 422. Parse the source and pin the route to its handler."""
import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parents[1] / "app" / "main.py"


def test_auto_reconnect_route_is_on_its_handler():
    handlers = []
    for node in ast.parse(SRC.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                if isinstance(d, ast.Call) and d.args and getattr(d.args[0], "value", None) == "/api/ibkr/auto-reconnect":
                    handlers.append((node.name, len(node.args.args)))
    assert handlers == [("auto_reconnect", 0)]


def _state_fn():
    from datetime import datetime, timezone
    fn = next(n for n in ast.parse(SRC.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == "_login_state_from_logs")
    ns = {"datetime": datetime, "timezone": timezone}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "main", "exec"), ns)
    return ns["_login_state_from_logs"], datetime(2026, 12, 20, 17, 59, 27, tzinfo=timezone.utc)


ASK = "2026-12-20 17:29:27:677 IBC: Second Factor Authentication initiated"
NOISE = "\n".join(["2026/12/20 17:30:00 socat[1] E TCP:127.0.0.1:4001: Connection refused"] * 500)


def test_pending_2fa_survives_socat_noise():
    fn, now = _state_fn()
    assert fn(ASK + "\n" + NOISE, now, 21600)[0] is True


def test_completed_or_expired_login_is_not_pending():
    fn, now = _state_fn()
    assert fn(ASK + "\n2026-12-20 17:30:27:677 IBC: Login has completed", now, 21600)[0] is False
    assert fn(ASK + "\n" + NOISE, now, 600)[0] is False
