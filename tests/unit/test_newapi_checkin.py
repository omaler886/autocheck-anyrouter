import asyncio
import hashlib
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from core.checkin_service import CheckinService

HTTPX_CLIENT = httpx.Client
PAT = 'test-pat-do-not-expose'
REFRESH_COOKIE = 'test-refresh-do-not-expose'
ROTATED_REFRESH_COOKIE = 'test-rotated-refresh-do-not-expose'
ACCESS_TOKEN = 'test-access-token-do-not-expose'
LEGACY_SESSION = 'test-legacy-session-do-not-expose'
CHECKIN_DATE = '2026-12-21'
WAF_COOKIES = {
	name: f'test-waf-{index}-do-not-expose' for index, name in enumerate(CheckinService.Config.WAF.COOKIE_NAMES)
}


class MockNewApi:
	"""按预设步骤响应 HTTPX 请求，记录方法和路径以证明提交次数。"""

	def __init__(self):
		"""初始化空响应队列和请求记录；无参数，无返回值。"""
		self.responses: list[tuple[str, str, httpx.Response | Exception]] = []
		self.requests: list[httpx.Request] = []
		self.transport = httpx.MockTransport(self.handle_request)

	def handle_request(self, request: httpx.Request) -> httpx.Response:
		"""记录 request，按队列返回响应或抛出异常；不访问网络。"""
		self.requests.append(request)
		assert self.responses, 'Unexpected New API request'
		expected_method, expected_path, response = self.responses.pop(0)
		assert (request.method, request.url.path) == (expected_method, expected_path)
		if isinstance(response, Exception):
			raise response
		return response

	def create_client(self, **kwargs) -> httpx.Client:
		"""保留服务的 kwargs，以 MockTransport 返回真实同步 HTTPX Client。"""
		return HTTPX_CLIENT(transport=self.transport, **kwargs)


@pytest.fixture
def mock_new_api(monkeypatch):
	"""替换 HTTP/WAF 依赖；yield 请求队列，禁止启动浏览器或真实网络。"""
	api = MockNewApi()
	monkeypatch.setattr('core.checkin_service.httpx.Client', api.create_client)
	monkeypatch.setattr(
		'core.checkin_service.httpx.AsyncClient',
		Mock(side_effect=AssertionError('New API flow must use the synchronous HTTPX client')),
	)
	monkeypatch.setattr(CheckinService, '_get_waf_cookies_with_playwright', AsyncMock(return_value=WAF_COOKIES.copy()))
	yield api


def build_account(**fields) -> dict:
	"""用 fields 覆盖合成账号；返回含旧 cookies 的 PAT 配置以验证认证优先级。"""
	return {
		'site': 'anyrouter',
		'token': PAT,
		'api_user': '42',
		'cookies': {'session': LEGACY_SESSION, 'new_api_refresh': REFRESH_COOKIE},
		**fields,
	}


def build_profile(quota: int = 25000000, **fields) -> httpx.Response:
	"""用 quota 和 fields 构造资料 JSON；返回真实 HTTPX 响应。"""
	return httpx.Response(
		200, json={'success': True, 'data': {'id': 42, 'quota': quota, 'used_quota': 5000000, **fields}}
	)


def build_status(is_checked: bool = False) -> httpx.Response:
	"""按 is_checked 构造启用的签到状态；返回真实 HTTPX 响应。"""
	return httpx.Response(
		200, json={'success': True, 'data': {'enabled': True, 'stats': {'checked_in_today': is_checked}}}
	)


def build_award() -> httpx.Response:
	"""构造固定日期及奖励的成功响应；无参数，返回 HTTPX 响应。"""
	return httpx.Response(200, json={'success': True, 'data': {'checkin_date': CHECKIN_DATE, 'quota_awarded': 5000000}})


