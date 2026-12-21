# core/kis_client.py
import aiohttp
import asyncio
import json
from pathlib import Path
import time
from typing import Dict, Any, Optional
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from .config import settings

import logging

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent

# 발급된 토큰을 만료 임박(1일 유효기간) 전까지 재사용하기 위한 여유 시간.
# 너무 늦게 갱신하면 만료된 토큰으로 요청을 보내다 401을 받을 수 있어 여유를 둔다.
TOKEN_REFRESH_MARGIN_SEC = 60 * 10

# KIS 초당 호출 제한: 실전투자는 초당 3~5건, 모의투자는 초당 1~2건 수준이므로
# 여유를 두고 안전하게 제한하여 'EGW00201 초당 거래건수를 초과하였습니다' 오류를 원천 차단한다.
MAX_REQUESTS_PER_SECOND = 3 if not settings.IS_MOCK else 1

# 호출 시작 사이의 최소 간격 (초). 실전투자 0.35초(약 2.8 req/sec), 모의투자 1.2초(약 0.8 req/sec).
MIN_REQUEST_INTERVAL_SEC = 0.35 if not settings.IS_MOCK else 1.2

# 초당 거래건수 초과(EGW00201: 게이트웨이 초과, EGW00215: 원장 초과)는 서버가 요청을
# 처리하지 않고 거절한 것이라, 조회(GET)는 잠시 뒤 재시도해도 안전하다.
RATE_LIMIT_MSG_CD = "EGW00201"
RATE_LIMIT_MSG_CDS = {"EGW00201", "EGW00215"}
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_BACKOFF_SEC = 1.5


