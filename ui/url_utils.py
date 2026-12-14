"""현재 접속 컨텍스트(MagicDNS, localhost, 리버스 프록시 등)에 맞춰 대시보드 URL을 생성하는 유틸."""
from __future__ import annotations

import os
from typing import Mapping, Optional
from urllib.parse import urlsplit

import streamlit as st


def _extract_scheme_and_host(
    current_url: Optional[str],
    headers: Optional[Mapping[str, str]],
) -> tuple[str, str]:
    """요청 URL 또는 HTTP 헤더에서 (scheme, hostname)을 추출한다."""
    if current_url:
        parsed = urlsplit(current_url)
        if parsed.hostname:
            scheme = parsed.scheme if parsed.scheme in ("http", "https") else "http"
            return scheme, parsed.hostname

    if headers:
        lower_headers = {str(k).lower(): str(v) for k, v in headers.items()}
        raw_host = lower_headers.get("x-forwarded-host") or lower_headers.get("host") or ""
        first_host = raw_host.split(",")[0].strip()
        if first_host:
            parsed_host = urlsplit(f"//{first_host}")
            if parsed_host.hostname:
                raw_proto = lower_headers.get("x-forwarded-proto", "")
                first_proto = raw_proto.split(",")[0].strip().lower()
                scheme = first_proto if first_proto in ("http", "https") else "http"
                return scheme, parsed_host.hostname

    fallback_scheme = os.environ.get("JARVIS_PUBLIC_SCHEME", "http").strip().lower()
    if fallback_scheme not in ("http", "https"):
        fallback_scheme = "http"
    fallback_host = os.environ.get("JARVIS_PUBLIC_HOST", "localhost").strip() or "localhost"
    return fallback_scheme, fallback_host


def build_dashboard_url(port: int) -> str:
    """현재 브라우저 접속 호스트/프로토콜을 유지한 채 대상 포트 URL을 생성한다."""
    current_url: Optional[str] = None
    headers: Optional[Mapping[str, str]] = None

    try:
        current_url = getattr(st.context, "url", None)
    except Exception:
        current_url = None

    try:
        headers = getattr(st.context, "headers", None)
    except Exception:
        headers = None

    scheme, hostname = _extract_scheme_and_host(current_url, headers)
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    return f"{scheme}://{hostname}:{port}"