@pytest.mark.asyncio
async def test_pat_headers_exclude_legacy_cookies_and_return_fresh_balance(mock_new_api):
	"""PAT 使用同一 WAF UA、Origin/Referer，并返回签到后的额度。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status()),
		('POST', '/api/user/checkin', build_award()),
		('GET', '/api/user/self', build_profile(30000000)),
	]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is True
	assert user_info is not None
	assert user_info['quota'] == 60.0
	assert user_info['used_quota'] == 10.0
	assert user_info['api_user'] == '42'
	assert user_info['checkin_state'] == 'awarded'
	assert user_info['checkin_date'] == CHECKIN_DATE
	assert user_info['quota_awarded'] == 5000000
	assert 'checkin_error' not in user_info
	assert not mock_new_api.responses
	for request in mock_new_api.requests:
		assert request.headers['Authorization'] == f'Bearer {PAT}'
		assert request.headers['User-Agent'] == ' '.join(CheckinService.Config.Browser.USER_AGENT_PARTS)
		assert request.headers['Origin'] == CheckinService.Config.URLs.BASE
		assert request.headers['Referer'] == CheckinService.Config.URLs.CONSOLE
		assert request.headers['Accept'] == 'application/json'
		assert LEGACY_SESSION not in request.headers.get('Cookie', '')
		assert REFRESH_COOKIE not in request.headers.get('Cookie', '')
		assert all(value in request.headers['Cookie'] for value in WAF_COOKIES.values())


@pytest.mark.asyncio
@pytest.mark.parametrize('api_user', ['omitted', None, '', '42', 42])
async def test_optional_api_user_comes_from_verified_profile(mock_new_api, api_user):
	"""未指定或匹配的 api_user 均使用已验证的资料 ID。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status(True)),
	]
	account = build_account(api_user=api_user)
	if api_user == 'omitted':
		account.pop('api_user')
	success, user_info = await CheckinService().check_in_account(account, 0)

	assert success is True
	assert user_info is not None and user_info['api_user'] == '42'
	assert user_info['checkin_state'] == 'already_checked'
	assert all(request.method == 'GET' for request in mock_new_api.requests)
	assert 'checkin_date' not in user_info and 'quota_awarded' not in user_info


@pytest.mark.asyncio
async def test_profile_mismatch_prevents_every_checkin_request(mock_new_api):
	"""资料 ID 不匹配时在预检及任何签到 POST 之前失败。"""
	mock_new_api.responses = [('GET', '/api/user/self', build_profile(id=43))]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and 'api_user' in user_info['checkin_error']
	assert len(mock_new_api.requests) == 1
	assert not mock_new_api.responses


def build_failure(case: int | str) -> httpx.Response:
	"""按 case 构造 HTTP 或协议失败；响应中的合成凭据必须被过滤。"""
	if isinstance(case, int):
		return httpx.Response(case, json={'success': False, 'message': PAT})
	if case == 'invalid_json':
		return httpx.Response(200, content=f'{{bad json {PAT}', headers={'Content-Type': 'application/json'})
	if case == 'html':
		return httpx.Response(200, text=f'<html>{PAT}</html>', headers={'Content-Type': 'text/html'})
	if case == 'array':
		return httpx.Response(200, json=[PAT])
	if case == 'business_failure':
		return httpx.Response(200, json={'success': False, 'message': PAT})
	if case == 'non_boolean':
		return httpx.Response(200, json={'success': 1, 'data': {'enabled': True}})
	raise AssertionError('Unknown synthetic failure case')


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [401, 403, 429, 'invalid_json', 'html', 'array', 'business_failure', 'non_boolean'])
async def test_invalid_profile_fails_before_preflight(mock_new_api, case):
	"""资料接口拒绝或损坏时不查询签到状态，也不发送 POST。"""
	mock_new_api.responses = [('GET', '/api/user/self', build_failure(case))]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and user_info['success'] is False
	assert user_info['checkin_state'] == 'failed'
	assert user_info['checkin_error']
	assert len(mock_new_api.requests) == 1
	assert 'quota' not in user_info


