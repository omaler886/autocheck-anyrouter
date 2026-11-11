import json
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from core.checkin_service import CheckinService
from core.privacy_handler import PrivacyHandler


class FakeCookies:
	"""httpx.Cookies 的最小替身"""

	def __init__(self):
		self.values: dict[str, str] = {}

	def set(self, name: str, value: str, domain: str = '', path: str = '/'):
		self.values[name] = value

	def update(self, values: dict[str, str]):
		self.values.update(values)


class FakeResponse:
	"""httpx.Response 的最小替身"""

	def __init__(self, status_code: int = 200, payload=None, headers: dict | None = None, text: str = ''):
		self.status_code = status_code
		self._payload = payload if payload is not None else {}
		self.headers = headers or {}
		self.text = text

	def json(self):
		if isinstance(self._payload, Exception):
			raise self._payload
		return self._payload


class FakeClient:
	"""httpx.AsyncClient 的最小替身，按顺序返回预设响应"""

	def __init__(self, responses: list[FakeResponse]):
		self.responses = list(responses)
		self.cookies = FakeCookies()
		self.requests: list[tuple[str, str, dict]] = []

	async def __aenter__(self):
		return self

	async def __aexit__(self, exc_type, exc, tb):
		return False

	async def get(self, url: str, **kwargs):
		self.requests.append(('GET', url, kwargs))
		return self.responses.pop(0)

	async def post(self, url: str, **kwargs):
		self.requests.append(('POST', url, kwargs))
		return self.responses.pop(0)


def _today_timestamp() -> int:
	return int(datetime.now(ZoneInfo('Asia/Shanghai')).timestamp())


@pytest.fixture(autouse=True)
def reset_agentrouter_client_id():
	"""避免进程内 client_id 缓存影响测试"""
	CheckinService._agentrouter_github_client_id = None
	yield
	CheckinService._agentrouter_github_client_id = None


class TestSiteHelpers:
	"""站点辅助方法测试"""

	def test_get_site_defaults_to_anyrouter(self):
		assert CheckinService.get_site({}) == 'anyrouter'
		assert CheckinService.get_site({'site': 'AgentRouter'}) == 'agentrouter'

	def test_balance_key_keeps_anyrouter_compatible(self):
		account = {'site': 'anyrouter', 'api_user': '149801'}
		assert CheckinService.get_balance_key(account) == '149801'

	def test_balance_key_prefixes_agentrouter(self):
		account = {'site': 'agentrouter', 'api_user': '59637'}
		assert CheckinService.get_balance_key(account) == 'agentrouter:59637'

	def test_balance_key_prefers_user_info_api_user(self):
		account = {'site': 'agentrouter', 'api_user': 'old'}
		user_info = {'api_user': '4895'}
		assert CheckinService.get_balance_key(account, user_info) == 'agentrouter:4895'

	def test_resolve_auth(self):
		assert CheckinService._resolve_agentrouter_auth({'github_session': 'x'}) == 'github'
		assert (
			CheckinService._resolve_agentrouter_auth({'username': 'u', 'password': 'p'}) == 'password'
		)  # fmt: skip
		assert CheckinService._resolve_agentrouter_auth({'cookies': {'session': 's'}}) == 'session'

	def test_extract_oauth_code(self):
		location = 'https://agentrouter.org/oauth/github?code=abc123&state=xyz'
		assert CheckinService._extract_oauth_code(location) == 'abc123'
		assert CheckinService._extract_oauth_code('https://agentrouter.org/oauth/github?state=xyz') is None
		assert CheckinService._extract_oauth_code('') is None


