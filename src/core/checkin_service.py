import asyncio
import json
import os
import re
from datetime import datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
from playwright.async_api import async_playwright

from core.privacy_handler import PrivacyHandler
from core.vendor.newapi import (
	NEW_API_AUTH_REFRESH_PATH,
	NEW_API_REFRESH_COOKIE_NAME,
	CheckinResult,
	exchange_refresh_cookie,
	execute_new_api_checkin,
)
from tools.logger import logger


class _GitHubAuthorizeFormParser(HTMLParser):
	"""解析 GitHub OAuth 授权确认页中的表单"""

	def __init__(self):
		super().__init__()
		self.action: str | None = None
		self.inputs: dict[str, str] = {}
		self._in_form = False

	def handle_starttag(self, tag: str, attrs):
		attributes = dict(attrs)

		if tag == 'form' and self.action is None:
			action = attributes.get('action') or ''
			if '/login/oauth/authorize' in action:
				self.action = action
				self._in_form = True
			return

		if tag == 'input' and self._in_form:
			name = attributes.get('name')
			if name:
				self.inputs[name] = attributes.get('value') or ''

	def handle_endtag(self, tag: str):
		if tag == 'form' and self._in_form:
			self._in_form = False


class CheckinService:
	"""多站点签到服务（AnyRouter / AgentRouter）"""

	class Config:
		"""服务配置"""

		class Sites:
			"""支持的站点"""

			ANYROUTER = 'anyrouter'
			AGENTROUTER = 'agentrouter'

			BASE_URLS = {
				ANYROUTER: 'https://anyrouter.top',
				AGENTROUTER: 'https://agentrouter.org',
			}

		class Auth:
			"""AgentRouter 登录方式"""

			GITHUB = 'github'
			PASSWORD = 'password'
			SESSION = 'session'

		class URLs:
			"""AnyRouter URL 配置（保持向后兼容）"""

			BASE = 'https://anyrouter.top'
			LOGIN = f'{BASE}/login'
			API_BASE = f'{BASE}/api'
			USER_INFO = f'{API_BASE}/user/self'
			CHECKIN = f'{API_BASE}/user/sign_in'
			NEW_API_CHECKIN = f'{API_BASE}/user/checkin'
			CONSOLE = f'{BASE}/console'

		class AgentRouter:
			"""AgentRouter URL 与参数配置"""

			# 官方备用域名，与主域名功能完全一致；主域名在部分 IP（如 GitHub Actions
			# runner）会被 WAF/风控返回空响应，备用域名更稳定。
			BASE = 'https://ps.air-outer.com'
			API_BASE = f'{BASE}/api'
			STATUS = f'{API_BASE}/status'
			USER_INFO = f'{API_BASE}/user/self'
			LOGIN = f'{API_BASE}/user/login'
			OAUTH_STATE = f'{API_BASE}/oauth/state'
			OAUTH_GITHUB = f'{API_BASE}/oauth/github'
			CHECKIN_LOG = f'{API_BASE}/log/self'
			GITHUB_AUTHORIZE = 'https://github.com/login/oauth/authorize'
			GITHUB_FALLBACK_CLIENT_ID = 'Ov23lidtiR4LeVZvVRNL'
			QUOTA_PER_UNIT = 500000
			CHECKIN_LOG_TYPE = 4

		class Env:
			"""环境变量配置"""

			ACCOUNTS_KEY = 'ANYROUTER_ACCOUNTS'
			ACCOUNT_PREFIX = 'ANYROUTER_ACCOUNT_'
			SHOW_SENSITIVE_INFO = 'SHOW_SENSITIVE_INFO'
			REPO_VISIBILITY = 'REPO_VISIBILITY'
			AGENTROUTER_PROXY = 'AGENTROUTER_PROXY'
			ACTIONS_RUNNER_DEBUG = 'ACTIONS_RUNNER_DEBUG'
			GITHUB_STEP_SUMMARY = 'GITHUB_STEP_SUMMARY'
			CI = 'CI'
			GITHUB_ACTIONS = 'GITHUB_ACTIONS'

		class File:
			"""文件配置"""

			BALANCE_HASH_NAME = 'balance_hash.txt'

		class Browser:
			"""浏览器配置"""

			USER_AGENT_PARTS = [
				'Mozilla/5.0',
				'(Windows NT 10.0; Win64; x64)',
				'AppleWebKit/537.36',
				'(KHTML, like Gecko)',
				'Chrome/138.0.0.0',
				'Safari/537.36',
			]
			ARGS = [
				'--disable-blink-features=AutomationControlled',
				'--disable-dev-shm-usage',
				'--disable-web-security',
				'--disable-features=VizDisplayCompositor',
				'--no-sandbox',
			]

		class WAF:
			"""AnyRouter WAF 配置"""

			COOKIE_NAMES = ['acw_tc', 'cdn_sec_tc', 'acw_sc__v2']

		class Time:
			"""时间配置"""

			AGENTROUTER_TIMEZONE = 'Asia/Shanghai'

	# AgentRouter 的 github_client_id 在进程内缓存，避免每个账号都请求 /api/status
	_agentrouter_github_client_id: str | None = None

	@staticmethod
	def get_site(account_info: dict[str, Any]) -> str:
		"""获取账号所属站点，默认 AnyRouter（兼容旧配置）"""
		site = str(account_info.get('site') or CheckinService.Config.Sites.ANYROUTER).strip().lower()
		return site

	@staticmethod
	def get_balance_key(account_info: dict[str, Any], user_info: dict[str, Any] | None = None) -> str:
		"""
		生成用于余额历史记录的账号标识

		AnyRouter 保持原有 api_user 作为 key，避免升级后误报余额变化；
		AgentRouter 使用 site:api_user，防止与 AnyRouter 的用户 ID 冲突。
		"""
		site = CheckinService.get_site(account_info)
		api_user = ''

		if user_info and user_info.get('api_user'):
			api_user = str(user_info['api_user'])

		if not api_user:
			api_user = str(account_info.get('api_user') or '')

		if not api_user:
			api_user = str(account_info.get('username') or account_info.get('name') or '')

		if site == CheckinService.Config.Sites.ANYROUTER:
			return api_user

		return f'{site}:{api_user}'

	async def check_in_account(
		self,
		account_info: dict[str, Any],
		account_index: int,
	) -> tuple[bool, dict[str, Any] | None]:
		"""
		为单个账号执行签到操作

		Args:
		    account_info: 账号配置信息
		    account_index: 账号索引

		Returns:
		    tuple[bool, dict[str, Any] | None]: (是否签到成功, 用户信息)
		"""
		privacy_handler = PrivacyHandler(PrivacyHandler.should_show_sensitive_info())
		account_name = privacy_handler.get_safe_account_name(account_info, account_index)
		site = self.get_site(account_info)

		logger.processing(f'开始处理 {account_name}（{site}）')

		if site == self.Config.Sites.AGENTROUTER:
			return await self._check_in_agentrouter(
				account_info=account_info,
				account_name=account_name,
				privacy_handler=privacy_handler,
			)

		return await self._check_in_anyrouter(
			account_info=account_info,
			account_name=account_name,
			privacy_handler=privacy_handler,
		)

	async def _check_in_anyrouter(
		self,
		account_info: dict[str, Any],
		account_name: str,
		privacy_handler: PrivacyHandler,
	) -> tuple[bool, dict[str, Any] | None]:
		"""按凭据选择 New API 签到，或保持原有 session 签到流程。"""
		# 解析账号配置
		cookies_data = account_info.get('cookies', {})
		if any(key in account_info for key in ('token', 'pat', NEW_API_REFRESH_COOKIE_NAME)) or (
			NEW_API_REFRESH_COOKIE_NAME in self._parse_cookies(cookies_data)
		):
			return await self._check_in_anyrouter_new_api(account_info, account_name, privacy_handler)

		api_user = account_info.get('api_user', '')

		# 未找到 API 用户标识符
		if not api_user:
			logger.error('未找到 API 用户标识符', account_name)
			return False, None

		# 解析用户 cookies
		user_cookies = self._parse_cookies(cookies_data)
		if not user_cookies:
			logger.error('配置格式无效', account_name)
			return False, None

		# 步骤1：获取 WAF cookies
		waf_cookies = await self._get_waf_cookies_with_playwright(account_name)
		if not waf_cookies:
			logger.error('无法获取 WAF cookies', account_name)
			return False, None

		# 步骤2：使用 httpx 进行 API 请求
		async with httpx.AsyncClient(http2=True, timeout=30.0) as client:
			try:
				# 合并 WAF cookies 和用户 cookies
				all_cookies = {**waf_cookies, **user_cookies}
				client.cookies.update(all_cookies)

				headers = {
					'User-Agent': ' '.join(self.Config.Browser.USER_AGENT_PARTS),
					'Referer': self.Config.URLs.CONSOLE,
					'Origin': self.Config.URLs.BASE,
					'new-api-user': api_user,
					'Accept': 'application/json, text/plain, */*',
					'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
					'Accept-Encoding': 'gzip, deflate, br, zstd',
					'Connection': 'keep-alive',
					'Sec-Fetch-Dest': 'empty',
					'Sec-Fetch-Mode': 'cors',
					'Sec-Fetch-Site': 'same-origin',
				}

				# 获取用户信息
				user_info = await self._get_user_info(
					client=client,
					headers=headers,
					privacy_handler=privacy_handler,
				)
				if user_info and user_info.get('success'):
					logger.info(user_info['display'], account_name)
					user_info['api_user'] = str(api_user)
				elif user_info:
					logger.warning(user_info.get('error', '未知错误'), account_name)

				logger.debug(
					message='执行签到',
					tag='网络',
					account_name=account_name,
				)

				# 更新签到请求头
				checkin_headers = headers.copy()
				checkin_headers.update({
					'Content-Type': 'application/json',
					'X-Requested-With': 'XMLHttpRequest'
				})  # fmt: skip

				response = await client.post(
					url=self.Config.URLs.CHECKIN,
					headers=checkin_headers,
					timeout=30,
				)

				logger.debug(
					message=f'响应状态码 {response.status_code}',
					tag='响应',
					account_name=account_name,
				)

				# HTTP 请求失败
				if response.status_code != 200:
					logger.error(f'签到失败 - HTTP {response.status_code}', account_name)
					return False, user_info

				# 处理响应结果
				try:
					result = response.json()
					if result.get('ret') == 1 or result.get('code') == 0 or result.get('success'):
						logger.success('签到成功!', account_name)
						return True, user_info

					# 签到失败
					error_msg = result.get('msg', result.get('message', '未知错误'))
					logger.error(f'签到失败 - {error_msg}', account_name)
					return False, user_info

				except json.JSONDecodeError:
					# 如果不是 JSON 响应，检查是否包含成功标识
					if 'success' in response.text.lower():
						logger.success('签到成功!', account_name)
						return True, user_info

					# 签到失败
					logger.error('签到失败 - 无效响应格式', account_name)
					return False, user_info

			except Exception as e:
				logger.error(
					message=f'签到过程中发生错误 - {str(e)[:50]}...',
					account_name=account_name,
					exc_info=True,
				)
				return False, None

	async def _check_in_anyrouter_new_api(
		self,
		account_info: dict[str, Any],
		account_name: str,
		privacy_handler: PrivacyHandler,
	) -> tuple[bool, dict[str, Any]]:
		"""用账号凭据和日志名称获取 WAF；在线程执行 API 并返回安全结果。"""
		try:
			token, refresh_cookie = self._resolve_new_api_credentials(account_info)
		except ValueError as error:
			return self._fail_new_api_checkin(str(error))

		try:
			waf_cookies = await self._get_waf_cookies_with_playwright(account_name)
		except Exception as error:
			return self._fail_new_api_checkin(f'无法获取 WAF cookies ({type(error).__name__})')
		if not waf_cookies or any(not waf_cookies.get(name) for name in self.Config.WAF.COOKIE_NAMES):
			return self._fail_new_api_checkin('无法获取 WAF cookies，未发送 New API 请求')

		# 同一个线程拥有同步客户端，避免上游 HTTPX 调用阻塞事件循环。
		success, user_info = await asyncio.to_thread(
			self._run_anyrouter_new_api,
			token,
			refresh_cookie,
			{name: waf_cookies[name] for name in self.Config.WAF.COOKIE_NAMES},
			account_info.get('api_user'),
			privacy_handler,
		)
		if success:
			logger.info(user_info['display'], account_name)
			logger.success(user_info['checkin_message'], account_name)
		else:
			logger.error(user_info['checkin_error'], account_name)
		return success, user_info

	@staticmethod
	def _resolve_new_api_credentials(account_info: dict[str, Any]) -> tuple[str | None, str | None]:
		"""从 account_info 优先选 PAT；返回 (PAT, refresh)，非法值抛出安全错误。"""
		has_pat = 'token' in account_info or 'pat' in account_info
		if has_pat:
			credential = account_info.get('token') if 'token' in account_info else account_info.get('pat')
		else:
			credential = account_info.get(NEW_API_REFRESH_COOKIE_NAME)
			if NEW_API_REFRESH_COOKIE_NAME not in account_info:
				credential = CheckinService._parse_cookies(account_info.get('cookies', {})).get(
					NEW_API_REFRESH_COOKIE_NAME
				)
		normalized = credential.strip() if isinstance(credential, str) else ''
		if not normalized or any(ord(character) < 33 or ord(character) > 126 for character in normalized):
			label = 'PAT' if has_pat else NEW_API_REFRESH_COOKIE_NAME
			raise ValueError(f'{label} 配置无效，未发送 New API 请求')
		if not has_pat and any(character in normalized for character in ';,"\\'):
			raise ValueError('new_api_refresh 配置无效，未发送 New API 请求')
		return (normalized, None) if has_pat else (None, normalized)

	def _run_anyrouter_new_api(
		self,
		token: str | None,
		refresh_cookie: str | None,
		waf_cookies: dict[str, str],
		expected_api_user: Any,
		privacy_handler: PrivacyHandler,
	) -> tuple[bool, dict[str, Any]]:
		"""在线程用凭据、WAF 和预期 ID 创建客户端；返回签到及余额的安全结果。"""
		headers = {
			'User-Agent': ' '.join(self.Config.Browser.USER_AGENT_PARTS),
			'Origin': self.Config.URLs.BASE,
			'Referer': self.Config.URLs.CONSOLE,
			'Accept': 'application/json',
		}
		try:
			with httpx.Client(http2=True, timeout=30.0, follow_redirects=False, headers=headers) as client:
				client.cookies.update(waf_cookies)
				refresh_error = '未配置有效的 PAT 或 new_api_refresh'
				if not token and refresh_cookie:
					client.cookies.set(
						NEW_API_REFRESH_COOKIE_NAME,
						refresh_cookie,
						domain=urlparse(self.Config.URLs.BASE).hostname or '',
						path=NEW_API_AUTH_REFRESH_PATH,
					)
					token, refresh_error = exchange_refresh_cookie(client, self.Config.URLs.BASE)
					# 仅本次交换兼容 refresh；不持久化轮换值，也不把 session 带入 PAT 请求。
					client.cookies.clear()
					client.cookies.update(waf_cookies)
				if not token:
					return self._fail_new_api_checkin(f'刷新会话失败。{refresh_error}')
				client.headers['Authorization'] = f'Bearer {token}'
				return self._execute_anyrouter_new_api(client, expected_api_user, privacy_handler)
		except Exception as error:
			# HTTP 异常可能包含凭据或响应正文，只报告类型。
			return self._fail_new_api_checkin(f'New API 请求失败 ({type(error).__name__})')

	def _execute_anyrouter_new_api(
		self,
		client: httpx.Client,
		expected_api_user: Any,
		privacy_handler: PrivacyHandler,
	) -> tuple[bool, dict[str, Any]]:
		"""用 client 验证预期 ID、调用上游及重读余额；返回 (签到成功, 安全资料)。"""
		user_info = self._get_new_api_user_info(client, expected_api_user, privacy_handler)
		if not user_info['success']:
			return self._fail_new_api_checkin(f'账户资料验证失败，未发送签到请求。{user_info["error"]}', user_info)

		try:
			# 上游会补充 Accept，规范大小写避免与 HTTPX 的小写键合并为重复头。
			headers = {name: client.headers[name] for name in ('Authorization', 'User-Agent', 'Origin', 'Referer')}
			result = execute_new_api_checkin(client, self.Config.URLs.NEW_API_CHECKIN, headers)
		except Exception as error:
			return self._fail_new_api_checkin(f'New API 签到失败 ({type(error).__name__})', user_info)
		if result.state in ('awarded', 'confirmed'):
			user_info = self._get_new_api_user_info(client, user_info['api_user'], privacy_handler)
			if not user_info['success']:
				return self._fail_new_api_checkin(f'签到已确认，但获取最新余额失败。{user_info["error"]}', user_info)
		return self._attach_new_api_checkin_result(user_info, result)

	def _get_new_api_user_info(
		self,
		client: httpx.Client,
		expected_api_user: Any,
		privacy_handler: PrivacyHandler,
	) -> dict[str, Any]:
		"""用 client 校验资料及预期 ID；返回兼容的安全余额或固定错误，不返回正文。"""
		try:
			response = client.get(self.Config.URLs.USER_INFO)
		except httpx.RequestError as error:
			return {'success': False, 'error': f'获取用户信息失败 ({type(error).__name__})'}
		if response.status_code != 200:
			return {'success': False, 'error': f'获取用户信息失败：HTTP {response.status_code}'}
		mime = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
		if mime != 'application/json' and not mime.endswith('+json'):
			return {'success': False, 'error': '获取用户信息失败：响应不是 JSON'}
		try:
			payload = response.json()
		except ValueError:
			return {'success': False, 'error': '获取用户信息失败：无效的 JSON 响应'}
		if not isinstance(payload, dict) or payload.get('success') is not True:
			return {'success': False, 'error': '获取用户信息失败：资料接口未返回成功结果'}
		profile = payload.get('data')
		if not isinstance(profile, dict):
			return {'success': False, 'error': '获取用户信息失败：无效的账户资料'}
		user_id = profile.get('id')
		quota = profile.get('quota')
		used_quota = profile.get('used_quota', 0)
		if type(user_id) is not int or user_id <= 0:
			return {'success': False, 'error': '获取用户信息失败：缺少有效的用户 ID'}
		if type(quota) is not int or quota < 0 or type(used_quota) is not int or used_quota < 0:
			return {'success': False, 'error': '获取用户信息失败：无效的账户额度'}
		if expected_api_user not in (None, '') and str(user_id) != str(expected_api_user).strip():
			return {'success': False, 'error': '账户资料 ID 与配置的 api_user 不匹配'}
		quota = round(quota / 500000, 2)
		used_quota = round(used_quota / 500000, 2)
		return {
			'success': True,
			'api_user': str(user_id),
			'quota': quota,
			'used_quota': used_quota,
			'display': privacy_handler.get_safe_balance_display(quota=quota, used=used_quota),
		}

	@staticmethod
	def _attach_new_api_checkin_result(user_info: dict[str, Any], result: CheckinResult) -> tuple[bool, dict[str, Any]]:
		"""把上游 result 的安全字段加入白名单 user_info；返回原有二元结果。"""
		user_info.update(checkin_state=result.state, checkin_message=result.message)
		if result.state == 'awarded':
			# 固定上游 SHA 的奖励摘要只含已验证的 ISO 日期和非负整数。
			award = re.fullmatch(r'(\d{4}-\d{2}-\d{2}) 签到成功，获得 (\d+) 额度', result.message)
			if award is None:
				return CheckinService._fail_new_api_checkin('上游返回了无法识别的奖励摘要', user_info)
			user_info.update(checkin_date=award.group(1), quota_awarded=int(award.group(2)))
		if not result.success:
			user_info['checkin_error'] = result.message
		return result.success, user_info

	@staticmethod
	def _fail_new_api_checkin(message: str, user_info: dict[str, Any] | None = None) -> tuple[bool, dict[str, Any]]:
		"""用固定 message 保留可用 user_info；返回带 checkin_error 的失败结果。"""
		if user_info is None:
			user_info = {'success': False, 'error': message}
		return CheckinService._attach_new_api_checkin_result(user_info, CheckinResult('failed', message))

	async def _check_in_agentrouter(
		self,
		account_info: dict[str, Any],
		account_name: str,
		privacy_handler: PrivacyHandler,
	) -> tuple[bool, dict[str, Any] | None]:
		"""
		AgentRouter 签到流程

		AgentRouter 没有独立的签到接口：每日额度在「登录」时由服务端发放。
		因此这里通过重新登录来触发签到，并用 /api/log/self?type=4 核验。
		"""
		auth = self._resolve_agentrouter_auth(account_info)
		config_cookies = self._parse_cookies(account_info.get('cookies', {}))
		api_user = str(account_info.get('api_user') or '')

		if auth == self.Config.Auth.SESSION and not api_user:
			logger.error('session 模式必须配置 api_user', account_name)
			return False, None

		# GitHub Actions 等机房 IP 会被阿里云 WAF 拦截；配置了专用代理（如 hk3 SSH
		# SOCKS，出口为香港 IP）时，AgentRouter 的全部 API 请求改走代理。
		proxy = self._agentrouter_proxy()
		if proxy:
			logger.info('AgentRouter API 走专用代理绕过 WAF', account_name)

		async with httpx.AsyncClient(http2=True, timeout=30.0, follow_redirects=False, proxy=proxy) as client:
			# 只把站点 cookie 发给 agentrouter.org，避免泄露到 github.com
			for name, value in config_cookies.items():
				client.cookies.set(name, value, domain='agentrouter.org')

			try:
				login_data: dict[str, Any] | None = None
				login_failed_reason: str | None = None

				if auth == self.Config.Auth.GITHUB:
					login_data, login_failed_reason = await self._agentrouter_login_github(
						client=client,
						account_info=account_info,
						account_name=account_name,
					)
				elif auth == self.Config.Auth.PASSWORD:
					login_data, login_failed_reason = await self._agentrouter_login_password(
						client=client,
						account_info=account_info,
						account_name=account_name,
					)

				if login_data and login_data.get('id'):
					api_user = str(login_data['id'])

				# 登录失败且没有可用的站点 session 时，没必要继续查询
				if auth != self.Config.Auth.SESSION and login_data is None and not config_cookies:
					logger.error(login_failed_reason or 'AgentRouter 登录失败', account_name)
					return False, None

				if not api_user:
					logger.error(login_failed_reason or '未能获取 AgentRouter 用户 ID', account_name)
					return False, None

				headers = self._agentrouter_headers(api_user)

				# 登录成功或 session 模式：获取余额
				user_info = await self._agentrouter_get_user_info(
					client=client,
					headers=headers,
					privacy_handler=privacy_handler,
					account_name=account_name,
				)
				if user_info.get('success'):
					logger.info(user_info['display'], account_name)
				elif auth == self.Config.Auth.SESSION:
					logger.error(user_info.get('error', 'AgentRouter session 已失效'), account_name)
					return False, user_info

				# 核验今日签到记录
				checked_today = await self._agentrouter_has_checked_in_today(
					client=client,
					headers=headers,
					account_name=account_name,
				)
				if checked_today is None:
					# 日志接口不可用时，退回登录响应的 checked_in 标记
					checked_today = bool((login_data or {}).get('checked_in'))

				if checked_today:
					logger.success('签到成功!（今日签到记录已确认）', account_name)
					return True, user_info

				if auth == self.Config.Auth.SESSION:
					logger.error(
						'今日尚未签到，且 session 模式无法触发签到（AgentRouter 仅在登录时发放额度）',
						account_name,
					)
				elif login_data is not None:
					logger.error(
						login_failed_reason or '登录已完成，但未检测到今日签到记录',
						account_name,
					)
				else:
					logger.error(login_failed_reason or 'AgentRouter 登录失败', account_name)

				return False, user_info

			except httpx.TimeoutException:
				logger.error('AgentRouter 请求超时', account_name)
				return False, None
			except httpx.RequestError as e:
				logger.error(
					message=f'AgentRouter 网络错误 - {str(e)[:50]}...',
					account_name=account_name,
				)
				return False, None
			except Exception as e:
				logger.error(
					message=f'AgentRouter 签到过程中发生错误 - {str(e)[:50]}...',
					account_name=account_name,
					exc_info=True,
				)
				return False, None

	async def _agentrouter_login_github(
		self,
		client: httpx.AsyncClient,
		account_info: dict[str, Any],
		account_name: str,
	) -> tuple[dict[str, Any] | None, str | None]:
		"""使用 GitHub 登录态重走 OAuth 登录，登录成功即完成签到"""
		github_session = str(account_info.get('github_session') or '').strip()
		if not github_session:
			return None, '缺少 github_session 配置'

		client_id = await self._get_agentrouter_github_client_id(client)
		if not client_id:
			return None, '无法获取 AgentRouter 的 GitHub client_id'

		headers = self._agentrouter_headers()

		# 1. 获取签名 state，同时服务端会在 session cookie 中记录 oauth_state
		state_response = await client.get(
			self.Config.AgentRouter.OAUTH_STATE,
			params={'mode': 'login'},
			headers=headers,
		)
		state_data = self._safe_json(state_response)
		state = str((state_data or {}).get('data') or '')

		# GitHub Actions 等 IP 会命中阿里云 WAF，返回 200 但内容不是 JSON。
		# 用无头浏览器拿一次 WAF cookies 后重试。
		if state_response.status_code != 200 or not state:
			detail = str((state_data or {}).get('message') or state_response.text[:120]).strip()
			logger.warning(f'OAuth state 获取失败，尝试刷新 WAF cookies：{detail}', account_name)

			waf_cookies = await self._get_agentrouter_waf_cookies(account_name)
			if waf_cookies:
				for name, value in waf_cookies.items():
					client.cookies.set(name, value, domain='ps.air-outer.com')
				state_response = await client.get(
					self.Config.AgentRouter.OAUTH_STATE,
					params={'mode': 'login'},
					headers=headers,
				)
				state_data = self._safe_json(state_response)
				state = str((state_data or {}).get('data') or '')

		if state_response.status_code != 200 or not state:
			detail = str((state_data or {}).get('message') or state_response.text[:120]).strip()
			return None, f'获取 OAuth state 失败（HTTP {state_response.status_code}）：{detail}'

		logger.debug(message='已获取 OAuth state，开始 GitHub 授权', tag='AgentRouter', account_name=account_name)

		# 2. 用 GitHub 登录态换 code
		github_cookies = {
			'user_session': github_session,
			'logged_in': 'yes',
			'__Host-user_session_same_site': github_session,
		}
		github_headers = {
			'User-Agent': ' '.join(self.Config.Browser.USER_AGENT_PARTS),
			'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
			'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
		}

		async with httpx.AsyncClient(
			http2=True,
			timeout=30.0,
			follow_redirects=False,
			cookies=github_cookies,
			headers=github_headers,
		) as github_client:
			authorize_response = await github_client.get(
				self.Config.AgentRouter.GITHUB_AUTHORIZE,
				params={
					'client_id': client_id,
					'state': state,
					'scope': 'user:email',
				},
			)

			# 首次授权时 GitHub 会返回确认页，需要提交同意表单
			if authorize_response.status_code == 200:
				if urlparse(str(authorize_response.url)).path == '/login':
					return None, 'GitHub 登录态已失效，请更新 github_session'

				form = _GitHubAuthorizeFormParser()
				form.feed(authorize_response.text)
				if not form.action:
					return None, 'GitHub 授权页解析失败（未找到表单）'

				action = form.action
				if action.startswith('http'):
					post_url = action
				elif action.startswith('/'):
					post_url = f'https://github.com{action}'
				else:
					post_url = f'https://github.com/{action}'

				form_data = dict(form.inputs)
				form_data['authorize'] = '1'
				authorize_response = await github_client.post(
					post_url,
					data=form_data,
				)

			location = authorize_response.headers.get('location', '')
			code = self._extract_oauth_code(location)
			if not code:
				if '/login' in location:
					return None, 'GitHub 登录态已失效，请更新 github_session'
				if '/sessions/two-factor' in location:
					return None, 'GitHub 账号启用了两步验证，无法自动登录'
				return None, f'GitHub 授权失败（HTTP {authorize_response.status_code}）'

		# 3. 回调 AgentRouter 完成登录（服务端在登录流程中发放签到额度）
		callback_response = await client.get(
			self.Config.AgentRouter.OAUTH_GITHUB,
			params={'code': code, 'state': state, 'mode': 'login'},
			headers=headers,
		)
		callback_data = self._safe_json(callback_response)

		if callback_response.status_code != 200:
			return None, f'AgentRouter OAuth 回调失败（HTTP {callback_response.status_code}）'

		if not (callback_data or {}).get('success'):
			message = str((callback_data or {}).get('message') or '未知错误')
			return None, f'AgentRouter 登录失败 - {message}'

		user_data = (callback_data or {}).get('data') or {}
		logger.debug(
			message=f'GitHub OAuth 登录成功（用户 ID {user_data.get("id")}）',
			tag='AgentRouter',
			account_name=account_name,
		)
		return user_data, None

	async def _agentrouter_login_password(
		self,
		client: httpx.AsyncClient,
		account_info: dict[str, Any],
		account_name: str,
	) -> tuple[dict[str, Any] | None, str | None]:
		"""使用用户名/密码登录触发签到"""
		username = str(account_info.get('username') or account_info.get('email') or '').strip()
		password = str(account_info.get('password') or '')

		if not username or not password:
			return None, '缺少 username/password 配置'

		headers = self._agentrouter_headers()
		headers.update({
			'Content-Type': 'application/json',
			'X-Requested-With': 'XMLHttpRequest',
		})  # fmt: skip

		response = await client.post(
			self.Config.AgentRouter.LOGIN,
			json={'username': username, 'password': password},
			headers=headers,
		)
		data = self._safe_json(response)

		if response.status_code == 429:
			return None, '登录请求被限流（HTTP 429），请稍后重试'

		if response.status_code != 200:
			return None, f'登录失败（HTTP {response.status_code}）'

		if not (data or {}).get('success'):
			message = str((data or {}).get('message') or '未知错误')
			return None, f'登录失败 - {message}'

		user_data = (data or {}).get('data') or {}
		logger.debug(
			message=f'密码登录成功（用户 ID {user_data.get("id")}）',
			tag='AgentRouter',
			account_name=account_name,
		)
		return user_data, None

	async def _get_agentrouter_github_client_id(self, client: httpx.AsyncClient) -> str | None:
		"""从 /api/status 获取 GitHub OAuth client_id"""
		if self._agentrouter_github_client_id:
			return self._agentrouter_github_client_id

		try:
			response = await client.get(
				self.Config.AgentRouter.STATUS,
				headers=self._agentrouter_headers(),
			)
			data = self._safe_json(response) or {}
			client_id = str((data.get('data') or {}).get('github_client_id') or '')
		except Exception:
			client_id = ''

		if not client_id:
			client_id = self.Config.AgentRouter.GITHUB_FALLBACK_CLIENT_ID

		self._agentrouter_github_client_id = client_id
		return client_id

	async def _agentrouter_get_user_info(
		self,
		client: httpx.AsyncClient,
		headers: dict[str, str],
		privacy_handler: PrivacyHandler,
		account_name: str,
	) -> dict[str, Any]:
		"""获取 AgentRouter 用户余额"""
		try:
			response = await client.get(
				self.Config.AgentRouter.USER_INFO,
				headers=headers,
				timeout=30,
			)

			if response.status_code != 200:
				return {
					'success': False,
					'error': f'获取用户信息失败：HTTP {response.status_code}',
				}

			data = self._safe_json(response)
			if not data:
				return {
					'success': False,
					'error': '获取用户信息失败：无效的 JSON 响应',
				}

			if not data.get('success'):
				return {
					'success': False,
					'error': data.get('message', '获取用户信息失败：API 错误'),
				}

			user_data = data.get('data') or {}
			quota = round(user_data.get('quota', 0) / self.Config.AgentRouter.QUOTA_PER_UNIT, 2)
			used_quota = round(user_data.get('used_quota', 0) / self.Config.AgentRouter.QUOTA_PER_UNIT, 2)
			return {
				'success': True,
				'quota': quota,
				'used_quota': used_quota,
				'api_user': str(user_data.get('id') or headers.get('new-api-user') or ''),
				'display': privacy_handler.get_safe_balance_display(quota=quota, used=used_quota),
			}

		except httpx.TimeoutException:
			return {
				'success': False,
				'error': '获取用户信息失败：请求超时',
			}

		except httpx.RequestError:
			return {
				'success': False,
				'error': '获取用户信息失败：网络错误',
			}

		except Exception as e:
			return {
				'success': False,
				'error': f'获取用户信息失败：{str(e)[:50]}...',
			}

	async def _agentrouter_has_checked_in_today(
		self,
		client: httpx.AsyncClient,
		headers: dict[str, str],
		account_name: str,
	) -> bool | None:
		"""
		查询签到日志，判断今天是否已签到

		Returns:
		    True/False：日志接口正常；None：日志接口不可用
		"""
		try:
			response = await client.get(
				self.Config.AgentRouter.CHECKIN_LOG,
				params={
					'type': self.Config.AgentRouter.CHECKIN_LOG_TYPE,
					'p': 1,
					'page_size': 10,
				},
				headers=headers,
				timeout=30,
			)

			if response.status_code != 200:
				logger.debug(
					message=f'签到日志接口返回 HTTP {response.status_code}',
					tag='AgentRouter',
					account_name=account_name,
				)
				return None

			data = self._safe_json(response)
			if not data or not data.get('success'):
				return None

			items = (data.get('data') or {}).get('items') or []
			timezone = ZoneInfo(self.Config.Time.AGENTROUTER_TIMEZONE)
			today = datetime.now(timezone).strftime('%Y-%m-%d')

			for item in items:
				created_at = item.get('created_at') or 0
				try:
					log_date = datetime.fromtimestamp(int(created_at), timezone).strftime('%Y-%m-%d')
				except (TypeError, ValueError, OSError):
					continue

				if log_date == today:
					return True

			return False

		except Exception:
			return None

	@staticmethod
	def _resolve_agentrouter_auth(account_info: dict[str, Any]) -> str:
		"""推断 AgentRouter 登录方式"""
		auth = str(account_info.get('auth') or '').strip().lower()
		if auth in (
			CheckinService.Config.Auth.GITHUB,
			CheckinService.Config.Auth.PASSWORD,
			CheckinService.Config.Auth.SESSION,
		):
			return auth

		if account_info.get('github_session'):
			return CheckinService.Config.Auth.GITHUB

		if account_info.get('username') and account_info.get('password'):
			return CheckinService.Config.Auth.PASSWORD

		return CheckinService.Config.Auth.SESSION

	@staticmethod
	def _agentrouter_headers(api_user: str = '') -> dict[str, str]:
		"""AgentRouter 通用请求头"""
		headers = {
			'User-Agent': ' '.join(CheckinService.Config.Browser.USER_AGENT_PARTS),
			'Accept': 'application/json, text/plain, */*',
			'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
			'Referer': f'{CheckinService.Config.AgentRouter.BASE}/console',
			'Origin': CheckinService.Config.AgentRouter.BASE,
		}
		if api_user:
			headers['new-api-user'] = api_user
		return headers

	@staticmethod
	def _agentrouter_proxy() -> str | None:
		"""AgentRouter 专用代理地址（如 socks5h://127.0.0.1:11080），未配置返回 None"""
		proxy = os.getenv(CheckinService.Config.Env.AGENTROUTER_PROXY, '').strip()
		return proxy or None

	@staticmethod
	def _agentrouter_proxy_playwright() -> dict[str, str] | None:
		"""转换代理为 Playwright 可用格式（Chromium 的 socks5:// 即远端解析域名）"""
		proxy = CheckinService._agentrouter_proxy()
		if not proxy:
			return None
		return {'server': proxy.replace('socks5h://', 'socks5://', 1)}

	@staticmethod
	def _safe_json(response) -> dict[str, Any] | None:
		"""安全解析 JSON 响应"""
		try:
			data = response.json()
			return data if isinstance(data, dict) else None
		except (json.JSONDecodeError, ValueError):
			return None

	@staticmethod
	def _extract_oauth_code(location: str) -> str | None:
		"""从 OAuth 回调地址中提取 code"""
		if not location:
			return None

		query = urlparse(location).query
		codes = parse_qs(query).get('code') or []
		if not codes:
			return None

		code = codes[0].strip()
		return code or None

	async def _get_agentrouter_waf_cookies(self, account_name: str) -> dict[str, str] | None:
		"""
		使用 Playwright 获取 AgentRouter 的阿里云 WAF cookies

		GitHub Actions 等机房 IP 直连时会命中阿里云盾，必须让真实浏览器执行
		挑战脚本并拿到 acw_tc / acw_sc__v2 / cdn_sec_tc 等 cookie 后再请求 API。
		"""
		logger.processing('正在启动浏览器获取 AgentRouter WAF cookies...', account_name)

		browser = None
		context = None

		try:
			async with async_playwright() as p:
				# 有 DISPLAY（如 Actions 里的 xvfb-run）时使用有头浏览器，
				# 更容易通过阿里云 WAF 的 JS 挑战；本地 Windows 无 DISPLAY，保持无头。
				headless = not bool(os.getenv('DISPLAY'))
				if os.getenv('AGENTROUTER_HEADED') == 'true':
					headless = False

				logger.info(f'AgentRouter WAF 浏览器模式: {"headless" if headless else "headed"}', account_name)

				browser = await p.chromium.launch(
					headless=headless,
					args=self.Config.Browser.ARGS,
				)

				# 配置了专用代理时，WAF 浏览器也要走同一出口，保证 cookie 与后续 API 请求同源
				context_kwargs: dict[str, Any] = {}
				proxy_server = self._agentrouter_proxy_playwright()
				if proxy_server:
					logger.info('AgentRouter WAF 浏览器走专用代理', account_name)
					context_kwargs['proxy'] = proxy_server

				context = await browser.new_context(
					user_agent=' '.join(self.Config.Browser.USER_AGENT_PARTS),
					viewport={'width': 1920, 'height': 1080},
					**context_kwargs,
				)

				page = await context.new_page()
				# 直接打开会被 WAF 挑战的 API，让挑战脚本在真实页面里执行
				await page.goto(
					f'{self.Config.AgentRouter.OAUTH_STATE}?mode=login',
					wait_until='networkidle',
					timeout=60000,
				)

				try:
					await page.wait_for_function('document.readyState === "complete"', timeout=5000)
				except Exception:
					await page.wait_for_timeout(3000)

				waf_cookies: dict[str, str] = {}
				for _ in range(10):
					cookies = await context.cookies()
					waf_cookies = {
						cookie.get('name', ''): cookie.get('value', '')
						for cookie in cookies
						if cookie.get('name') in self.Config.WAF.COOKIE_NAMES and cookie.get('value')
					}
					if 'acw_tc' in waf_cookies and 'acw_sc__v2' in waf_cookies:
						break
					await page.wait_for_timeout(1000)

				logger.info(
					f'获得 {len(waf_cookies)} 个 AgentRouter WAF cookies: {sorted(waf_cookies)}',
					account_name,
				)

				return waf_cookies or None

		except Exception as e:
			logger.error(
				message=f'获取 AgentRouter WAF cookies 时发生错误：{e}',
				account_name=account_name,
				exc_info=True,
			)
			return None

		finally:
			if context:
				try:
					await context.close()
				except Exception:
					pass
			if browser:
				try:
					await browser.close()
				except Exception:
					pass

	async def _get_waf_cookies_with_playwright(self, account_name: str) -> dict[str, str] | None:
		"""
		使用 Playwright 获取 AnyRouter WAF cookies（无痕模式）

		Args:
		    account_name: 账号名称（用于日志）

		Returns:
		    dict[str, str] | None: WAF cookies 字典，失败返回 None
		"""
		logger.processing('正在启动浏览器获取 WAF cookies...', account_name)

		browser = None
		context = None

		try:
			async with async_playwright() as p:
				# 检测是否在 CI 环境中运行
				is_ci = any(
					os.getenv(env) == 'true'
					for env in (self.Config.Env.CI, self.Config.Env.GITHUB_ACTIONS)
				)  # fmt: skip

				# 使用标准无痕模式，避免临时目录的潜在问题
				# CI 环境使用 headless 模式，本地开发可以看到浏览器界面
				browser = await p.chromium.launch(
					headless=is_ci,
					args=self.Config.Browser.ARGS,
				)

				context = await browser.new_context(
					user_agent=' '.join(self.Config.Browser.USER_AGENT_PARTS),
					viewport={'width': 1920, 'height': 1080},
				)

				page = await context.new_page()

				logger.processing('步骤 1: 访问登录页面获取初始 cookies...', account_name)

				await page.goto(self.Config.URLs.LOGIN, wait_until='networkidle')

				try:
					await page.wait_for_function('document.readyState === "complete"', timeout=5000)
				except Exception:
					await page.wait_for_timeout(3000)

				cookies = await context.cookies()

				waf_cookies = {}
				for cookie in cookies:
					cookie_name = cookie.get('name')
					cookie_value = cookie.get('value')
					if cookie_name in self.Config.WAF.COOKIE_NAMES and cookie_value is not None:
						waf_cookies[cookie_name] = cookie_value

				logger.info(f'步骤 1 后获得 {len(waf_cookies)} 个 WAF cookies', account_name)

				missing_cookies = [c for c in self.Config.WAF.COOKIE_NAMES if c not in waf_cookies]

				if missing_cookies:
					logger.error(f'缺少 WAF cookies: {missing_cookies}', account_name)
					return None

				logger.success('成功获取所有 WAF cookies', account_name)

				return waf_cookies

		except Exception as e:
			logger.error(
				message=f'获取 WAF cookies 时发生错误：{e}',
				account_name=account_name,
				exc_info=True,
			)
			return None

		finally:
			# 确保资源被正确释放
			if context:
				try:
					await context.close()
				except Exception:
					pass
			if browser:
				try:
					await browser.close()
				except Exception:
					pass

	async def _get_user_info(
		self,
		client,
		headers: dict[str, str],
		privacy_handler: PrivacyHandler,
	) -> dict[str, Any]:
		"""
		获取 AnyRouter 用户信息

		Args:
		    client: httpx 客户端
		    headers: 请求头
		    privacy_handler: 隐私处理器

		Returns:
		    dict[str, Any]: 用户信息字典
		"""
		try:
			response = await client.get(
				url=self.Config.URLs.USER_INFO,
				headers=headers,
				timeout=30,
			)

			# HTTP 请求失败
			if response.status_code != 200:
				return {
					'success': False,
					'error': f'获取用户信息失败：HTTP {response.status_code}',
				}

			# JSON 解析失败
			try:
				data = response.json()
			except json.JSONDecodeError:
				return {
					'success': False,
					'error': '获取用户信息失败：无效的 JSON 响应',
				}

			# API 响应失败
			if not data.get('success'):
				return {
					'success': False,
					'error': data.get('message', '获取用户信息失败：API 错误'),
				}

			# 成功获取用户信息
			user_data = data.get('data', {})
			quota = round(user_data.get('quota', 0) / 500000, 2)
			used_quota = round(user_data.get('used_quota', 0) / 500000, 2)
			return {
				'success': True,
				'quota': quota,
				'used_quota': used_quota,
				'display': privacy_handler.get_safe_balance_display(quota=quota, used=used_quota),
			}

		except httpx.TimeoutException:
			return {
				'success': False,
				'error': '获取用户信息失败：请求超时',
			}

		except httpx.RequestError:
			return {
				'success': False,
				'error': '获取用户信息失败：网络错误',
			}

		except Exception as e:
			return {
				'success': False,
				'error': f'获取用户信息失败：{str(e)[:50]}...',
			}

	@staticmethod
	def _parse_cookies(cookies_data) -> dict[str, str]:
		"""
		解析 cookies 数据

		Args:
		    cookies_data: cookies 数据（字符串或字典格式）

		Returns:
		    dict[str, str]: cookies 字典
		"""
		# 已经是字典格式
		if isinstance(cookies_data, dict):
			return cookies_data

		# 不是字符串格式
		if not isinstance(cookies_data, str):
			return {}

		# 解析字符串格式的 cookies
		cookies_dict = {}
		for cookie in cookies_data.split(';'):
			# cookie 格式不正确
			if '=' not in cookie:
				continue

			key, value = cookie.strip().split('=', 1)
			cookies_dict[key] = value

		return cookies_dict