class AsyncKISClient:
    def __init__(self):
        self.domain = settings.kis_domain
        self.app_key = settings.KIS_APP_KEY
        self.app_secret = settings.KIS_APP_SECRET
        self.session: Optional[aiohttp.ClientSession] = None
        self.access_token: Optional[str] = None
        self.token_expires_at: float = 0.0  # time.time() 기준 만료 시각
        self._token_lock = asyncio.Lock()
        self._rate_lock = asyncio.Lock()
        self._next_request_at: float = 0.0  # time.monotonic() 기준, 다음 호출이 나갈 수 있는 가장 이른 시각
        self._hashkey_deprecated: bool = False

    @property
    def token_cache_file(self) -> Path:
        p_name = getattr(settings, "PROFILE_NAME", "") or "default"
        return ROOT_DIR / "data" / f"kis_token_{p_name}.json"

    async def get_session(self) -> aiohttp.ClientSession:
        """aiohttp 세션을 생성하거나 반환합니다 (Connection Pooling)"""
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                headers={"Content-Type": "application/json"}
            )
        return self.session

    # 일시적인 네트워크 오류 발생 시 자동으로 1초, 2초, 4초 대기하며 최대 3번 재시도합니다.
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((aiohttp.ClientError, asyncio.TimeoutError))
    )
    async def issue_token(self, force_refresh: bool = False) -> str:
        """OAuth 접근 토큰을 발급받습니다. 만료 임박 전까지는 캐시된 토큰을 재사용합니다.

        KIS는 토큰을 새로 발급할 때마다 카카오톡 알림을 보내므로, 만료되지 않은
        토큰을 불필요하게 재발급받지 않도록 만료 시각을 직접 추적한다.
        """
        async with self._token_lock:  # 동시 요청들이 각자 재발급을 시도하지 않도록 직렬화
            now = time.time()
            if not force_refresh and self.access_token and now < self.token_expires_at - TOKEN_REFRESH_MARGIN_SEC:
                return self.access_token

            token_file = self.token_cache_file
            # 프로세스 간 공유 디스크 캐시 확인
            if not force_refresh and token_file.exists():
                try:
                    with open(token_file, "r", encoding="utf-8") as f:
                        cached_data = json.load(f)
                    c_token = cached_data.get("access_token")
                    c_expires = float(cached_data.get("expires_at", 0.0))
                    c_is_mock = cached_data.get("is_mock")
                    c_app_key = cached_data.get("app_key")
                    # 모의/실전 모드 또는 APP_KEY가 변경되었으면 이전 토큰 캐시 무효화
                    if c_is_mock is not None and c_is_mock != settings.IS_MOCK:
                        logger.info("모의/실전 모드 변경 감지 - 기존 토큰 캐시 무효화")
                    elif c_app_key is not None and c_app_key != self.app_key:
                        logger.info("APP_KEY 변경 감지 - 기존 토큰 캐시 무효화")
                    elif c_token and now < c_expires - TOKEN_REFRESH_MARGIN_SEC:
                        self.access_token = c_token
                        self.token_expires_at = c_expires
                        return self.access_token
                except Exception:
                    pass

            url = f"{self.domain}/oauth2/tokenP"
            payload = {
                "grant_type": "client_credentials",
                "appkey": self.app_key,
                "appsecret": self.app_secret
            }

            session = await self.get_session()
            async with session.post(url, json=payload) as response:
                data = await response.json()
                if response.status == 200:
                    self.access_token = data.get("access_token")
                    expires_in = int(data.get("expires_in", 86400))
                    self.token_expires_at = now + expires_in
                    try:
                        token_file.parent.mkdir(parents=True, exist_ok=True)
                        with open(token_file, "w", encoding="utf-8") as f:
                            json.dump(
                                {
                                    "access_token": self.access_token,
                                    "expires_at": self.token_expires_at,
                                    "is_mock": settings.IS_MOCK,
                                    "app_key": self.app_key,
                                },
                                f,
                            )
                    except Exception:
                        pass
                    print("✅ KIS API 토큰 발급 성공")
                    return self.access_token
                else:
                    raise Exception(f"토큰 발급 실패: {data}")

    async def get_hashkey(self, payload: Dict[str, Any]) -> Optional[str]:
        """주문(POST) 시 보안 해시키를 발급합니다. KIS EGW00318(폐지) 응답 시 재시도 없이 즉시 생략한다."""
        if self._hashkey_deprecated or not getattr(settings, "KIS_USE_HASHKEY", False):
            return None
        url = f"{self.domain}/uapi/hashkey"
        headers = {
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "content-type": "application/json; charset=utf-8",
        }

        session = await self.get_session()
        for attempt in range(1, 3):
            await self._throttle()
            try:
                async with session.post(url, headers=headers, json=payload) as response:
                    data = await response.json(content_type=None)
                    hk = data.get("HASH") if isinstance(data, dict) else None
                    if hk:
                        return str(hk)
                    if isinstance(data, dict) and data.get("msg_cd") == "EGW00318":
                        self._hashkey_deprecated = True
                        logger.info("KIS hashkey 미지원/폐지(EGW00318) 확인 — 이후 hashkey 생략")
                        return None
                    logger.warning(
                        f"KIS hashkey 발급 응답에 HASH 누락 (시도 {attempt}/2, status={response.status}): {str(data)[:200]}"
                    )
            except Exception as e:
                logger.warning(f"KIS hashkey 발급 예외 (시도 {attempt}/2): {e}")
            if attempt < 2:
                await asyncio.sleep(0.6)
        return None

    async def request(
        self,
        method: str,
        path: str,
        tr_id: str,
        data: Dict = None,
        params: Dict = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """모든 KIS API 호출을 담당하는 공통 비동기 메서드"""
        token = await self.issue_token()
        url = f"{self.domain}{path}"

        req_headers = {
            "authorization": f"Bearer {token}",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": tr_id,
            "custtype": "P", # 개인
        }
        if headers:
            req_headers.update({k: str(v) for k, v in headers.items() if k is not None and v is not None})

        # POST 요청(주문 등): KIS_USE_HASHKEY=True인 경우에만 hashkey 발급 시도 (기본 False: EGW00318 폐지 반영)
        if method.upper() == "POST" and data is not None and getattr(settings, "KIS_USE_HASHKEY", False) and not self._hashkey_deprecated:
            hk = await self.get_hashkey(data)
            if hk:
                req_headers["hashkey"] = hk

        # 최종 방어: aiohttp 3.14+에서 non-str 헤더 키/값 직렬화 TypeError 원천 차단
        req_headers = {str(k): str(v) for k, v in req_headers.items() if k is not None and v is not None}

        session = await self.get_session()
        # 한도 초과 거절은 조회(GET)만 재시도한다 - 주문(POST)은 재전송이 중복 주문이 될 수 있어 호출자에게 그대로 돌려준다.
        max_attempts = 1 + (RATE_LIMIT_RETRIES if method.upper() == "GET" else 0)
        for attempt in range(1, max_attempts + 1):
            await self._throttle()
            async with session.request(method, url, headers=req_headers, json=data, params=params) as response:
                status = response.status
                try:
                    result = await response.json(content_type=None)
                except Exception:
                    raw_text = await response.text()
                    result = {
                        "rt_cd": "1",
                        "msg_cd": f"HTTP_{status}",
                        "msg1": f"HTTP {status}: {raw_text[:200]}",
                        "_http_status": status,
                    }
                if isinstance(result, dict):
                    result["_http_status"] = status
                    result["_resp_headers"] = dict(response.headers)
                    # 토큰 만료 에러(EGW00123 등) 감지 시: 캐시 무효화 및 1회 강제 재발급 후 즉시 재시도
                    if result.get("msg_cd") in ("EGW00123", "EGW00121", "EGW00122"):
                        logger.warning(f"KIS 토큰 만료 에러({result.get('msg_cd')}) 감지 - 토큰 강제 재발급 후 즉시 재시도")
                        new_token = await self.issue_token(force_refresh=True)
                        req_headers["authorization"] = f"Bearer {new_token}"
                        await self._throttle()
                        async with session.request(method, url, headers=req_headers, json=data, params=params) as retry_resp:
                            retry_status = retry_resp.status
                            try:
                                result = await retry_resp.json(content_type=None)
                            except Exception:
                                raw_retry = await retry_resp.text()
                                result = {
                                    "rt_cd": "1",
                                    "msg_cd": f"HTTP_{retry_status}",
                                    "msg1": f"HTTP {retry_status}: {raw_retry[:200]}",
                                    "_http_status": retry_status,
                                }
                            if isinstance(result, dict):
                                result["_http_status"] = retry_status
                                result["_resp_headers"] = dict(retry_resp.headers)

            msg_cd = result.get("msg_cd") if isinstance(result, dict) else None
            if msg_cd not in RATE_LIMIT_MSG_CDS or attempt == max_attempts:
                return result
            logger.warning(
                f"KIS 초당 호출 한도 초과({msg_cd}) - {attempt}/{max_attempts}회 백오프({RATE_LIMIT_BACKOFF_SEC * attempt:.1f}초) 대기 후 재시도"
            )
            await asyncio.sleep(RATE_LIMIT_BACKOFF_SEC * attempt)

    async def _throttle(self) -> None:
        """직전 호출과의 최소 간격을 보장한다. 락 안에서 기다리므로 호출 순서가 유지된다."""
        async with self._rate_lock:
            wait = self._next_request_at - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_request_at = time.monotonic() + MIN_REQUEST_INTERVAL_SEC

    async def close(self):
        """앱 종료 시 세션을 안전하게 닫습니다."""
        if self.session and not self.session.closed:
            await self.session.close()
            print("💤 KIS Client 세션 정상 종료")