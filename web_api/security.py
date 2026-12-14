"""ASGI 本机边界与有上限的 JSON 读取，先检查权限再解析请求体。"""
import asyncio
from http.cookies import SimpleCookie
import json
import secrets

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

SECURITY_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'Cross-Origin-Resource-Policy': 'same-origin',
    'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self' ws://127.0.0.1:*; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}
MUTATIONS = {'POST', 'PATCH', 'DELETE'}


async def discard_small_rejected_body(scope, headers, receive):
    """有限地丢弃小正文，避免 Windows 的未读请求数据吞掉错误响应。"""
    if scope.get('state', {}).get('_finops_body_consumed'):
        return
    try:
        declared = int(headers.get('content-length', '-1'))
    except ValueError:
        return
    maximum = 2 * 1024 * 1024
    chunked = headers.get('transfer-encoding', '').lower().strip() == 'chunked'
    if not (0 < declared <= maximum or (declared == -1 and chunked)):
        return
    count = 0
    try:
        async with asyncio.timeout(.25):
            while count <= maximum:
                event = await receive()
                if event['type'] != 'http.request':
                    break
                count += len(event.get('body', b''))
                if not event.get('more_body', False):
                    break
    except (TimeoutError, OSError):
        pass


class LocalOnlyMiddleware:
    def __init__(self, app, service):
        self.app, self.service = app, service

    def rejection(self, scope, headers):
        service = self.service
        if scope['method'] == 'OPTIONS':
            return 403, '不允许跨站请求'
        if headers.get('host', '').lower() not in {f'127.0.0.1:{service.port}', f'localhost:{service.port}'}:
            return 403, '仅允许本机地址访问'
        if (not scope.get('client') or scope['client'][0] != '127.0.0.1'
                or headers.get('sec-fetch-site', '').lower() == 'cross-site'):
            return 403, '不允许跨站请求'
        origin = headers.get('origin')
        if origin is not None and origin not in {f'http://127.0.0.1:{service.port}', f'http://localhost:{service.port}'}:
            return 403, '请求来源无效'
        path = scope['path']
        authenticated = path.startswith('/api/') or path == '/docs'
        if authenticated or scope['method'] in MUTATIONS:
            cookie = SimpleCookie()
            try:
                cookie.load(headers.get('cookie', ''))
                value = cookie.get(service.session_cookie_name)
                authorized = value is not None and secrets.compare_digest(value.value, service._cookie)
            except (ValueError, TypeError):
                authorized = False
            if not authorized:
                return 403, service.session_required_message
        if scope['method'] in MUTATIONS and headers.get('x-finops-request') != '1':
            return 403, '请求标记缺失'
        return None

    async def read_json(self, scope, headers, receive):
        service = self.service
        if headers.get('transfer-encoding'):
            raise ValueError('不支持分块请求正文')
        if headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
            raise ValueError('请发送 JSON 请求')
        try:
            size = int(headers.get('content-length', '-1'))
        except ValueError:
            raise ValueError('请求长度无效') from None
        maximum = service.MAX_JSON_BYTES
        if size < 0 or size > maximum:
            raise OverflowError()
        chunks, count = [], 0
        async with asyncio.timeout(20):
            while True:
                event = await receive()
                if event['type'] == 'http.disconnect':
                    raise ValueError('请求正文不完整')
                part = event.get('body', b'')
                count += len(part)
                if count > maximum:
                    raise OverflowError()
                if count > size:
                    raise ValueError('请求长度无效')
                chunks.append(part)
                if not event.get('more_body', False):
                    scope.setdefault('state', {})['_finops_body_consumed'] = True
                    break
        if count != size:
            raise ValueError('请求正文不完整')
        body = b''.join(chunks)
        try:
            data = json.loads(body.decode('utf-8'))
        except (ValueError, UnicodeError):
            raise ValueError('JSON 请求格式无效') from None
        if not isinstance(data, dict):
            raise ValueError('JSON 请求必须是对象')
        return body

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        async def secure_send(event):
            if event['type'] == 'http.response.start':
                headers = MutableHeaders(scope=event)
                for key, value in SECURITY_HEADERS.items():
                    headers[key] = value
            await send(event)

        async def reject(status, message):
            response = JSONResponse({'error': message}, status_code=status)
            await response(scope, receive, secure_send)

        headers = Headers(scope=scope)
        rejected = self.rejection(scope, headers)
        if rejected:
            await discard_small_rejected_body(scope, headers, receive)
            return await reject(*rejected)
        if scope['method'] in MUTATIONS:
            try:
                body = await self.read_json(scope, headers, receive)
            except OverflowError:
                await discard_small_rejected_body(scope, headers, receive)
                return await reject(413, '请求内容超过允许大小')
            except (ValueError, TimeoutError) as error:
                await discard_small_rejected_body(scope, headers, receive)
                return await reject(400, str(error) or '请求正文读取超时')
            delivered = False

            async def replay_body():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {'type': 'http.request', 'body': body, 'more_body': False}
                return await receive()

            return await self.app(scope, replay_body, secure_send)
        return await self.app(scope, receive, secure_send)