@pytest.mark.asyncio
@pytest.mark.parametrize(
	'fields',
	[
		{'id': None},
		{'id': 0},
		{'id': -1},
		{'id': True},
		{'id': '42'},
		{'quota': None},
		{'quota': -1},
		{'quota': True},
		{'quota': '500000'},
		{'used_quota': None},
		{'used_quota': -1},
		{'used_quota': 1.5},
	],
)
async def test_invalid_profile_fields_prevent_write(mock_new_api, fields):
	"""ID 或额度缺失、类型错误、越界均在任何写请求前失败。"""
	mock_new_api.responses = [('GET', '/api/user/self', build_profile(**fields))]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and user_info['checkin_error']
	assert len(mock_new_api.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
	'case', [401, 403, 404, 429, 'invalid_json', 'html', 'array', 'business_failure', 'non_boolean']
)
async def test_failed_preflight_keeps_valid_profile_and_error(mock_new_api, case):
	"""预检失败仍返回可用余额及 checkin_error，且不进行签到写入。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_failure(case)),
	]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and user_info['success'] is True
	assert user_info['quota'] == 50.0
	assert user_info['checkin_state'] == 'failed'
	assert '预检失败' in user_info['checkin_error']
	assert [request.method for request in mock_new_api.requests] == ['GET', 'GET']


@pytest.mark.asyncio
@pytest.mark.parametrize(
	'payload',
	[
		{'success': True, 'data': {'enabled': False}},
		{'success': True, 'data': {'stats': {'checked_in_today': False}}},
		{'success': True, 'data': {'enabled': True, 'stats': {'checked_in_today': 0}}},
	],
)
async def test_missing_or_disabled_checkin_status_never_posts(mock_new_api, payload):
	"""未启用或缺失明确布尔状态的接口不能触发 POST。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', httpx.Response(200, json=payload)),
	]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and user_info['checkin_error']
	assert len(mock_new_api.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('status_code', [401, 403, 404, 429])
async def test_denied_post_fails_without_reconciliation_or_retry(mock_new_api, status_code):
	"""明确拒绝的 POST 直接失败，保留余额和 HTTP 原因，不重试。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status()),
		('POST', '/api/user/checkin', build_failure(status_code)),
	]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and user_info['success'] is True
	assert f'HTTP {status_code}' in user_info['checkin_error']
	assert [request.method for request in mock_new_api.requests] == ['GET', 'GET', 'POST']


@pytest.mark.asyncio
@pytest.mark.parametrize('post_failure', ['timeout', 500])
@pytest.mark.parametrize('is_confirmed', [False, True])
async def test_uncertain_post_reconciles_once_and_never_repeats_write(mock_new_api, post_failure, is_confirmed):
	"""超时和 500 仅用一次 GET 复查；确认后重读余额，不再次 POST。"""
	response = httpx.ReadTimeout(PAT) if post_failure == 'timeout' else build_failure(post_failure)
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status()),
		('POST', '/api/user/checkin', response),
		('GET', '/api/user/checkin', build_status(is_confirmed)),
	]
	if is_confirmed:
		mock_new_api.responses.append(('GET', '/api/user/self', build_profile(30000000)))
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is is_confirmed
	assert user_info is not None and user_info['success'] is True
	assert user_info['quota'] == (60.0 if is_confirmed else 50.0)
	assert user_info['checkin_state'] == ('confirmed' if is_confirmed else 'failed')
	assert sum(request.method == 'POST' for request in mock_new_api.requests) == 1
	assert (
		sum(request.method == 'GET' and request.url.path == '/api/user/checkin' for request in mock_new_api.requests)
		== 2
	)
	assert 'checkin_date' not in user_info and 'quota_awarded' not in user_info
	if not is_confirmed:
		assert '尚未签到' in user_info['checkin_error']
	assert not mock_new_api.responses


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['invalid_json', 'html', 'array', 'business_failure', 'non_boolean'])
async def test_malformed_post_fails_after_one_unchecked_reconciliation(mock_new_api, case):
	"""损坏的提交响应不能当作成功；一次复查未签到后返回失败。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status()),
		('POST', '/api/user/checkin', build_failure(case)),
		('GET', '/api/user/checkin', build_status()),
	]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and '尚未签到' in user_info['checkin_error']
	assert [request.method for request in mock_new_api.requests] == ['GET', 'GET', 'POST', 'GET']