class TestAgentRouterCheckin:
	"""AgentRouter 签到流程测试"""

	@pytest.mark.asyncio
	async def test_session_mode_reports_success_when_checked_in_today(self):
		service = CheckinService()
		account = {
			'site': 'agentrouter',
			'auth': 'session',
			'cookies': {'session': 'mock_session'},
			'api_user': '59637',
			'name': 'AgentRouter',
		}
		client = FakeClient([
			FakeResponse(200, {'success': True, 'data': {'id': 59637, 'quota': 75000000, 'used_quota': 0}}),
			FakeResponse(
				200,
				{
					'success': True,
					'data': {
						'items': [
							{
								'created_at': _today_timestamp(),
								'content': '每日签到成功，增加额度 ＄25.000000 额度',
							}
						]
					},
				},
			),
		])

		with patch('core.checkin_service.httpx.AsyncClient', return_value=client):
			success, user_info = await service.check_in_account(account, 0)

		assert success is True
		assert user_info is not None
		assert user_info['quota'] == 150.0
		assert user_info['api_user'] == '59637'

	@pytest.mark.asyncio
	async def test_session_mode_fails_when_not_checked_in(self):
		service = CheckinService()
		account = {
			'site': 'agentrouter',
			'auth': 'session',
			'cookies': {'session': 'mock_session'},
			'api_user': '59637',
		}
		client = FakeClient([
			FakeResponse(200, {'success': True, 'data': {'id': 59637, 'quota': 75000000}}),
			FakeResponse(200, {'success': True, 'data': {'items': []}}),
		])

		with patch('core.checkin_service.httpx.AsyncClient', return_value=client):
			success, user_info = await service.check_in_account(account, 0)

		assert success is False
		assert user_info is not None
		assert user_info['success'] is True

	@pytest.mark.asyncio
	async def test_github_oauth_login_triggers_checkin(self):
		service = CheckinService()
		account = {
			'site': 'agentrouter',
			'auth': 'github',
			'github_session': 'mock_github_session',
			'api_user': '4895',
		}
		site_client = FakeClient([
			# /api/status
			FakeResponse(200, {'success': True, 'data': {'github_client_id': 'mock_client_id'}}),
			# /api/oauth/state
			FakeResponse(200, {'success': True, 'data': 'mock_state'}),
			# /api/oauth/github callback
			FakeResponse(200, {'success': True, 'data': {'id': 4895, 'checked_in': True}}),
			# /api/user/self
			FakeResponse(
				200,
				{'success': True, 'data': {'id': 4895, 'quota': 112500000, 'used_quota': 0}},
			),
			# /api/log/self
			FakeResponse(
				200,
				{'success': True, 'data': {'items': [{'created_at': _today_timestamp()}]}},
			),
		])
		github_client = FakeClient([
			FakeResponse(
				302,
				headers={'location': 'https://agentrouter.org/oauth/github?code=mock_code&state=mock_state'},
			),
		])

		with patch(
			'core.checkin_service.httpx.AsyncClient',
			side_effect=[site_client, github_client],
		):
			success, user_info = await service.check_in_account(account, 0)

		assert success is True
		assert user_info is not None
		assert user_info['quota'] == 225.0
		assert user_info['api_user'] == '4895'

		# 确认 GitHub 授权与 OAuth 回调都发生了
		assert any('github.com/login/oauth/authorize' in url for _, url, _ in github_client.requests)
		assert any('/api/oauth/github' in url for _, url, _ in site_client.requests)

	@pytest.mark.asyncio
	async def test_password_login_triggers_checkin(self):
		service = CheckinService()
		account = {
			'site': 'agentrouter',
			'auth': 'password',
			'username': 'user@example.com',
			'password': 'secret',
		}
		client = FakeClient([
			# /api/user/login
			FakeResponse(200, {'success': True, 'data': {'id': 123, 'checked_in': True}}),
			# /api/user/self
			FakeResponse(200, {'success': True, 'data': {'id': 123, 'quota': 5000000, 'used_quota': 0}}),
			# /api/log/self
			FakeResponse(
				200,
				{'success': True, 'data': {'items': [{'created_at': _today_timestamp()}]}},
			),
		])

		with patch('core.checkin_service.httpx.AsyncClient', return_value=client):
			success, user_info = await service.check_in_account(account, 0)

		assert success is True
		assert user_info is not None
		assert user_info['quota'] == 10.0

	@pytest.mark.asyncio
	async def test_github_session_invalid_returns_failure(self):
		service = CheckinService()
		account = {
			'site': 'agentrouter',
			'auth': 'github',
			'github_session': 'expired',
			'api_user': '4895',
		}
		site_client = FakeClient([
			FakeResponse(200, {'success': True, 'data': {'github_client_id': 'mock_client_id'}}),
			FakeResponse(200, {'success': True, 'data': 'mock_state'}),
		])
		github_client = FakeClient([
			FakeResponse(302, headers={'location': 'https://github.com/login'}),
		])

		with patch(
			'core.checkin_service.httpx.AsyncClient',
			side_effect=[site_client, github_client],
		):
			success, user_info = await service.check_in_account(account, 0)

		assert success is False
		assert user_info is None


