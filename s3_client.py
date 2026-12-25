"""Zero-dependency S3-compatible HTTP client (AWS SigV4) for Backblaze B2, R2, S3, and MinIO.

Uses only the Python standard library (``urllib``, ``http.client``, ``hashlib``,
``hmac``, ``xml.etree.ElementTree``) so ``eagle-browse`` stays free of external
Python package dependencies.

Supports:
  - ``HEAD``, ``GET``, ``PUT``, ``DELETE``, ``ListObjectsV2`` (with pagination)
  - Streaming file downloads and automatic multipart uploads for large files
  - Conditional writes via ``If-Match`` / ``If-None-Match`` (HTTP 412 handling)
  - Presigned ``GET`` URLs (SigV4 query-string auth) for direct video streaming
  - Automatic retry with backoff on transient 429/5xx/network errors
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import http.client
import os
import ssl
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

_DOWNLOAD_CHUNK = 65536
_MULTIPART_THRESHOLD = 64 * 1024 * 1024  # 64 MiB
_MULTIPART_PART_SIZE = 16 * 1024 * 1024  # 16 MiB (B2 min part size is 5 MiB)
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"

_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class S3Error(RuntimeError):
    """Base error for S3-compatible storage operations."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class S3NotFound(S3Error):
    """Raised when an object or bucket does not exist (HTTP 404)."""


class S3PreconditionFailed(S3Error):
    """Raised on conditional write mismatch (HTTP 412)."""


@dataclass(frozen=True)
class S3Config:
    """Connection settings for an S3-compatible object store."""

    endpoint_url: str
    bucket: str
    prefix: str = "eagle"
    region: str = "us-west-004"
    access_key: str = ""
    secret_key: str = ""
    path_style: bool = True
    timeout_s: float = 30.0
    max_retries: int = 3

    def normalized_prefix(self) -> str:
        p = self.prefix.strip("/")
        return f"{p}/" if p else ""

    def full_key(self, rel_key: str) -> str:
        rel = rel_key.lstrip("/")
        base = self.normalized_prefix()
        return f"{base}{rel}" if base else rel

    def rel_key(self, full_key: str) -> str:
        base = self.normalized_prefix()
        if base and full_key.startswith(base):
            return full_key[len(base) :]
        return full_key


@dataclass(frozen=True)
class S3ObjectMeta:
    key: str
    size: int
    etag: str
    content_type: str = "application/octet-stream"
    last_modified: str = ""


@dataclass(frozen=True)
class S3ListEntry:
    key: str
    size: int
    etag: str
    last_modified: str = ""


def parse_s3_uri(uri: str) -> tuple[str, str]:
    """Parse ``s3://bucket/prefix`` or ``b2://bucket/prefix`` into ``(bucket, prefix)``."""
    text = uri.strip()
    lower = text.lower()
    if lower.startswith("s3://"):
        rest = text[5:]
    elif lower.startswith("b2://"):
        rest = text[5:]
    else:
        raise ValueError(f"Not an S3/B2 URI: {uri!r}")
    rest = rest.strip("/")
    if not rest:
        raise ValueError(f"Missing bucket name in URI: {uri!r}")
    if "/" in rest:
        bucket, prefix = rest.split("/", 1)
    else:
        bucket, prefix = rest, "eagle"
    bucket = bucket.strip()
    if not bucket:
        raise ValueError(f"Empty bucket name in URI: {uri!r}")
    return bucket, prefix.strip("/")


def _uri_encode(value: str, *, encode_slash: bool = True) -> str:
    safe = "-_.~" if encode_slash else "-_.~/"
    return urllib.parse.quote(value, safe=safe)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret_key: str, datestamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), datestamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _clean_etag(raw: str | None) -> str:
    if not raw:
        return ""
    return raw.strip().strip('"')


def _parse_xml_error(body: bytes) -> tuple[str | None, str | None]:
    if not body:
        return None, None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None, None
    code = root.findtext("Code")
    msg = root.findtext("Message")
    return code, msg


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _xml_child_text(elem: ET.Element, name: str) -> str:
    for child in elem:
        if _strip_ns(child.tag) == name:
            return child.text or ""
    return ""


