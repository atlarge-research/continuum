"""Parse timestamps in Docker logs for the existing application readers."""

from datetime import datetime


def to_datetime(s):
    """Parse a datetime string from docker logs to a Python datetime object

    Args:
        s (str): Docker datetime string

    Returns:
        datetime: Python datetime object
    """
    s = s.split(" ")[0]
    s = s.replace("T", " ")

    # This + and Z business changes often. Now we're using this
    # It was (for +): s = s.replace("+", "")
    if "+" in s:
        s = s.split("+")[0]
    elif "Z" in s:
        s = s.split("Z")[0]

    s = s[: s.find(".") + 7]
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S.%f")
