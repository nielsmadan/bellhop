DETAIL_LIMIT = 200


def first_line(text: str) -> str:
    stripped = text.strip()
    line = stripped.splitlines()[0].strip() if stripped else ""
    return line if len(line) <= DETAIL_LIMIT else f"{line[:DETAIL_LIMIT]}…"


def reason(error: BaseException) -> str:
    return str(error.strerror or error) if isinstance(error, OSError) else str(error)