@pytest.mark.asyncio
async def test_failed_reconciliation_stops_with_unknown_result(mock_new_api):
	"""复查不可用时报告结果未知，不增加读取次数或重发 POST。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status()),
		('POST', '/api/user/checkin', httpx.ReadTimeout(PAT)),
		('GET', '/api/user/checkin', httpx.ReadTimeout(REFRESH_COOKIE)),
	]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and '结果未知' in user_info['checkin_error']
	assert [request.method for request in mock_new_api.requests] == ['GET', 'GET', 'POST', 'GET']


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [build_failure(401), build_failure('invalid_json'), build_profile(id=43)])
async def test_failed_final_profile_does_not_return_stale_balance(mock_new_api, response):
	"""签到已确认但余额读取失败时明确报错，不返回签到前的陈旧额度。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status()),
		('POST', '/api/user/checkin', build_award()),
		('GET', '/api/user/self', response),
	]
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and '签到已确认' in user_info['checkin_error']
	assert '最新余额' in user_info['checkin_error']
	assert 'quota' not in user_info
	assert sum(request.method == 'POST' for request in mock_new_api.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('location', ['mapping', 'string', 'direct'])
async def test_refresh_exchange_uses_bearer_and_discards_rotated_cookie(mock_new_api, location, capsys):
	"""refresh 支持三种来源，仅交换一次；后续使用 Bearer，不持久化轮换值。"""
	account = build_account()
	account.pop('token')
	if location == 'string':
		account['cookies'] = f'session={LEGACY_SESSION}; new_api_refresh={REFRESH_COOKIE}'
	elif location == 'direct':
		account['new_api_refresh'] = REFRESH_COOKIE
		account['cookies'] = {'session': LEGACY_SESSION}
	before = json.dumps(account)
	mock_new_api.responses = [
		(
			'POST',
			'/api/user/auth/refresh',
			httpx.Response(
				200,
				json={'success': True, 'data': {'access_token': ACCESS_TOKEN}},
				headers={'Set-Cookie': f'new_api_refresh={ROTATED_REFRESH_COOKIE}; Path=/; HttpOnly; Secure'},
			),
		),
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status()),
		('POST', '/api/user/checkin', build_award()),
		('GET', '/api/user/self', build_profile(30000000)),
	]
	success, user_info = await CheckinService().check_in_account(account, 0)

	assert success is True
	assert user_info is not None and user_info['quota'] == 60.0
	assert json.dumps(account) == before
	refresh_request = mock_new_api.requests[0]
	assert 'Authorization' not in refresh_request.headers
	assert REFRESH_COOKIE in refresh_request.headers['Cookie']
	assert LEGACY_SESSION not in refresh_request.headers['Cookie']
	assert refresh_request.headers['Origin'] == CheckinService.Config.URLs.BASE
	assert refresh_request.headers['Referer'] == f'{CheckinService.Config.URLs.BASE}/'
	for request in mock_new_api.requests:
		assert request.headers['User-Agent'] == ' '.join(CheckinService.Config.Browser.USER_AGENT_PARTS)
	for request in mock_new_api.requests[1:]:
		assert request.headers['Authorization'] == f'Bearer {ACCESS_TOKEN}'
		assert LEGACY_SESSION not in request.headers['Cookie']
		assert REFRESH_COOKIE not in request.headers['Cookie']
		assert ROTATED_REFRESH_COOKIE not in request.headers['Cookie']
	output = json.dumps(user_info) + capsys.readouterr().out
	assert all(
		secret not in output for secret in (ACCESS_TOKEN, REFRESH_COOKIE, ROTATED_REFRESH_COOKIE, LEGACY_SESSION)
	)
	assert not mock_new_api.responses


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [401, 403, 429, 'invalid_json', 'business_failure', 'missing_token'])
async def test_failed_refresh_never_reads_profile_or_signs_in(mock_new_api, case):
	"""refresh 失败或未返回有效 token 时停止，不继续读取资料或签到。"""
	account = build_account()
	account.pop('token')
	response = (
		httpx.Response(200, json={'success': True, 'data': {}}) if case == 'missing_token' else build_failure(case)
	)
	mock_new_api.responses = [('POST', '/api/user/auth/refresh', response)]
	success, user_info = await CheckinService().check_in_account(account, 0)

	assert success is False
	assert user_info is not None and '刷新会话失败' in user_info['checkin_error']
	assert len(mock_new_api.requests) == 1


