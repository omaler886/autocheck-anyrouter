import json
import os
from unittest.mock import AsyncMock, patch

import pytest

from application import Application


def build_account(name: str, api_user: str) -> dict:
	"""创建带独立测试 PAT 的账号配置，返回安全的模拟配置。"""
	return {'name': name, 'api_user': api_user, 'token': f'test-pat-{api_user}'}


@pytest.fixture
def create_app(monkeypatch, tmp_path):
	"""配置两个账号的严格任务环境，返回应用工厂以隔离文件和网络副作用。"""
	for name in list(os.environ):
		if name.startswith('ANYROUTER_ACCOUNT_'):
			monkeypatch.delenv(name)
	monkeypatch.setenv('CHECKIN_SITE_FILTER', 'anyrouter')
	monkeypatch.setenv('CHECKIN_EXPECTED_ACCOUNTS', '2')
	monkeypatch.setenv('CHECKIN_AUTH_REQUIRED', 'pat')
	monkeypatch.setenv('NOTIFY_TRIGGERS', 'never')
	monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(tmp_path / 'summary.md'))

	def build_app(accounts):
		"""从指定模拟账号构建应用，返回使用临时余额记录的实例。"""
		monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps(accounts))
		app = Application()
		app.balance_manager.balance_hash_file = tmp_path / 'balances.json'
		return app

	return build_app


def test_pat_account_can_omit_legacy_credentials(create_app):
	app = create_app([{'name': 'first', 'token': 'test-pat'}])
	assert app._load_accounts() == [{'name': 'first', 'token': 'test-pat'}]


def test_two_unnamed_pat_accounts_are_not_merged(create_app):
	"""两个独立 PAT 省略旧标识时仍须保留，去重键不能泄露凭据。"""
	accounts = [{'token': 'first-test-pat'}, {'token': 'second-test-pat'}]
	app = create_app(accounts)
	assert app._load_accounts() == accounts
	assert app._validate_run_configuration(accounts) is True
	assert 'first-test-pat' not in app._generate_account_key(accounts[0])


def test_duplicate_pat_is_rejected_before_network(create_app):
	"""两个不同显示名不能把同一 PAT 伪装成两个账号。"""
	accounts = [build_account('first', '1'), build_account('second', '2')]
	accounts[1]['token'] = accounts[0]['token']
	app = create_app(accounts)
	assert app._validate_run_configuration(accounts) is False


@pytest.mark.parametrize('credential', ['pat', 'new_api_refresh'])
def test_compatibility_credentials_are_loaded(create_app, monkeypatch, credential):
	"""普通模式接受服务支持的别名与刷新凭据，避免加载层静默丢失账号。"""
	monkeypatch.delenv('CHECKIN_AUTH_REQUIRED')
	accounts = [{credential: 'compatibility-test-credential'}]
	app = create_app(accounts)
	assert app._load_accounts() == accounts


def test_site_filter_keeps_both_anyrouter_accounts(create_app):
	accounts = [build_account('first', '1'), build_account('second', '2')]
	other = {'site': 'agentrouter', 'auth': 'github', 'github_session': 'test-session'}
	app = create_app(accounts + [other])
	assert app._select_target_accounts(app._load_accounts()) == accounts


@pytest.mark.parametrize('expected', ['0', '-1', 'two', '101'])
def test_invalid_expected_count_is_rejected(create_app, monkeypatch, expected):
	app = create_app([build_account('first', '1'), build_account('second', '2')])
	monkeypatch.setenv('CHECKIN_EXPECTED_ACCOUNTS', expected)
	assert app._validate_run_configuration(app._load_accounts()) is False


def test_missing_account_is_rejected(create_app):
	app = create_app([build_account('first', '1')])
	assert app._validate_run_configuration(app._load_accounts()) is False


@pytest.mark.asyncio
async def test_missing_pat_stops_before_network(create_app):
	accounts = [build_account('first', '1'), {'name': 'second', 'api_user': '2', 'cookies': {'session': 'old'}}]
	app = create_app(accounts)
	with patch.object(app.checkin_service, 'check_in_account', new=AsyncMock()) as checkin:
		with pytest.raises(SystemExit) as result:
			await app.run()
	assert result.value.code == 1
	checkin.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
	'successes,optional,expected_exit', [([True, True], False, 0), ([True, False], False, 1), ([True, False], True, 1)]
)
async def test_both_accounts_must_succeed(create_app, successes, optional, expected_exit):
	accounts = [build_account('first', '1'), build_account('second', '2')]
	accounts[1]['optional'] = optional
	app = create_app(accounts)
	profile = {'success': True, 'quota': 25.0, 'used_quota': 0.0, 'display': 'ok'}
	results = [(success, {**profile, 'api_user': str(index + 1)}) for index, success in enumerate(successes)]
	with patch.object(app.checkin_service, 'check_in_account', new=AsyncMock(side_effect=results)):
		with pytest.raises(SystemExit) as result:
			await app.run()
	assert result.value.code == expected_exit


@pytest.mark.asyncio
async def test_empty_configuration_cannot_pass_strict_task(create_app):
	app = create_app([])
	with pytest.raises(SystemExit) as result:
		await app.run()
	assert result.value.code == 1


@pytest.mark.asyncio
async def test_two_pats_for_same_profile_cannot_pass_strict_task(create_app):
	"""独立 PAT 仍可能属于同一账号，严格任务必须核对资料返回的身份。"""
	app = create_app([{'token': 'first-test-pat'}, {'token': 'second-test-pat'}])
	profile = {'success': True, 'api_user': '1', 'quota': 25.0, 'used_quota': 0.0, 'display': 'ok'}
	results = [(True, profile.copy()), (True, profile.copy())]
	with patch.object(app.checkin_service, 'check_in_account', new=AsyncMock(side_effect=results)):
		with pytest.raises(SystemExit) as result:
			await app.run()
	assert result.value.code == 1


def test_unknown_site_filter_is_rejected(create_app, monkeypatch):
	app = create_app([build_account('first', '1'), build_account('second', '2')])
	monkeypatch.setenv('CHECKIN_SITE_FILTER', 'unknown')
	with pytest.raises(ValueError, match='过滤条件'):
		app._select_target_accounts(app._load_accounts())
