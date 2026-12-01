import random, string


def generate_id(length: int = 8) -> str:
    # `random.choices(k=0)` / `k<0` yields "", and an empty id is indistinguishable
    # from "no id" everywhere downstream (chat routing, kvp keys, queue dedupe).
    try:
        size = int(length)
    except (TypeError, ValueError):
        size = 8
    if size <= 0:
        size = 8
    return "".join(random.choices(string.ascii_letters + string.digits, k=size))
