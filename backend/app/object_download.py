"""Byte ranges and bounded reads for the Market file download route."""

import re
from contextlib import closing
from tempfile import SpooledTemporaryFile

from fastapi import HTTPException

CHUNK_SIZE = 1024 * 1024


def byte_range(header, size):
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header.strip())
    if match and size > 0:
        first, last = match.groups()
        if first:
            start, end = int(first), min(int(last), size - 1) if last else size - 1
            if start <= end:
                return start, end
        elif last and int(last):
            return max(0, size - int(last)), size - 1
    raise HTTPException(
        416, "无效的文件读取范围",
        headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
    )


def close_object(response):
    try:
        response.close()
    finally:
        response.release_conn()


def read_chunks(stream, first=b"", *, close=None):
    try:
        if first:
            yield first
        while chunk := stream.read(CHUNK_SIZE):
            yield chunk
    finally:
        if close:
            close()


def buffer_download(response):
    """Finish reading before committing an order's download event."""
    spool = SpooledTemporaryFile(max_size=CHUNK_SIZE)
    try:
        with closing(read_chunks(response, close=lambda: close_object(response))) as chunks:
            for chunk in chunks:
                spool.write(chunk)
        size = spool.tell()
        spool.seek(0)
        return spool, size
    except BaseException:
        spool.close()
        raise