class S3Client:
    """Thread-safe S3-compatible HTTP client with AWS Signature V4."""

    def __init__(self, config: S3Config) -> None:
        self.config = config
        parsed = urllib.parse.urlsplit(config.endpoint_url.strip().rstrip("/"))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid S3 endpoint URL: {config.endpoint_url!r}")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._ssl_ctx = ssl.create_default_context() if self._scheme == "https" else None

    @property
    def _default_port(self) -> int:
        return 443 if self._scheme == "https" else 80

    def _host_header(self) -> str:
        host = self._host if self.config.path_style else f"{self.config.bucket}.{self._host}"
        if self._port != self._default_port:
            return f"{host}:{self._port}"
        return host

    def _request_path(self, key: str = "") -> str:
        encoded_key = _uri_encode(key.lstrip("/"), encode_slash=False) if key else ""
        if self.config.path_style:
            bucket_seg = _uri_encode(self.config.bucket, encode_slash=True)
            if encoded_key:
                path = f"{self._base_path}/{bucket_seg}/{encoded_key}"
            else:
                path = f"{self._base_path}/{bucket_seg}"
        else:
            path = f"{self._base_path}/{encoded_key}" if encoded_key else (self._base_path or "/")
        return path if path.startswith("/") else f"/{path}"

    def _canonical_query(self, params: dict[str, str] | None) -> str:
        if not params:
            return ""
        items = sorted(
            (_uri_encode(str(k), encode_slash=True), _uri_encode(str(v), encode_slash=True))
            for k, v in params.items()
        )
        return "&".join(f"{k}={v}" for k, v in items)

    def _sign_headers(
        self,
        method: str,
        canonical_uri: str,
        canonical_qs: str,
        headers: dict[str, str],
        payload_hash: str,
        *,
        now: _dt.datetime | None = None,
    ) -> dict[str, str]:
        dt = now or _dt.datetime.now(_dt.timezone.utc)
        amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
        datestamp = dt.strftime("%Y%m%d")

        out = dict(headers)
        out["Host"] = self._host_header()
        out["x-amz-date"] = amz_date
        out["x-amz-content-sha256"] = payload_hash

        if not self.config.access_key or not self.config.secret_key:
            return out

        lower_map = {k.lower().strip(): " ".join(v.strip().split()) for k, v in out.items()}
        signed_keys = sorted(lower_map.keys())
        canonical_headers = "".join(f"{k}:{lower_map[k]}\n" for k in signed_keys)
        signed_headers = ";".join(signed_keys)

        canonical_request = "\n".join(
            [
                method.upper(),
                canonical_uri,
                canonical_qs,
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        credential_scope = f"{datestamp}/{self.config.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        key = _signing_key(self.config.secret_key, datestamp, self.config.region, "s3")
        signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        out["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.config.access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return out

    def presign_get(
        self,
        key: str,
        *,
        expires: int = 3600,
        now: _dt.datetime | None = None,
    ) -> str:
        """Generate a SigV4 presigned GET URL for direct HTTP/Range access."""
        canonical_uri = self._request_path(key)
        host_hdr = self._host_header()
        base_url = f"{self._scheme}://{host_hdr}{canonical_uri}"

        if not self.config.access_key or not self.config.secret_key:
            return base_url

        dt = now or _dt.datetime.now(_dt.timezone.utc)
        amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
        datestamp = dt.strftime("%Y%m%d")
        credential_scope = f"{datestamp}/{self.config.region}/s3/aws4_request"
        expires_clamped = max(60, min(604800, int(expires)))

        params = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.config.access_key}/{credential_scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires_clamped),
            "X-Amz-SignedHeaders": "host",
        }
        canonical_qs = self._canonical_query(params)
        canonical_request = "\n".join(
            [
                "GET",
                canonical_uri,
                canonical_qs,
                f"host:{host_hdr}\n",
                "host",
                _UNSIGNED_PAYLOAD,
            ]
        )
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _signing_key(self.config.secret_key, datestamp, self.config.region, "s3")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{base_url}?{canonical_qs}&X-Amz-Signature={signature}"

    def _connect(self, timeout: float) -> http.client.HTTPConnection:
        connect_host = (
            self._host if self.config.path_style else f"{self.config.bucket}.{self._host}"
        )
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                connect_host,
                self._port,
                timeout=timeout,
                context=self._ssl_ctx,
            )
        return http.client.HTTPConnection(connect_host, self._port, timeout=timeout)

    def _raw_request(
        self,
        method: str,
        key: str = "",
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        canonical_uri = self._request_path(key)
        canonical_qs = self._canonical_query(params)
        target = f"{canonical_uri}?{canonical_qs}" if canonical_qs else canonical_uri
        payload = body if body is not None else b""
        payload_hash = hashlib.sha256(payload).hexdigest() if payload else _EMPTY_SHA256
        base_headers = dict(headers or {})
        base_headers["User-Agent"] = "eagle-browse-s3/1"
        if body is not None or method.upper() in ("PUT", "POST"):
            base_headers["Content-Length"] = str(len(payload))
        req_timeout = timeout or self.config.timeout_s
        retries = max(0, int(self.config.max_retries))

        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            signed = self._sign_headers(method, canonical_uri, canonical_qs, base_headers, payload_hash)
            conn: http.client.HTTPConnection | None = None
            try:
                conn = self._connect(req_timeout)
                conn.request(method.upper(), target, body=payload if payload else None, headers=signed)
                resp = conn.getresponse()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                resp_body = b"" if method.upper() == "HEAD" else resp.read()
                status = resp.status
                if status in _RETRYABLE_STATUSES and attempt < retries:
                    time.sleep(min(4.0, 0.25 * (2**attempt)))
                    continue
                return status, resp_headers, resp_body
            except (OSError, http.client.HTTPException, TimeoutError) as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(min(4.0, 0.25 * (2**attempt)))
                    continue
                raise S3Error(f"S3 transport error ({method} {key or '/'}): {exc}") from exc
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
        raise S3Error(f"S3 request failed after retries: {last_exc}")

    def _raise_for_status(self, method: str, key: str, status: int, body: bytes) -> None:
        code, msg = _parse_xml_error(body)
        detail = f"{code}: {msg}" if code and msg else (code or msg or f"HTTP {status}")
        if status == 404 or code in ("NoSuchKey", "NoSuchBucket"):
            raise S3NotFound(f"S3 object not found ({key}): {detail}", status=status, code=code)
        if status == 412 or code == "PreconditionFailed":
            raise S3PreconditionFailed(
                f"S3 precondition failed ({key}): {detail}", status=status, code=code
            )
        raise S3Error(f"S3 {method} {key} failed ({status}): {detail}", status=status, code=code)

    # ── Object operations ─────────────────────────────────────────────

    def head_object(self, key: str, *, timeout: float | None = None) -> S3ObjectMeta | None:
        status, hdrs, body = self._raw_request("HEAD", key, timeout=timeout)
        if status == 404:
            return None
        if status >= 400:
            self._raise_for_status("HEAD", key, status, body)
        return S3ObjectMeta(
            key=key,
            size=int(hdrs.get("content-length") or 0),
            etag=_clean_etag(hdrs.get("etag")),
            content_type=hdrs.get("content-type") or "application/octet-stream",
            last_modified=hdrs.get("last-modified") or "",
        )

    def get_bytes(self, key: str, *, timeout: float | None = None) -> tuple[bytes, str]:
        status, hdrs, body = self._raw_request("GET", key, timeout=timeout)
        if status >= 400:
            self._raise_for_status("GET", key, status, body)
        return body, _clean_etag(hdrs.get("etag"))

    def download_file(
        self,
        key: str,
        dest: Path,
        *,
        timeout: float = 120.0,
    ) -> str | None:
        """Stream an S3 object to *dest*. Returns Content-Type or None on 404."""
        canonical_uri = self._request_path(key)
        base_headers = {"User-Agent": "eagle-browse-s3/1"}
        retries = max(0, int(self.config.max_retries))

        for attempt in range(retries + 1):
            signed = self._sign_headers("GET", canonical_uri, "", base_headers, _EMPTY_SHA256)
            conn: http.client.HTTPConnection | None = None
            try:
                conn = self._connect(timeout)
                conn.request("GET", canonical_uri, headers=signed)
                resp = conn.getresponse()
                status = resp.status
                if status == 404:
                    resp.read()
                    return None
                if status in _RETRYABLE_STATUSES and attempt < retries:
                    resp.read()
                    time.sleep(min(4.0, 0.25 * (2**attempt)))
                    continue
                if status >= 400:
                    body = resp.read()
                    self._raise_for_status("GET", key, status, body)
                ctype = resp.getheader("Content-Type") or "application/octet-stream"
                with dest.open("wb") as fh:
                    while True:
                        chunk = resp.read(_DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                return ctype
            except (OSError, http.client.HTTPException, TimeoutError) as exc:
                if attempt < retries:
                    time.sleep(min(4.0, 0.25 * (2**attempt)))
                    continue
                raise S3Error(f"S3 download error ({key}): {exc}") from exc
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
        return None

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        if_match: str | None = None,
        if_none_match: str | None = None,
        timeout: float | None = None,
    ) -> str:
        headers: dict[str, str] = {"Content-Type": content_type}
        if if_match:
            etag_val = if_match if if_match.startswith('"') else f'"{if_match}"'
            headers["If-Match"] = etag_val
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        status, hdrs, body = self._raw_request(
            "PUT", key, headers=headers, body=data, timeout=timeout or max(self.config.timeout_s, 60.0)
        )
        if status >= 400:
            self._raise_for_status("PUT", key, status, body)
        return _clean_etag(hdrs.get("etag"))

    def put_file(
        self,
        key: str,
        src: Path,
        *,
        content_type: str = "application/octet-stream",
        timeout: float = 180.0,
    ) -> str:
        """Upload *src* to *key* (single PUT or multipart upload for large files)."""
        file_size = src.stat().st_size
        if file_size <= _MULTIPART_THRESHOLD:
            return self.put_bytes(
                key,
                src.read_bytes(),
                content_type=content_type,
                timeout=timeout,
            )
        return self._put_file_multipart(key, src, content_type=content_type, timeout=timeout)

    def _put_file_multipart(
        self,
        key: str,
        src: Path,
        *,
        content_type: str,
        timeout: float,
    ) -> str:
        status, _, body = self._raw_request(
            "POST",
            key,
            params={"uploads": ""},
            headers={"Content-Type": content_type},
            body=b"",
            timeout=timeout,
        )
        if status >= 400:
            self._raise_for_status("POST", key, status, body)
        root = ET.fromstring(body)
        upload_id = _xml_child_text(root, "UploadId")
        if not upload_id:
            raise S3Error(f"Multipart initiate missing UploadId for {key}")

        parts: list[tuple[int, str]] = []
        try:
            with src.open("rb") as fh:
                part_num = 1
                while True:
                    chunk = fh.read(_MULTIPART_PART_SIZE)
                    if not chunk:
                        break
                    p_status, p_hdrs, p_body = self._raw_request(
                        "PUT",
                        key,
                        params={"partNumber": str(part_num), "uploadId": upload_id},
                        body=chunk,
                        timeout=timeout,
                    )
                    if p_status >= 400:
                        self._raise_for_status("PUT", key, p_status, p_body)
                    etag = _clean_etag(p_hdrs.get("etag"))
                    parts.append((part_num, etag))
                    part_num += 1

            xml_parts = ["<CompleteMultipartUpload>"]
            for num, etag in parts:
                xml_parts.append(
                    f"<Part><PartNumber>{num}</PartNumber><ETag>\"{etag}\"</ETag></Part>"
                )
            xml_parts.append("</CompleteMultipartUpload>")
            complete_body = "".join(xml_parts).encode("utf-8")

            c_status, c_hdrs, c_body = self._raw_request(
                "POST",
                key,
                params={"uploadId": upload_id},
                headers={"Content-Type": "application/xml"},
                body=complete_body,
                timeout=timeout,
            )
            if c_status >= 400:
                self._raise_for_status("POST", key, c_status, c_body)
            c_etag = _clean_etag(c_hdrs.get("etag"))
            if not c_etag and c_body:
                try:
                    c_root = ET.fromstring(c_body)
                    c_etag = _clean_etag(_xml_child_text(c_root, "ETag"))
                except ET.ParseError:
                    pass
            return c_etag
        except Exception:
            try:
                self._raw_request(
                    "DELETE",
                    key,
                    params={"uploadId": upload_id},
                    timeout=15.0,
                )
            except Exception:  # noqa: BLE001
                pass
            raise

    def delete_object(self, key: str, *, timeout: float | None = None) -> bool:
        status, _, body = self._raw_request("DELETE", key, timeout=timeout)
        if status == 404:
            return False
        if status >= 400:
            self._raise_for_status("DELETE", key, status, body)
        return True

    def list_objects(
        self,
        prefix: str = "",
        *,
        start_after: str | None = None,
        max_keys: int = 1000,
        timeout: float | None = None,
    ) -> Iterator[S3ListEntry]:
        """Yield all objects matching *prefix* using paginated ListObjectsV2."""
        token: str | None = None
        first_page = True
        while True:
            params: dict[str, str] = {
                "list-type": "2",
                "max-keys": str(max(1, min(1000, int(max_keys)))),
            }
            if prefix:
                params["prefix"] = prefix
            if first_page and start_after:
                params["start-after"] = start_after
            if token:
                params["continuation-token"] = token
            first_page = False

            status, _, body = self._raw_request("GET", "", params=params, timeout=timeout)
            if status >= 400:
                self._raise_for_status("LIST", prefix, status, body)

            root = ET.fromstring(body)
            for child in root:
                if _strip_ns(child.tag) == "Contents":
                    key = _xml_child_text(child, "Key")
                    if not key:
                        continue
                    size_txt = _xml_child_text(child, "Size") or "0"
                    etag = _clean_etag(_xml_child_text(child, "ETag"))
                    lm = _xml_child_text(child, "LastModified")
                    yield S3ListEntry(
                        key=key,
                        size=int(size_txt),
                        etag=etag,
                        last_modified=lm,
                    )

            is_truncated = _xml_child_text(root, "IsTruncated").lower() == "true"
            next_token = _xml_child_text(root, "NextContinuationToken")
            if not is_truncated or not next_token:
                break
            token = next_token
