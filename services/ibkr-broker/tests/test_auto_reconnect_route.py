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