class TestAgentRouterAccountValidation:
	"""Application 账号校验测试"""

	def test_agentrouter_github_account_is_valid(self):
		from application import Application

		app = Application()
		accounts = [
			{
				'name': 'AgentRouter',
				'site': 'agentrouter',
				'auth': 'github',
				'github_session': 'mock',
				'api_user': '4895',
			}
		]
		assert app._filter_valid_accounts(accounts) == accounts

	def test_agentrouter_missing_credentials_is_invalid(self):
		from application import Application

		app = Application()
		accounts = [{'name': 'AgentRouter', 'site': 'agentrouter', 'auth': 'github'}]
		assert app._filter_valid_accounts(accounts) == []

	def test_unsupported_site_is_invalid(self):
		from application import Application

		app = Application()
		accounts = [{'name': 'Unknown', 'site': 'unknown', 'cookies': 'x', 'api_user': '1'}]
		assert app._filter_valid_accounts(accounts) == []


def test_privacy_handler_available_for_display():
	"""确保 AgentRouter 余额展示复用既有脱敏逻辑"""
	handler = PrivacyHandler(show_sensitive_info=True)
	display = handler.get_safe_balance_display(quota=225.0, used=0.0)
	assert '225' in display


@pytest.mark.asyncio
async def test_optional_account_failure_does_not_trigger_notification(monkeypatch, tmp_path):
	"""可选账号失败时不应触发失败通知"""
	from application import Application

	accounts = [
		{
			'name': 'optional',
			'site': 'agentrouter',
			'auth': 'session',
			'cookies': {'session': 'x'},
			'api_user': '1',
			'optional': True,
		},
		{
			'name': 'required',
			'site': 'agentrouter',
			'auth': 'session',
			'cookies': {'session': 'y'},
			'api_user': '2',
		},
	]
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps(accounts, ensure_ascii=False))
	monkeypatch.setenv('NOTIFY_TRIGGERS', 'failed')
	monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(tmp_path / 'summary.md'))

	app = Application()
	app.balance_manager.balance_hash_file = tmp_path / 'balance_hash.txt'
	user_info = {
		'success': True,
		'quota': 1.0,
		'used_quota': 0.0,
		'api_user': '2',
		'display': 'ok',
	}

	with (
		patch(
			'core.checkin_service.CheckinService.check_in_account',
			new=AsyncMock(side_effect=[(False, None), (True, user_info)]),
		),
		patch('notif.notification_kit.NotificationKit.push_message', new=AsyncMock()) as push_message,
	):
		with pytest.raises(SystemExit) as exc_info:
			await app.run()

	assert exc_info.value.code == 0
	assert push_message.await_count == 0


@pytest.mark.asyncio
async def test_github_oauth_retries_after_waf_challenge():
	"""命中阿里云 WAF 时，应刷新 WAF cookies 后重试 state"""
	service = CheckinService()
	account = {
		'site': 'agentrouter',
		'auth': 'github',
		'github_session': 'mock_github_session',
		'api_user': '4895',
	}
	site_client = FakeClient([
		FakeResponse(200, {'success': True, 'data': {'github_client_id': 'mock_client_id'}}),
		# 第一次 state：WAF 挑战页
		FakeResponse(200, text='<html><meta name="aliyun_waf_aa" content="x"></html>'),
		# 重试 state：成功
		FakeResponse(200, {'success': True, 'data': 'mock_state'}),
		# OAuth 回调
		FakeResponse(200, {'success': True, 'data': {'id': 4895, 'checked_in': True}}),
		# /api/user/self
		FakeResponse(200, {'success': True, 'data': {'id': 4895, 'quota': 112500000, 'used_quota': 0}}),
		# /api/log/self
		FakeResponse(200, {'success': True, 'data': {'items': [{'created_at': _today_timestamp()}]}}),
	])
	github_client = FakeClient([
		FakeResponse(
			302,
			headers={'location': 'https://agentrouter.org/oauth/github?code=mock_code&state=mock_state'},
		),
	])

	with (
		patch('core.checkin_service.httpx.AsyncClient', side_effect=[site_client, github_client]),
		patch.object(
			service,
			'_get_agentrouter_waf_cookies',
			new=AsyncMock(return_value={'acw_tc': 'mock', 'acw_sc__v2': 'mock'}),
		) as waf_mock,
	):
		success, user_info = await service.check_in_account(account, 0)

	assert success is True
	assert user_info is not None
	assert waf_mock.await_count == 1