@pytest.mark.asyncio
async def test_pat_takes_priority_over_direct_refresh_and_alias(mock_new_api):
	"""token PAT 优先于 pat 别名和直接配置的 refresh，且不交换 refresh。"""
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status(True)),
	]
	success, user_info = await CheckinService().check_in_account(
		build_account(pat=ACCESS_TOKEN, new_api_refresh=REFRESH_COOKIE), 0
	)

	assert success is True
	assert user_info is not None and user_info['checkin_state'] == 'already_checked'
	assert all(request.headers['Authorization'] == f'Bearer {PAT}' for request in mock_new_api.requests)
	assert all(request.method == 'GET' for request in mock_new_api.requests)


@pytest.mark.asyncio
async def test_pat_alias_is_used_when_token_field_is_absent(mock_new_api):
	"""token 缺席时允许 pat 别名，仍排除旧 cookies。"""
	account = build_account(pat=PAT)
	account.pop('token')
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status(True)),
	]
	success, _ = await CheckinService().check_in_account(account, 0)

	assert success is True
	assert all(request.headers['Authorization'] == f'Bearer {PAT}' for request in mock_new_api.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize('token', [None, '', ' ', 123, 'bad token', 'bad\ntoken', 'bad\x00token', '无效 token'])
async def test_invalid_pat_never_falls_back_to_legacy_or_refresh(mock_new_api, token):
	"""显式配置的空或非法 PAT 不降级到旧 session 或 refresh。"""
	success, user_info = await CheckinService().check_in_account(build_account(token=token), 0)

	assert success is False
	assert user_info is not None and 'PAT 配置无效' in user_info['checkin_error']
	assert not mock_new_api.requests
	CheckinService._get_waf_cookies_with_playwright.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('waf', [None, {}, {'acw_tc': 'incomplete'}, RuntimeError(REFRESH_COOKIE)])
async def test_waf_failure_stops_api_requests_and_hides_error_details(mock_new_api, monkeypatch, waf, capsys):
	"""WAF 缺失或异常不进入 API；异常详情中的合成 cookie 不出现在输出。"""
	get_waf = AsyncMock(side_effect=waf) if isinstance(waf, Exception) else AsyncMock(return_value=waf)
	monkeypatch.setattr(CheckinService, '_get_waf_cookies_with_playwright', get_waf)
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is False
	assert user_info is not None and 'WAF' in user_info['checkin_error']
	assert not mock_new_api.requests
	assert REFRESH_COOKIE not in json.dumps(user_info) + capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['awarded', 'business_failure', 'timeout'])
async def test_result_and_logs_never_contain_credentials_or_raw_bodies(mock_new_api: MockNewApi, outcome, capsys):
	"""资料、业务失败和异常中含合成凭据时，只输出白名单字段及固定消息。"""
	secrets = [PAT, REFRESH_COOKIE, ACCESS_TOKEN, LEGACY_SESSION, ROTATED_REFRESH_COOKIE, *WAF_COOKIES.values()]
	secret_body = ' '.join(secrets)
	mock_new_api.responses = [
		(
			'GET',
			'/api/user/self',
			build_profile(access_token=secret_body, session=secret_body, email=secret_body, message=secret_body),
		)
	]
	if outcome == 'business_failure':
		mock_new_api.responses.append((
			'GET',
			'/api/user/checkin',
			httpx.Response(200, json={'success': False, 'message': secret_body}),
		))
	else:
		mock_new_api.responses.append(('GET', '/api/user/checkin', build_status()))
		if outcome == 'timeout':
			mock_new_api.responses.extend([
				('POST', '/api/user/checkin', httpx.ReadTimeout(secret_body)),
				('GET', '/api/user/checkin', build_status()),
			])
		else:
			mock_new_api.responses.extend([
				(
					'POST',
					'/api/user/checkin',
					httpx.Response(
						200,
						json={
							'success': True,
							'message': secret_body,
							'data': {'checkin_date': CHECKIN_DATE, 'quota_awarded': 5000000, 'token': secret_body},
						},
					),
				),
				('GET', '/api/user/self', build_profile(30000000, access_token=secret_body)),
			])
	success, user_info = await CheckinService().check_in_account(build_account(), 0)

	assert success is (outcome == 'awarded')
	assert user_info is not None
	allowed_fields = {
		'success',
		'api_user',
		'quota',
		'used_quota',
		'display',
		'error',
		'checkin_state',
		'checkin_message',
		'checkin_date',
		'quota_awarded',
		'checkin_error',
	}
	assert set(user_info) <= allowed_fields
	captured = capsys.readouterr()
	output = json.dumps(user_info, ensure_ascii=False) + captured.out + captured.err
	assert all(secret not in output for secret in secrets)
	assert secret_body not in output
	assert not mock_new_api.responses


