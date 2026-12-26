import re
from pathlib import Path


def sanitize_filename(filename: str) -> str:
    if (
        not filename
        or "\x00" in filename
        or filename in {".", ".."}
        or filename.endswith(("/", "\\", "/.", "/..", "\\.", "\\.."))
    ):
        raise ValueError(f"Invalid filename: {filename!r}")
    clean = Path(filename).name
    if not clean or clean in {".", ".."} or "/" in clean or "\\" in clean:
        raise ValueError(f"Invalid filename: {filename!r}")
    return clean


def parse_content_disposition(header_value):
    match = re.match(r"""form-data; (?P<parameters>.+)""", header_value)
    if match:
        parameters = match.groupdict()["parameters"]
        parsed_data = {}
        for param in parameters.split(";"):
            param = param.strip()
            if not param:
                continue
            key, value = param.split("=", 1)
            parsed_data[key.strip('"')] = value.strip('"')
        if "filename" in parsed_data:
            parsed_data["filename"] = sanitize_filename(parsed_data["filename"])
        return parsed_data
    raise ValueError(header_value)
