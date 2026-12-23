from collections.abc import Mapping


def recorded_input(record: Mapping[str, object], envelope: str) -> bool:
    content = record.get("content")
    if (
        record.get("type") != "USER_INPUT"
        or record.get("source") != "USER_EXPLICIT"
        or record.get("status") != "DONE"
        or not isinstance(content, str)
    ):
        return False
    request = f"<USER_REQUEST>\n{envelope}\n</USER_REQUEST>"
    return content == request or content.startswith(f"{request}\n<ADDITIONAL_METADATA>\n")