@pytest.mark.asyncio
async def test_synchronous_http_work_does_not_block_async_loop(mock_new_api, monkeypatch):
	"""HTTP 响应等待期间事件循环仍能唤醒并释放线程，证明使用 to_thread。"""
	loop = asyncio.get_running_loop()
	loop_thread_id = threading.get_ident()
	request_started = asyncio.Event()
	allow_response = threading.Event()
	mock_new_api.responses = [
		('GET', '/api/user/self', build_profile()),
		('GET', '/api/user/checkin', build_status(True)),
	]

	def handle_blocked_request(request: httpx.Request) -> httpx.Response:
		"""收到 request 后等待事件循环释放；返回队列响应，超时则明确失败。"""
		assert threading.get_ident() != loop_thread_id
		loop.call_soon_threadsafe(request_started.set)
		assert allow_response.wait(timeout=2), 'Async loop could not release the HTTP worker'
		return mock_new_api.handle_request(request)

	monkeypatch.setattr(mock_new_api, 'transport', httpx.MockTransport(handle_blocked_request))
	checkin_task = asyncio.create_task(CheckinService().check_in_account(build_account(), 0))
	try:
		await asyncio.wait_for(request_started.wait(), timeout=1)
		assert not checkin_task.done()
		allow_response.set()
		success, _ = await asyncio.wait_for(checkin_task, timeout=2)
		assert success is True
	finally:
		allow_response.set()
		if not checkin_task.done():
			await asyncio.wait_for(checkin_task, timeout=3)


@pytest.mark.asyncio
async def test_agentrouter_dispatch_is_unchanged_even_with_token(mock_new_api, monkeypatch):
	"""AgentRouter 仍由原有专用实现处理，token 不改变站点路由。"""
	check_agentrouter = AsyncMock(return_value=(True, {'success': True}))
	monkeypatch.setattr(CheckinService, '_check_in_agentrouter', check_agentrouter)
	success, user_info = await CheckinService().check_in_account(build_account(site='agentrouter'), 0)

	assert success is True and user_info == {'success': True}
	check_agentrouter.assert_awaited_once()
	CheckinService._get_waf_cookies_with_playwright.assert_not_awaited()
	assert not mock_new_api.requests


def test_vendor_files_keep_exact_pinned_upstream_bytes():
	"""核对 vendor 源码、许可证的原始字节及 SHA 记录；无参数，无返回值。"""
	vendor_path = Path(__file__).resolve().parents[2] / 'src/core/vendor'
	expected_hashes = {
		'newapi.py': 'dfaef7088754e57405da161b22a5f5d98f00507e236f6a8c795bc267b6cdf366',
		'LICENSE': '33ec3e94b6a0a6bf317977d38f07c4bcefe283d8e816b2ba10897c7b48876f8a',
	}
	provenance = (vendor_path / 'UPSTREAM.md').read_text(encoding='utf-8')
	assert '3b4dfc6bbd701d3e23054c7aeae381215beab508' in provenance
	assert 'BSD-2-Clause' in provenance
	for filename, expected_hash in expected_hashes.items():
		assert hashlib.sha256((vendor_path / filename).read_bytes()).hexdigest() == expected_hash
		assert expected_hash in provenance
