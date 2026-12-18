"""S3 Vectors metadata filter -> SQL over the `metadata` jsonb column.

Only the three shapes CodeKB v1.2.1 sends are supported (spec V7). Anything else is
rejected rather than guessed at, so a CodeKB upgrade that adds a new shape fails loudly.
Keys and values are always bound parameters.
"""

from psycopg.types.json import Jsonb

from ..errors import AwsError

_SCALARS = (str, int, float, bool)


def _unsupported(flt) -> AwsError:
    return AwsError("ValidationException", f"Unsupported filter: {flt!r}", 400)


def compile_filter(f: dict | None) -> tuple[str, list]:
    if f is None:
        return "TRUE", []
    if not isinstance(f, dict) or len(f) != 1:
        raise _unsupported(f)
    ((key, cond),) = f.items()
    if not isinstance(key, str) or key.startswith("$"):
        raise _unsupported(f)
    if isinstance(cond, _SCALARS):
        # jsonb equality keeps types apart: 2 != "2", true != "true".
        return "(metadata -> %s) = %s", [key, Jsonb(cond)]
    if isinstance(cond, dict) and len(cond) == 1:
        ((op, arg),) = cond.items()
        if op == "$in" and isinstance(arg, list) and all(isinstance(v, _SCALARS) for v in arg):
            if not arg:
                return "FALSE", []
            return "(metadata -> %s) = ANY(%s::jsonb[])", [key, [Jsonb(v) for v in arg]]
        if op == "$exists" and isinstance(arg, bool):
            return ("(metadata ? %s)" if arg else "NOT (metadata ? %s)"), [key]
    raise _unsupported(f)
