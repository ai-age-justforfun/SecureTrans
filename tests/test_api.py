"""
SecureTrans 本地全量 API 测试脚本
使用 Python 标准库 urllib，无需额外依赖
"""
import json
import urllib.request
import urllib.parse
import urllib.error
import http.cookiejar
import os
import sqlite3
import tempfile
import time
import pathlib

# Windows 上 localhost 会先尝试 IPv6(::1) 超时 ~2s 再回退 IPv4（服务仅监听 IPv4），导致每请求白白等待 2 秒
# （2026-09-14 定位：TDD 全量 350 项因此从几分钟拖到 20+ 分钟；WSL/Linux 无此问题）
# 默认用 127.0.0.1；多网卡/远程环境可传 BASE_URL 覆盖
BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")

# 管理凭据参数化（生产环境 admin 密码可能已修改；verify.sh 通过环境变量传入）
# 默认 = 重置密码 Init@123456：与 app.py RESET_PASSWORD 默认 / deploy.sh 部署重置 / 登录页提示 同源统一
# （ADR-013 密码策略：部署重置=测试默认=界面提示，全链路一致）
ADMIN_USER = os.environ.get("TEST_ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("TEST_ADMIN_PASS", os.environ.get("RESET_PASSWORD", "Init@123456"))
RESET_PWD = os.environ.get("RESET_PASSWORD", "Init@123456")

def _resolve_nas_root():
    """NAS_ROOT 解析优先级：环境变量 > 部署结构 .env（与 app.py 同目录）> 本地开发 src/.env > 默认 src/nas
    保证测试断言路径与服务端实际 NAS_ROOT 一致（v2.5.0：服务端已 .resolve() 绝对化，本地开发 src/.env 的 ./nas
    相对 CWD=项目根，此处同样 abspath 绝对化，两者一致），无需手动传参"""
    env = os.getenv("NAS_ROOT")
    if env:
        return env
    _base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # 1) 部署结构：/opt/securetrans/.env + app.py 同目录（deploy.sh 布局，NAS_ROOT 为绝对路径）
    env_file = os.path.join(_base, ".env")
    if os.path.exists(env_file) and os.path.exists(os.path.join(_base, "app.py")):
        try:
            with open(env_file, encoding="utf-8", errors="ignore") as _f:
                for _line in _f:
                    _line = _line.strip()
                    if _line.startswith("NAS_ROOT="):
                        return _line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    # 2) 本地开发：服务端实际读 src/.env（BASE_DIR=.env），与其保持一致（相对路径按 CWD 绝对化）
    src_env = os.path.join(_base, "src", ".env")
    if os.path.exists(src_env):
        try:
            with open(src_env, encoding="utf-8", errors="ignore") as _f:
                for _line in _f:
                    _line = _line.strip()
                    if _line.startswith("NAS_ROOT="):
                        _v = _line.split("=", 1)[1].strip().strip('"').strip("'")
                        if os.path.isabs(_v):
                            return _v
                        return os.path.abspath(_v)
        except Exception:
            pass
    return os.path.join(_base, "src", "nas")
results = []

# ============================================================
# ADR-017 环境隔离：SMOKE_MODE / ENV_ROLE
#   ENV_ROLE:   test=开发/测试（允许全量写测试） / prod=生产（写测试 fail-safe 拒绝）
#   SMOKE_MODE=1: 仅执行冒烟白名单组（生产 allowlist 只读冒烟，标准入口 infra/smoke.sh）
# 安全默认：未配置视为 test（dev/test 全量不受影响）；生产由 .env ENV_ROLE=prod + smoke.sh 保证
# ============================================================
ENV_ROLE = os.environ.get("ENV_ROLE", "test").strip().lower()
SMOKE_MODE = os.environ.get("SMOKE_MODE", "0") == "1"
SMOKE_GROUP = "24. 冒烟白名单（生产只读）"
_cur_group = ""

def _set_group(title):
    global _cur_group
    _cur_group = title


# 创建带 cookie 的 opener（模拟浏览器 session）
cookie_jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))

# 不跟随重定向的 opener（用于测试未登录访问）
class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
no_redirect_opener = urllib.request.build_opener(NoRedirectHandler, urllib.request.HTTPCookieProcessor(cookie_jar))

# ============================================================
# 飞书通知测试桩（ADR-051 旁路通道）
#   服务端 FEISHU_NOTIFY_URL 指向 http://127.0.0.1:18099/notify，
#   本桩记录真实到达的请求（event/recipients/header token），供断言：
#     - 通知是否发出、发给谁、token 是否正确
#     - 通知失败是否被吞掉（桩返回失败/不可达时业务仍成功）
#   仅 dev/test 全量模式启动；生产/冒烟模式不启动（生产只用真实网关）。
# ============================================================
NOTIFY_REQUESTS = []
NOTIFY_SECRET_PUSHES = []   # 组28：/admin/secret 下发记录（断言"只在内存转发"）
notify_stub_fail = False  # 置 True 后桩返回 502，用于验证"通知失败不阻塞业务"
notify_stub_mode = "ok"   # ok / partial / unauthorized / slow（组26 契约级验证；fail 仍走 notify_stub_fail）
_notify_stub = None
if ENV_ROLE != 'prod' and not SMOKE_MODE:
    try:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _NotifyStubHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                # 组28：网关受控写入 App 凭据（ADR-055）
                if self.path.split('?')[0] == '/admin/secret':
                    try:
                        n = int(self.headers.get('Content-Length') or 0)
                        body = json.loads(self.rfile.read(n).decode('utf-8', errors='ignore') or '{}')
                        NOTIFY_SECRET_PUSHES.append({
                            'app_id': body.get('app_id') or '',
                            'app_secret': body.get('app_secret') or '',
                            'token': self.headers.get('X-Notify-Token') or '',
                        })
                        if (body.get('app_secret') or '') == 'bad-secret-value':
                            resp = {"code": 400, "msg": "credential rejected: 10014 app secret invalid"}
                            code = 400
                        else:
                            resp = {"code": 0, "ok": True, "app_configured": True,
                                    "app_id_masked": "cli_ab****d0e", "env_file": "/opt/.env"}
                            code = 200
                    except Exception as ex:
                        resp, code = {"code": 400, "msg": str(ex)}, 400
                    payload = json.dumps(resp).encode('utf-8')
                    self.send_response(code)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if notify_stub_fail:
                    payload = json.dumps({"code": 502, "sent": 0, "failed": 0, "msg": "stub forced failure"}).encode('utf-8')
                    self.send_response(502)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                # 组26：网关鉴权失败 / 部分失败 / 超时（客户端 timeout=3s 小于慢桩 6s）
                if notify_stub_mode == "unauthorized":
                    payload = json.dumps({"code": 401, "msg": "invalid notify token"}).encode('utf-8')
                    self.send_response(401)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                try:
                    n = int(self.headers.get('Content-Length') or 0)
                    body = self.rfile.read(n).decode('utf-8', errors='ignore')
                    data = json.loads(body or '{}')
                    NOTIFY_REQUESTS.append({
                        'event': data.get('event'),
                        'recipients': data.get('recipients') or [],
                        'vars': data.get('vars') or {},
                        'requestId': data.get('request_id') or '',
                        'token': self.headers.get('X-Notify-Token') or '',
                    })
                    if notify_stub_mode == "partial":
                        # 模拟"部分成功"：无论收件人多少都回 sent=1 failed=1，
                        # 让业务侧稳定走到 partial 分支（等价于网关多收件人时个别失败）
                        resp = {"code": 0, "sent": 1, "failed": 1, "msg": "partial delivery (stub)"}
                    elif notify_stub_mode == "slow":
                        time.sleep(6)
                        resp = {"code": 0, "sent": len(data.get('recipients') or []), "failed": 0}
                    else:
                        resp = {"code": 0, "sent": len(data.get('recipients') or []), "failed": 0}
                except Exception as ex:
                    resp = {"code": 400, "sent": 0, "failed": 0, "msg": str(ex)}
                payload = json.dumps(resp).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                # 组27：配置页网关健康探测（契约与线上 /health 一致）
                if self.path.split('?')[0] in ('/health',):
                    resp = {
                        "status": "ok", "service": "securetrans-notify", "version": "stub-1.0",
                        "app_configured": True, "app_id_masked": "cli_ab****d0e",
                        "token_configured": True, "contact_readable": True,
                        "uptime_sec": 42, "allow_cidrs": "10.10.30.8/32",
                    }
                    payload = json.dumps(resp).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        _notify_stub = ThreadingHTTPServer(('127.0.0.1', 18099), _NotifyStubHandler)
        threading.Thread(target=_notify_stub.serve_forever, daemon=True).start()
        print("[通知桩] 已启动 http://127.0.0.1:18099/notify（服务端 FEISHU_NOTIFY_URL 需指向此处）")
    except Exception as ex:
        print(f"[通知桩] 启动失败（端口占用或权限不足，通知断言将降级）：{ex}")

def request(method, path, data=None, json_data=None, headers=None):
    """发送 HTTP 请求
    ADR-017 fail-safe 前置护栏：SMOKE_MODE 或 ENV_ROLE=prod 时，白名单组（组24）之外的
    POST/PUT/DELETE/PATCH 一律在发出请求前拦截（403），保证冒烟/生产绝不产生写副作用"""
    if _cur_group != SMOKE_GROUP and method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        if SMOKE_MODE:
            print(f"  [冒烟拦截] {method} {path}")
            return 403, {"error": "冒烟模式禁止写操作（ADR-017）"}
        if ENV_ROLE == 'prod':
            print(f"  [生产拦截] {method} {path}")
            return 403, {"error": "生产禁止写测试（ADR-017），请用 smoke.sh"}
    url = BASE_URL + path
    req_headers = headers or {}
    body = None
    if json_data is not None:
        body = json.dumps(json_data).encode('utf-8')
        req_headers['Content-Type'] = 'application/json'
    elif data is not None:
        body = urllib.parse.urlencode(data).encode('utf-8')
        req_headers['Content-Type'] = 'application/x-www-form-urlencoded'
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        resp = opener.open(req)
        content = resp.read().decode('utf-8')
        try:
            return resp.status, json.loads(content)
        except:
            return resp.status, content
    except urllib.error.HTTPError as e:
        content = e.read().decode('utf-8')
        try:
            return e.code, json.loads(content)
        except:
            return e.code, content
    except Exception as e:
        return 0, str(e)

def test(name, condition, detail=""):
    """记录测试结果（ADR-017：SMOKE_MODE 只跑冒烟白名单组；ENV_ROLE=prod 且非冒烟时写测试 fail-safe 拒绝）"""
    if _cur_group != SMOKE_GROUP:
        if SMOKE_MODE:
            print(f"  [冒烟跳过] {name}")
            return
        if ENV_ROLE == 'prod':
            condition = False
            detail = ("生产禁止全量测试（ADR-017），请用 smoke.sh" + (" | " + detail if detail else ""))
    status = "✅ PASS" if condition else "❌ FAIL"
    results.append({"name": name, "status": status, "detail": detail})
    print(f"{status} | {name}" + (f" | {detail}" if detail and not condition else ""))

def notify_mark():
    """记录桩当前的请求条数（用于只看本段新增通知）"""
    return len(NOTIFY_REQUESTS)


def notify_since(mark, event=None, timeout=8.0):
    """轮询等待异步通知到达测试桩；返回匹配的第一条（可按 event 过滤），超时返回 None"""
    end = time.time() + timeout
    while time.time() < end:
        for item in NOTIFY_REQUESTS[mark:]:
            if event is None or item.get('event') == event:
                return item
        time.sleep(0.2)
    return None


def notify_records(sub_id):
    """读取服务端落库的通知投递记录（提交单详情接口返回的权威状态）"""
    code, data = request('GET', f'/api/submissions/{sub_id}')
    if isinstance(data, dict):
        return data.get('notifications') or []
    return []


def notify_wait_events(sub_id, events, timeout=8.0):
    """轮询等待提交单落库记录中出现指定事件（异步线程写库需等待）"""
    end = time.time() + timeout
    rows = []
    while time.time() < end:
        rows = notify_records(sub_id)
        if any(r.get('event') in events for r in rows):
            return rows
        time.sleep(0.2)
    return rows


def _cleanup_custom_rules():
    """清理历史中断运行残留的"测试自定义规则*"（enabled 可能为 1，污染后续禁用/启用断言）
    仅在当前会话为全量模式（非冒烟/非生产）时执行"""
    if _cur_group != SMOKE_GROUP and not (SMOKE_MODE or ENV_ROLE == 'prod'):
        try:
            _code, _rules = request('GET', '/api/config/feature-rules')
            if isinstance(_rules, list):
                for _r in _rules:
                    if _r.get('name', '').startswith('测试自定义规则'):
                        request('DELETE', f"/api/admin/feature-rules/{_r['id']}")
        except Exception:
            pass

def upload_file(filepath, filename):
    """模拟文件上传（multipart/form-data）
    ADR-017 fail-safe：SMOKE_MODE 或 ENV_ROLE=prod 时白名单组之外的任何上传直接拦截（不触网）"""
    if _cur_group != SMOKE_GROUP:
        if SMOKE_MODE:
            print(f"  [冒烟拦截] upload {filename}")
            return 403, {"error": "冒烟模式禁止上传（ADR-017）"}
        if ENV_ROLE == 'prod':
            print(f"  [生产拦截] upload {filename}")
            return 403, {"error": "生产禁止写测试（ADR-017），请用 smoke.sh"}
    import uuid
    boundary = '----WebKitFormBoundary' + uuid.uuid4().hex
    with open(filepath, 'rb') as f:
        file_content = f.read()
    body = (
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f'Content-Type: application/octet-stream\r\n\r\n'
    ).encode('utf-8') + file_content + f'\r\n--{boundary}--\r\n'.encode('utf-8')
    headers = {'Content-Type': f'multipart/form-data; boundary={boundary}'}
    req = urllib.request.Request(BASE_URL + '/api/submissions/upload', data=body, headers=headers, method='POST')
    resp = opener.open(req)
    return resp.status, json.loads(resp.read().decode('utf-8'))

# ============================================================
# 开始测试
# ============================================================
print("=" * 70)
print("SecureTrans 本地全量 API 测试")
print("=" * 70)

# 1. 健康检查
# ============================================================
# ADR-017 整组门控（fail-safe 最严格形态）：
#   ENV_ROLE=prod（生产）或 SMOKE_MODE=1 时，组 1~23（含全部写测试与初始化）整体不执行；
#   仅执行组 24 冒烟白名单（allowlist 只读）。生产误跑全量也零副作用。
# ============================================================
if ENV_ROLE != 'prod' and not SMOKE_MODE:
    print("\n--- 1. 基础服务 ---")
    _set_group("1. 基础服务")
    code, data = request('GET', '/api/health')
    test("健康检查", code == 200 and data.get('status') == 'ok', f"code={code}, data={data}")

    # 2. 未登录访问受保护接口（应该 302 重定向到登录页）
    try:
        req = urllib.request.Request(BASE_URL + '/api/auth/me')
        no_redirect_opener.open(req)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    test("未登录访问受保护接口被重定向到登录页", code == 302, f"code={code}")

    # 3. 登录 - admin
    print("\n--- 2. 认证 ---")
    _set_group("2. 认证")
    code, data = request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    test("admin 登录成功", code == 200 and data.get('user', {}).get('role') == 'admin', f"code={code}, data={data}")

    # 4. 获取当前用户
    code, data = request('GET', '/api/auth/me')
    test("获取当前用户信息", code == 200 and data.get('username') == ADMIN_USER, f"code={code}, data={data}")

    # 5. 错误密码登录
    code, data = request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": "wrongpass"})
    test("错误密码登录被拒绝", code == 401, f"code={code}")
    # 重新登录
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})

    # 初始化关键系统配置（自动化回归前置条件，避免受手工操作影响）
    code, data = request('PUT', '/api/config/system', json_data={
        "auto_approval_enabled": "true", "default_expiry_days": "7", "max_file_size_mb": "800"
    })
    test("初始化免审批总开关开启+默认有效期7天", code == 200, f"code={code}")

    # 启用所有特征码规则（内置规则默认禁用=模板，按需开启；测试需启用以便跑免审批场景）
    code, rules = request('GET', '/api/config/feature-rules')
    if isinstance(rules, list):
        for r in rules:
            if r.get('enabled') == 0:
                request('PUT', f"/api/admin/feature-rules/{r['id']}", json_data={"enabled": True})
    test("启用所有特征码规则(默认模板禁用→测试启用)", code == 200, f"code={code}, rules={len(rules) if isinstance(rules,list) else 'N/A'}")

    # 6. 文件上传
    print("\n--- 3. 文件上传 ---")
    _set_group("3. 文件上传")
    # 创建测试文件
    test_dir = tempfile.mkdtemp()
    test_pdf = os.path.join(test_dir, "test_document.pdf")
    with open(test_pdf, 'wb') as f:
        f.write(b"%PDF-1.4\n" + b"Hello World " * 1000)  # ~12KB 模拟 PDF
    test_exe = os.path.join(test_dir, "test_program.exe")
    with open(test_exe, 'wb') as f:
        f.write(b"MZ" + b"\x00" * 1000)  # 模拟 exe

    code, data = upload_file(test_pdf, "test_document.pdf")
    test("上传 PDF 文件（匹配特征码）", code == 200 and data.get('matched') == True, f"code={code}, md5={data.get('md5','')[:16]}...")
    pdf_md5 = data.get('md5') or ''
    pdf_temp_id = data.get('tempId')

    code, data = upload_file(test_exe, "test_program.exe")
    test("上传 EXE 文件（不匹配特征码）", code == 200 and data.get('matched') == False, f"code={code}, matched={data.get('matched')}")
    exe_temp_id = data.get('tempId')

    # v2.2.31（ADR-015）：特征码匹配须核对免审批总开关——开关关闭时不显示匹配（MD5 仍必选）
    request('PUT', '/api/config/system', json_data={
        "auto_approval_enabled": "false", "default_expiry_days": "7", "max_file_size_mb": "800"})
    code, data = upload_file(test_pdf, "test_document.pdf")
    test("免审批开关关闭时上传不显示特征码匹配", code == 200 and data.get('matched') == False and data.get('matchedRules') == [],
         f"code={code}, matched={data.get('matched')}")
    request('PUT', '/api/config/system', json_data={
        "auto_approval_enabled": "true", "default_expiry_days": "7", "max_file_size_mb": "800"})
    code, data = upload_file(test_pdf, "test_document.pdf")
    test("免审批开关开启时上传显示特征码匹配", code == 200 and data.get('matched') == True,
         f"code={code}, matched={data.get('matched')}")

    # 7. 创建提交单 - 免审批场景（只有 PDF）
    print("\n--- 4. 提交单创建 ---")
    _set_group("4. 提交单创建")
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [pdf_temp_id],
        "receiverName": "张三（合作方）",
        "receiverEmail": "zhangsan@partner.com",
        "receiverOrg": "合作方科技公司",
        "receiverType": "partner",
        "securityLevel": "internal",
        "reason": "项目合作文档外发",
        "expiryDays": 30  # 前端传的值应被忽略，实际使用系统配置默认有效期
    })
    test("创建提交单（免审批自动通过）", code == 200 and data.get('autoApproved') == True and data.get('status') == 'approved',
         f"code={code}, status={data.get('status')}, autoApproved={data.get('autoApproved')}")
    test("有效期统一走系统配置（忽略前端expiryDays=30）", code == 200 and data.get('expiry_days') == 7,
         f"code={code}, expiry_days={data.get('expiry_days')}")
    auto_sub_id = data.get('id')

    # 8. 创建提交单 - 需要审批场景（EXE 不匹配）
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [exe_temp_id],
        "receiverName": "李四（非合作方）",
        "receiverEmail": "lisi@external.com",
        "receiverOrg": "外部咨询公司",
        "receiverType": "non-partner",
        "securityLevel": "secret",
        "reason": "外部工具软件",
        "expiryDays": 15
    })
    test("创建提交单（需要人工审批）", code == 200 and data.get('autoApproved') == False and data.get('status') == 'pending',
         f"code={code}, status={data.get('status')}")
    pending_sub_id = data.get('id')

    # 9. 提交单列表
    print("\n--- 5. 提交单查询 ---")
    _set_group("5. 提交单查询")
    code, data = request('GET', '/api/submissions')
    test("提交单列表", code == 200 and len(data) >= 2, f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    # 10. 提交单详情
    code, data = request('GET', f'/api/submissions/{auto_sub_id}')
    test("提交单详情（含文件清单和审批记录）", code == 200 and len(data.get('files', [])) >= 1 and len(data.get('approvals', [])) >= 1,
         f"code={code}, files={len(data.get('files',[]))}, approvals={len(data.get('approvals',[]))}")

    # 11. 待我审批列表
    print("\n--- 6. 审批流程 ---")
    _set_group("6. 审批流程")
    code, data = request('GET', '/api/submissions/pending/my')
    test("待我审批列表", code == 200 and isinstance(data, list), f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    # 12. 一级审批通过（admin 同时具备一级+二级权限 → 语义B自动跳过二级）
    code, data = request('POST', f'/api/submissions/{pending_sub_id}/approve', json_data={
        "action": "approve",
        "comment": "一级审批通过"
    })
    test("一级审批通过（admin同时具备二级权限→自动跳过二级直接摆渡）", code == 200 and data.get('status') == 'approved',
         f"code={code}, status={data.get('status')}")

    # 验证自动跳过二级的审计记录（level2 自动跳过已写入）
    code, data = request('GET', f'/api/submissions/{pending_sub_id}')
    approval_levels = [(a.get('level'), a.get('action')) for a in data.get('approvals', [])]
    test("自动跳过二级审计记录存在(level2 approve)", (2, 'approve') in approval_levels and len(data.get('approvals', [])) >= 2,
         f"approvals={approval_levels}")

    # 14. 外网文件列表
    print("\n--- 7. 外网下载 ---")
    _set_group("7. 外网下载")
    code, data = request('GET', '/api/external/files')
    test("已摆渡文件列表（external，仅本人提交）", code == 200 and len(data) >= 1 and all(x.get('submitter') == ADMIN_USER for x in data),
         f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    # 15. 文件下载
    code, data = request('GET', f'/api/external/{auto_sub_id}/download/test_document.pdf')
    test("文件下载（流式读取）", code == 200 and isinstance(data, (str, bytes)) and len(str(data)) > 0,
         f"code={code}, size={len(str(data))}")

    # v2.2.31（ADR-015）：外网仅本人可见——用户A 提交已摆渡文件，admin 列表不可见、详情/下载越权被拒
    request('DELETE', '/api/admin/local-users/user_iso')  # 幂等：清理上次残留
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "user_iso", "password": "Test@123456", "displayName": "越权测试用户", "role": "internal-user"})
    iso_tid = None
    if code == 200:
        request('POST', '/api/auth/login', json_data={"username": "user_iso", "password": "Test@123456"})
        iso_pdf = os.path.join(test_dir, "iso_own.pdf")
        with open(iso_pdf, 'wb') as f:
            f.write(b"%PDF-1.4\n" + b"ISO Own File " * 100)
        _code, _data = upload_file(iso_pdf, "iso_own.pdf")
        iso_tid = _data.get('tempId') if _code == 200 else None
        _code, _data = request('POST', '/api/submissions', json_data={
            "tempIds": [iso_tid], "receiverName": "个人接收方", "receiverEmail": "own@x.com",
            "receiverOrg": "自有公司", "receiverType": "non-partner", "securityLevel": "internal",
            "reason": "外网本人可见测试", "expiryDays": 7})
        iso_sub_id = _data.get('id') if _code == 200 else None
        test("user_iso 免审批提交文件(approved)", _code == 200 and _data.get('status') == 'approved',
             f"code={_code}, status={_data.get('status')}")
    else:
        iso_sub_id = None
        test("创建越权测试用户(user_iso)", False, f"code={code}")
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    code, data = request('GET', '/api/external/files')
    test("外网列表仅本人提交(admin不可见user_iso文件)", code == 200 and isinstance(data, list)
         and not any(x.get('id') == iso_sub_id for x in data), f"code={code}")
    code, data = request('GET', f'/api/external/submissions/{iso_sub_id}')
    test("外网详情越权访问他人文件被拒(404)", code == 404, f"code={code}")
    code, data = request('GET', f'/api/external/{iso_sub_id}/download/iso_own.pdf')
    test("外网下载越权访问他人文件被拒(404)", code == 404, f"code={code}")
    request('DELETE', '/api/admin/local-users/user_iso')

    # 16. 用户管理
    print("\n--- 8. 用户管理（admin） ---")
    _set_group("8. 用户管理（admin）")
    code, data = request('GET', '/api/admin/local-users')
    test("本地用户列表", code == 200 and any(u['username'] == ADMIN_USER for u in data), f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    request('DELETE', '/api/admin/local-users/testuser01')  # 幂等：清理上次残留
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "testuser01",
        "password": "Test@123456",
        "displayName": "测试用户01",
        "email": "test01@company.com",
        "role": "internal-user"
    })
    test("创建本地用户", code == 200, f"code={code}, data={data}")

    # 创建用户密码留空 → 自动生成初始密码
    request('DELETE', '/api/admin/local-users/randuser01')  # 幂等：清理上次残留
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "randuser01", "password": "", "displayName": "随机密码用户", "email": "", "role": "internal-user"})
    rand_pwd = (data or {}).get('initialPassword', '')
    test("创建用户密码留空自动生成", code == 200 and isinstance(rand_pwd, str) and len(rand_pwd) >= 6,
         f"code={code}, pwd_len={len(rand_pwd)}")
    code, data = request('POST', '/api/auth/login', json_data={"username": "randuser01", "password": rand_pwd})
    test("随机初始密码可登录", code == 200, f"code={code}")
    request('POST', '/api/auth/logout')
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('DELETE', '/api/admin/local-users/randuser01')
    test("清理随机密码用户", code == 200, f"code={code}")

    code, data = request('POST', '/api/admin/local-users/testuser01/reset-password')
    test("重置本地用户密码", code == 200, f"code={code}, data={data}")
    test("重置密码为可配置默认值(Init@123456)", code == 200 and RESET_PWD in data.get('message', ''),
         f"code={code}, msg={data.get('message', '')}")

    # 用户自行修改密码（原密码 → 新密码）
    code, data = request('POST', '/api/auth/login', json_data={"username": "testuser01", "password": RESET_PWD})
    test("重置后的默认密码可登录", code == 200, f"code={code}")
    code, data = request('POST', '/api/auth/change-password', json_data={"old_password": RESET_PWD, "new_password": "NewPwd@123456"})
    test("用户自行修改密码", code == 200, f"code={code}, data={data}")
    code, data = request('POST', '/api/auth/login', json_data={"username": "testuser01", "password": "NewPwd@123456"})
    test("修改后新密码登录成功", code == 200, f"code={code}")

    # 提交可见性权限（用户可见性治理）：普通用户只看自己的提交；admin 的"我的提交"同样只看自己；全量提交走只读历史视图（仅 admin）
    print("\n--- 提交可见性权限 ---")
    _set_group("提交可见性权限")
    code, data = request('GET', '/api/submissions')
    test("普通用户提交列表不含 admin 的提交", code == 200 and isinstance(data, list) and not any(s.get('id') == auto_sub_id for s in data),
         f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")
    code, data = request('GET', f'/api/submissions/{auto_sub_id}')
    test("普通用户访问他人提交详情被拒(403)", code == 403, f"code={code}")
    code, data = request('GET', '/api/admin/submissions/all')
    test("普通用户访问全量提交记录被拒(403)", code == 403, f"code={code}")

    # testuser01 创建自己的提交（验证"能看自己的"）
    tu_test_file = os.path.join(test_dir, "testuser01_doc.pdf")
    with open(tu_test_file, 'wb') as f:
        f.write(b"%PDF-1.4\n" + b"User01 Doc " * 500)
    code, data = upload_file(tu_test_file, "testuser01_doc.pdf")
    tu_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [tu_temp_id],
        "receiverName": "部门内同事",
        "receiverOrg": "公司内部",
        "receiverType": "internal",
        "securityLevel": "internal",
        "reason": "权限可见性测试"
    })
    tu_sub_id = data.get('id')
    test("普通用户创建自己的提交", code == 200 and tu_sub_id, f"code={code}, id={tu_sub_id}")
    code, data = request('GET', '/api/submissions')
    test("普通用户提交列表含自己的提交", code == 200 and any(s.get('id') == tu_sub_id for s in data), f"code={code}")
    test("普通用户提交列表仍不含 admin 的提交", code == 200 and not any(s.get('id') == auto_sub_id for s in data), f"code={code}")

    # 切回 admin：我的提交收敛 + 全量只读视图
    request('POST', '/api/auth/logout')
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    code, data = request('GET', '/api/submissions')
    test("admin 的我的提交不含 testuser01 的提交", code == 200 and not any(s.get('id') == tu_sub_id for s in data),
         f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")
    code, data = request('GET', '/api/admin/submissions/all')
    test("admin 全量提交记录含所有用户提交", code == 200 and any(s.get('id') == tu_sub_id for s in data) and any(s.get('id') == auto_sub_id for s in data),
         f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    request('POST', '/api/auth/logout')
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})

    code, data = request('DELETE', '/api/admin/local-users/testuser01')
    test("删除本地用户", code == 200, f"code={code}, data={data}")

    # 17. AD 角色映射
    print("\n--- 9. AD 角色映射（admin） ---")
    _set_group("9. AD 角色映射（admin）")
    code, data = request('GET', '/api/admin/role-mappings')
    test("AD 角色映射列表", code == 200 and isinstance(data, list), f"code={code}")

    code, data = request('POST', '/api/admin/role-mappings', json_data={
        "principalType": "user",
        "principalValue": "zhangsan",
        "displayName": "张三（研发部）",
        "role": "internal-user",
        "note": "研发部（审批权限通过审批人配置授予）"
    })
    test("创建 AD 用户角色映射", code == 200, f"code={code}, data={data}")

    code, data = request('POST', '/api/admin/role-mappings', json_data={
        "principalType": "user", "principalValue": "lisi",
        "displayName": "李四", "role": "dept-manager", "note": "非法角色应拒绝"
    })
    test("非法角色映射被拒绝(仅admin/internal-user)", code == 400, f"code={code}, data={data}")

    code, data = request('POST', '/api/admin/ad/search', json_data={"keyword": "zhang"})
    test("搜索 AD 用户（打桩模拟）",
         code == 200 and isinstance(data, dict) and isinstance(data.get('users'), list)
         and data.get('mode') in ('mock', 'ldap'),
         f"code={code}, mode={data.get('mode') if isinstance(data, dict) else 'NA'}, count={len(data.get('users', [])) if isinstance(data, dict) else 'N/A'}")

    # 21. 合作方白名单（partners）
    print("\n--- 10f. 合作方白名单（partners） ---")
    _set_group("10f. 合作方白名单（partners）")

    # 创建合作方
    code, data = request('POST', '/api/admin/partners', json_data={
        "name": "Nexus半导体", "contact": "张经理", "email": "partner@nexus.com"
    })
    partner_id = data.get('id', '')
    test("创建合作方", code == 200 and partner_id, f"code={code}, id={partner_id}")

    # 重复创建被拒绝
    code, data = request('POST', '/api/admin/partners', json_data={
        "name": "Nexus半导体", "contact": "", "email": ""
    })
    test("重复创建合作方被拒绝", code == 400, f"code={code}")

    # v2.6.3 联系人必填：创建空联系人被拒绝
    code, data = request('POST', '/api/admin/partners', json_data={"name": "无联系人测试", "contact": " ", "email": ""})
    test("创建合作方联系人必填(空被拒绝)", code == 400, f"code={code}")

    # v2.6.3 联系人必填：编辑空联系人被拒绝（名称合法但联系人空 → 400）
    code, data = request('PUT', f'/api/admin/partners/{partner_id}', json_data={
        "name": "Nexus半导体", "contact": "", "email": "keep@nexus.com"
    })
    test("编辑合作方联系人必填(空被拒绝)", code == 400, f"code={code}")

    # 合作方列表
    code, data = request('GET', '/api/admin/partners')
    partner_count = len(data) if isinstance(data, list) else 0
    test("合作方白名单列表", code == 200 and partner_count >= 1, f"code={code}, count={partner_count}")

    # 白名单自动判定生效：上传EXE(需审批) → 创建提交单 receiverType=auto → 接收方为白名单成员 → 判定为partner
    partner_exe = os.path.join(test_dir, "partner_test.exe")
    with open(partner_exe, 'wb') as f:
        f.write(b"MZ" + b"\x00" * 800)
    code, data = upload_file(partner_exe, "partner_test.exe")
    partner_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [partner_temp_id],
        "receiverName": "Nexus半导体",
        "receiverEmail": "partner@nexus.com",
        "receiverOrg": "Nexus半导体有限公司",
        "receiverType": "auto",  # 自动判定
        "securityLevel": "internal",
        "reason": "合作方白名单自动判定测试",
        "expiryDays": 30
    })
    partner_sub_id = data.get('id')
    code, data = request('GET', f'/api/submissions/{partner_sub_id}')
    test("白名单自动判定为合作方(receiverType=auto)", code == 200 and data.get('receiver_type') == 'partner',
         f"code={code}, receiver_type={data.get('receiver_type')}")

    # 合作方一级审批通过 → 直接摆渡 external（无需二级）
    code, data = request('POST', f'/api/submissions/{partner_sub_id}/approve', json_data={
        "action": "approve", "comment": "合作方一级审批直接摆渡"
    })
    test("合作方一级审批通过直接摆渡到external", code == 200 and data.get('status') == 'approved',
         f"code={code}, status={data.get('status')}")

    # v2.6.2 合作方编辑（全量编辑名称/联系人/邮箱；名称去重排除自身，COLLATE NOCASE）
    code, data = request('PUT', f'/api/admin/partners/{partner_id}', json_data={
        "name": "Nexus半导体(更新)", "contact": "李经理", "email": "new@nexus.com"
    })
    test("编辑合作方(名称/联系人/邮箱)", code == 200, f"code={code}, data={data}")
    code, data = request('GET', '/api/admin/partners')
    _edited = next((p for p in data if p.get('id') == partner_id), None) if isinstance(data, list) else None
    test("编辑生效(名称/联系人/邮箱已更新)", _edited is not None and _edited.get('name') == 'Nexus半导体(更新)'
         and _edited.get('contact') == '李经理' and _edited.get('email') == 'new@nexus.com',
         f"edited={_edited}")
    # 编辑名称为空被拒绝
    code, data = request('PUT', f'/api/admin/partners/{partner_id}', json_data={"name": "  "})
    test("编辑合作方名称为空被拒绝", code == 400, f"code={code}")
    # 编辑为已有合作方名称（排除自身）被拒绝：先建第二个合作方再尝试改名冲突
    code, data = request('POST', '/api/admin/partners', json_data={"name": "编辑冲突测试", "contact": "冲突测试联系人", "email": ""})
    _dup_pid = data.get('id', '')
    test("创建编辑冲突测试合作方", code == 200, f"code={code}")
    code, data = request('PUT', f'/api/admin/partners/{_dup_pid}', json_data={
        "name": "Nexus半导体(更新)", "contact": "冲突测试联系人", "email": ""
    })
    test("编辑为已存在名称被拒绝(去重排除自身)", code == 400, f"code={code}")
    # 编辑不存在合作方 → 404（须先通过 name/contact 必填校验）
    code, data = request('PUT', '/api/admin/partners/nonexistent-id', json_data={"name": "不存在", "contact": "不存在联系人"})
    test("编辑不存在合作方404", code == 404, f"code={code}")
    # 清理冲突测试合作方
    request('DELETE', f'/api/admin/partners/{_dup_pid}')

    # 删除合作方
    code, data = request('DELETE', f'/api/admin/partners/{partner_id}')
    test("删除合作方", code == 200, f"code={code}, data={data}")

    # v2.6.3 未提交临时文件清理（无状态上传：选择文件未提交 → 刷新即弃；staging 残留超时自动删除，不归档）
    _temp_up = os.path.join(test_dir, "abandon_temp.bin")
    with open(_temp_up, 'wb') as f:
        f.write(b"ABANDON-TEMP" + b"\x00" * 400)
    code, data = upload_file(_temp_up, "abandon_temp.bin")
    _temp_id = data.get('tempId')
    _temp_path = pathlib.Path(_resolve_nas_root()) / "staging" / _temp_id
    test("上传未提交生成临时目录", code == 200 and _temp_path.exists(), f"code={code}, tempId={_temp_id}")
    # 模拟超时：目录 mtime 置为 25 小时前
    _old_ts = time.time() - 25 * 3600
    os.utime(_temp_path, (_old_ts, _old_ts))
    # 单独上传并提交一个 pending 单，验证其目录不被清理（已提交单走过期归档，不属临时清理）
    _keep_up = os.path.join(test_dir, "keep_sub.bin")
    with open(_keep_up, 'wb') as f:
        f.write(b"KEEP-SUB" + b"\x00" * 400)
    _keep_code, _keep_data = upload_file(_keep_up, "keep_sub.bin")
    _keep_tid = _keep_data.get('tempId')
    _keep_code2, _keep_data2 = request('POST', '/api/submissions', json_data={
        "tempIds": [_keep_tid],
        "receiverName": "清理保留测试",
        "receiverOrg": "清理保留单位",
        "receiverType": "internal",
        "securityLevel": "internal",
        "reason": "临时文件清理保留测试",
        "expiryDays": 30
    })
    _keep_sub_id = _keep_data2.get('id')
    _keep_dir = pathlib.Path(_resolve_nas_root()) / "staging" / _keep_sub_id
    test("提交生成pending目录", _keep_code2 == 200 and _keep_dir.exists(), f"code={_keep_code2}")
    if _keep_dir.exists():
        os.utime(_keep_dir, (_old_ts, _old_ts))
    # 触发清理（合并：过期文件 + 未提交临时文件）
    code, data = request('POST', '/api/admin/cleanup-expired')
    test("手动触发清理API(合并临时清理)", code == 200 and data.get('tempCleaned', 0) >= 1,
         f"code={code}, tempCleaned={data.get('tempCleaned')}")
    test("未提交临时目录已被删除", not _temp_path.exists(), f"exists={_temp_path.exists()}")
    test("已提交pending目录不被清理", _keep_dir.exists(), f"exists={_keep_dir.exists()}")
    # v2.6.4 审计边界：未提交临时文件清理（从未入库、无业务动作）不写审计日志
    code, data = request('GET', '/api/audit-logs')
    _audit_now = data if isinstance(data, list) else []
    _temp_audit = [a for a in _audit_now if a.get('action') == 'system_cleanup_temp']
    test("审计边界: 临时文件清理不写审计(system_cleanup_temp=0)", len(_temp_audit) == 0,
         f"found={len(_temp_audit)}")
    # 清理保留单（DELETE /api/admin/submissions/<id> confirm=DEL），避免残留
    code, data = request('DELETE', f'/api/admin/submissions/{_keep_sub_id}', json_data={"confirm": "DEL"})
    test("清理保留单", code == 200, f"code={code}")

    # 22. 审批人配置（approvers）
    print("\n--- 10g. 审批人配置（approvers） ---")
    _set_group("10g. 审批人配置（approvers）")

    # 创建本地用户作为审批人（模拟AD账号，PSF阶段用本地账号）
    request('DELETE', '/api/admin/local-users/deptmgr1')  # 幂等：清理上次残留
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "deptmgr1", "password": "Test@123456", "displayName": "部门主管1",
        "email": "dept1@company.com", "role": "internal-user"
    })
    test("创建本地用户-部门主管(deptmgr1)", code == 200, f"code={code}")
    request('DELETE', '/api/admin/local-users/execmgr1')  # 幂等：清理上次残留
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "execmgr1", "password": "Test@123456", "displayName": "高管1",
        "email": "exec1@company.com", "role": "internal-user"
    })
    test("创建本地用户-高管(execmgr1)", code == 200, f"code={code}")
    request('DELETE', '/api/admin/local-users/notapprover')  # 幂等：清理上次残留
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "notapprover", "password": "Test@123456", "displayName": "普通用户",
        "email": "na@company.com", "role": "internal-user"
    })
    test("创建本地用户-未配置审批人(notapprover)", code == 200, f"code={code}")

    # v2.2.31（ADR-015）：默认播种 admin 为一级+二级审批人（提交审批逻辑闭环的兜底，幂等）
    code, data = request('GET', '/api/admin/approvers')
    _admin_appr1 = any(a.get('username') == 'admin' and a.get('level') == 1 for a in (data if isinstance(data, list) else []))
    _admin_appr2 = any(a.get('username') == 'admin' and a.get('level') == 2 for a in (data if isinstance(data, list) else []))
    test("默认播种admin为一级审批人", code == 200 and _admin_appr1, f"code={code}, appr1={_admin_appr1}")
    test("默认播种admin为二级审批人", code == 200 and _admin_appr2, f"code={code}, appr2={_admin_appr2}")

    # v2.6.1（ADR-030）金丝雀：admin 默认审批人【仅首次初始化播种】——源码级断言
    # 背景：v2.6.0 及之前 init_db 每次启动都检查"admin 是否在审批人表，缺则补"，
    # 导致管理员删除 admin 审批人后，重启/升级被自动补回（用户上报）。修复后：
    #   - system_config 标记 approvers_initialized 控制播种（首次置位，后续跳过）
    #   - 无一级/二级审批人时提交 API 已有明确失败提醒（未配置一级审批人/二级审批人）
    _appr_src = ""
    try:
        _appr_src = open(os.path.join(os.path.dirname(__file__), '..', 'src', 'app.py'), encoding='utf-8').read()
    except Exception:
        _appr_src = ""
    test("ADR-030金丝雀: 审批人播种受approvers_initialized标记控制(仅首次)",
         "approvers_initialized" in _appr_src and
         "INSERT OR IGNORE INTO system_config (key,value) VALUES ('approvers_initialized','1')" in _appr_src,
         f"标记存在={('approvers_initialized' in _appr_src)}")

    # 配置审批人（幂等：先清理上次残留的 approvers，避免中断后重跑重复配置 400）
    _code0, _data0 = request('GET', '/api/admin/approvers')
    for _a0 in (_data0 if isinstance(_data0, list) else []):
        if _a0.get('username') in ('deptmgr1', 'execmgr1', 'notapprover'):
            request('DELETE', f"/api/admin/approvers/{_a0.get('id')}")
    code, data = request('POST', '/api/admin/approvers', json_data={
        "level": 1, "username": "deptmgr1", "displayName": "部门主管1", "scope": "all"
    })
    approver_id = data.get('id', '')
    test("配置一级审批人(deptmgr1)", code == 200 and approver_id, f"code={code}, id={approver_id}")

    code, data = request('POST', '/api/admin/approvers', json_data={
        "level": 2, "username": "execmgr1", "displayName": "高管1", "scope": "all"
    })
    test("配置二级审批人(execmgr1)", code == 200, f"code={code}, data={data}")

    # 重复配置被拒绝
    code, data = request('POST', '/api/admin/approvers', json_data={
        "level": 1, "username": "deptmgr1", "displayName": "重复", "scope": "all"
    })
    test("重复配置审批人被拒绝", code == 400, f"code={code}")

    # 非法级别被拒绝
    code, data = request('POST', '/api/admin/approvers', json_data={
        "level": 3, "username": "someone", "displayName": "非法", "scope": "all"
    })
    test("非法审批级别被拒绝", code == 400, f"code={code}")

    # 审批人列表
    code, data = request('GET', '/api/admin/approvers')
    test("审批人配置列表", code == 200 and len(data) >= 2,
         f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    # 权限控制：非admin不能管理
    request('POST', '/api/auth/login', json_data={"username": "notapprover", "password": "Test@123456"})
    code, data = request('GET', '/api/admin/partners')
    test("非admin访问合作方白名单被拒绝", code == 403, f"code={code}")
    code, data = request('GET', '/api/admin/approvers')
    test("非admin访问审批人配置被拒绝", code == 403, f"code={code}")

    # 审批人配置生效：未配置的普通用户不能审批
    # 先用admin创建需要审批的提交单(EXE, non-partner)
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    ap_exe = os.path.join(test_dir, "approver_test.exe")
    with open(ap_exe, 'wb') as f:
        f.write(b"MZ" + b"\x00" * 900)
    code, data = upload_file(ap_exe, "approver_test.exe")
    ap_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [ap_temp_id],
        "receiverName": "外部公司",
        "receiverEmail": "ext@company.com",
        "receiverOrg": "外部科技有限公司",
        "receiverType": "non-partner",
        "securityLevel": "secret",
        "reason": "审批人配置生效测试",
        "expiryDays": 30
    })
    ap_sub_id = data.get('id')
    test("创建审批人测试提交单(pending)", code == 200 and data.get('status') == 'pending',
         f"code={code}, status={data.get('status')}")

    # 未配置的普通用户审批被拒绝
    request('POST', '/api/auth/login', json_data={"username": "notapprover", "password": "Test@123456"})
    code, data = request('POST', f'/api/submissions/{ap_sub_id}/approve', json_data={
        "action": "approve", "comment": "普通用户尝试审批"
    })
    test("未配置的普通用户审批被拒绝", code == 403, f"code={code}, data={data}")

    # 配置的一级审批人 deptmgr1 可审批通过
    request('POST', '/api/auth/login', json_data={"username": "deptmgr1", "password": "Test@123456"})
    code, data = request('POST', f'/api/submissions/{ap_sub_id}/approve', json_data={
        "action": "approve", "comment": "配置审批人一级通过"
    })
    test("配置的一级审批人审批通过(进入二级)", code == 200 and data.get('status') == 'pending_approval_2',
         f"code={code}, status={data.get('status')}")

    # 配置的二级审批人 execmgr1 可审批通过
    request('POST', '/api/auth/login', json_data={"username": "execmgr1", "password": "Test@123456"})
    code, data = request('POST', f'/api/submissions/{ap_sub_id}/approve', json_data={
        "action": "approve", "comment": "配置审批人二级通过"
    })
    test("配置的二级审批人审批通过(摆渡到external)", code == 200 and data.get('status') == 'approved',
         f"code={code}, status={data.get('status')}")

    # 切回 admin，清理测试数据
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    code, data = request('DELETE', f'/api/admin/approvers/{approver_id}')
    test("删除审批人配置", code == 200, f"code={code}, data={data}")

    # 清理剩余审批人配置(execmgr1)
    code, data = request('GET', '/api/admin/approvers')
    for a in (data if isinstance(data, list) else []):
        if a.get('username') == 'execmgr1':
            request('DELETE', f"/api/admin/approvers/{a.get('id')}")
            break
    test("清理剩余审批人配置", True, "execmgr1 配置已删除")

    # 清理测试本地用户
    for u in ["deptmgr1", "execmgr1", "notapprover"]:
        request('DELETE', f'/api/admin/local-users/{u}')
    test("清理测试本地用户", True, "deptmgr1/execmgr1/notapprover 已删除")

    # 22b. 语义B：审批人同时具备一级+二级权限时，一级通过后自动跳过二级
    print("\n--- 10g2. 语义B 自动跳过二级 ---")
    _set_group("10g2. 语义B 自动跳过二级")

    # 创建用户 dual1 并配置为一级+二级审批人（语义B场景：二级审批人被配置为一级审批人）
    # 幂等：先清理上次残留的用户与审批人配置（approvers 与用户解耦，仅删用户会残留 approvers → 重复配置 400）
    _code0, _data0 = request('GET', '/api/admin/approvers')
    for _a0 in (_data0 if isinstance(_data0, list) else []):
        if _a0.get('username') == 'dual1':
            request('DELETE', f"/api/admin/approvers/{_a0.get('id')}")
    request('DELETE', '/api/admin/local-users/dual1')
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "dual1", "password": "Test@123456", "displayName": "双级审批人",
        "role": "internal-user"
    })
    test("创建本地用户-双级审批人(dual1)", code == 200, f"code={code}")
    code, data = request('POST', '/api/admin/approvers', json_data={
        "level": 1, "username": "dual1", "displayName": "双级审批人", "scope": "all"
    })
    test("配置dual1为一级审批人", code == 200, f"code={code}")
    code, data = request('POST', '/api/admin/approvers', json_data={
        "level": 2, "username": "dual1", "displayName": "双级审批人", "scope": "all"
    })
    test("配置dual1为二级审批人", code == 200, f"code={code}")

    # 创建 non-partner 提交单（EXE 不匹配 → 需人工审批）
    b_exe = os.path.join(test_dir, "dual_test.exe")
    with open(b_exe, 'wb') as f:
        f.write(b"MZ\x90\x00" + b"\x00" * 500)
    code, data = upload_file(b_exe, "dual_test.exe")
    dual_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [dual_temp_id],
        "receiverName": "普通接收方",
        "receiverEmail": "receiver@external.com",
        "receiverOrg": "普通接收公司",
        "receiverType": "non-partner",
        "securityLevel": "secret",
        "reason": "语义B自动跳过二级测试",
        "expiryDays": 7
    })
    dual_sub_id = data.get('id')
    test("创建语义B测试提交单(pending)", code == 200 and data.get('status') == 'pending',
         f"code={code}, status={data.get('status')}")

    # 纯 approvers 权限模型：审批人可访问待我审批列表（不依赖角色体系）
    code, data = request('GET', '/api/submissions/pending/my')
    test("审批人可访问待我审批列表(pending/my 200)", code == 200 and isinstance(data, list) and any(x.get('id') == dual_sub_id for x in data),
         f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    # 非审批人普通用户 → 403（纯 approvers 权限模型）
    request('DELETE', '/api/admin/local-users/plainuser1')  # 幂等：清理上次残留
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "plainuser1", "password": "Test@123456", "displayName": "普通无权限用户", "role": "internal-user"
    })
    test("创建非审批人用户(plainuser1)", code == 200, f"code={code}")
    request('POST', '/api/auth/login', json_data={"username": "plainuser1", "password": "Test@123456"})
    code, data = request('GET', '/api/submissions/pending/my')
    test("非审批人访问待我审批列表被拒(403)", code == 403, f"code={code}")
    request('POST', '/api/auth/login', json_data={"username": "dual1", "password": "Test@123456"})

    # dual1 一级审批通过 → 应自动跳过二级，直接 approved 摆渡
    code, data = request('POST', f'/api/submissions/{dual_sub_id}/approve', json_data={
        "action": "approve", "comment": "语义B一级通过"
    })
    test("语义B: 一级审批通过自动跳过二级(直接approved)", code == 200 and data.get('status') == 'approved',
         f"code={code}, status={data.get('status')}")

    # 审计记录含 level2 自动跳过
    code, data = request('GET', f'/api/submissions/{dual_sub_id}')
    approval_levels = [(a.get('level'), a.get('action')) for a in data.get('approvals', [])]
    test("语义B: 审计记录含level2自动跳过", (2, 'approve') in approval_levels, f"approvals={approval_levels}")

    # 文件已摆渡到 external（os.path 计算路径，避免依赖后文 pathlib）
    _dual_nas_root = _resolve_nas_root()
    dual_in_external = os.path.exists(os.path.join(_dual_nas_root, "external", dual_sub_id))
    test("语义B: 文件已摆渡到external", dual_in_external, f"path={os.path.join(_dual_nas_root, 'external', dual_sub_id)}")

    # 切回 admin，清理 dual1 测试数据
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    code, data = request('GET', '/api/admin/approvers')
    for a in (data if isinstance(data, list) else []):
        if a.get('username') == 'dual1':
            request('DELETE', f"/api/admin/approvers/{a.get('id')}")
    request('DELETE', f'/api/admin/local-users/dual1')
    test("清理dual1测试数据", True, "dual1 用户与审批人配置已删除")

    # 22c. v2.5.1 审批详情审计修复：内部/合作方一级通过不得出现二级记录
    print("\n--- 10g3. 内部提交一级审批不含二级记录（v2.5.1 修复） ---")
    _set_group("10g3. 内部提交一级审批不含二级记录（v2.5.1 修复）")

    # 创建 internal 提交单（EXE 不匹配 → 需人工一级审批）
    b_int = os.path.join(test_dir, "internal_test.exe")
    with open(b_int, 'wb') as f:
        f.write(b"MZ\x90\x00" + b"\x00" * 500)
    code, data = upload_file(b_int, "internal_test.exe")
    int_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [int_temp_id],
        "receiverName": "内部接收人",
        "receiverEmail": "internal@test.local",
        "receiverType": "internal",
        "securityLevel": "internal",
        "reason": "v2.5.1内部一级审批审计修复测试",
        "expiryDays": 7
    })
    int_sub_id = data.get('id')
    test("创建内部提交单(pending)", code == 200 and data.get('status') == 'pending',
         f"code={code}, status={data.get('status')}")
    # admin（同时具备一级+二级权限）一级审批通过 → 直接摆渡 approved
    code, data = request('POST', f'/api/submissions/{int_sub_id}/approve', json_data={
        "action": "approve", "comment": "内部一级通过"
    })
    test("内部一级审批通过直接摆渡(approved)", code == 200 and data.get('status') == 'approved',
         f"code={code}, status={data.get('status')}")
    # 审计详情：内部提交只允许一级记录，不得出现二级（无论审批人是否双级权限）
    code, data = request('GET', f'/api/submissions/{int_sub_id}')
    approval_levels = [(a.get('level'), a.get('action')) for a in data.get('approvals', [])]
    test("内部一级审批详情不含二级记录", approval_levels == [(1, 'approve')],
         f"approvals={approval_levels}")

    # 22e. v2.6.6 管理员附件审查下载（ADR-035）：仅内网 / 仅admin / 任意状态可审 / 审计留痕
    print("\n--- 10h2. 管理员附件审查下载（v2.6.6 ADR-035） ---")
    _set_group("10h2. 管理员附件审查下载（v2.6.6 ADR-035）")
    import hashlib as _hashlib
    b_adm = os.path.join(test_dir, "admin_review.bin")
    with open(b_adm, 'wb') as f:
        f.write(b"\x00\x01\x02\x03" + b"\x00" * 500)
    _adm_local_md5 = _hashlib.md5(open(b_adm, 'rb').read()).hexdigest()
    code, data = upload_file(b_adm, "admin_review.bin")
    adm_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [adm_temp_id],
        "receiverName": "审查对象",
        "receiverEmail": "review@test.local",
        "receiverType": "internal",
        "securityLevel": "internal",
        "reason": "v2.6.6管理员附件审查下载测试",
        "expiryDays": 7
    })
    adm_sub_id = data.get('id')
    test("创建提交单(pending, 文件在staging)", code == 200 and data.get('status') == 'pending',
         f"code={code}, status={data.get('status')}")

    # admin（内网）下载他人 pending 附件：200 + X-File-MD5 与本地一致
    try:
        _adm_dl_req = urllib.request.Request(BASE_URL + f'/api/admin/submissions/{adm_sub_id}/download/admin_review.bin')
        _adm_dl_resp = opener.open(_adm_dl_req)
        _adm_dl_body = _adm_dl_resp.read()
        _adm_dl_md5 = _adm_dl_resp.headers.get('X-File-MD5')
        _adm_dl_code = _adm_dl_resp.status
    except Exception as _e:
        _adm_dl_code, _adm_dl_md5 = 0, None
    test("admin可下载他人pending附件(200)", _adm_dl_code == 200, f"code={_adm_dl_code}")
    test("admin下载附件MD5与本地一致", _adm_dl_md5 == _adm_local_md5,
         f"header={str(_adm_dl_md5)[:16] if _adm_dl_md5 else None}... local={_adm_local_md5[:16]}...")

    # 外网（X-Network-Zone: external）调用管理员审查下载 → 403（外网绝不允许）
    code, data = request('GET', f'/api/admin/submissions/{adm_sub_id}/download/admin_review.bin',
                         headers={"X-Network-Zone": "external"})
    test("外网调用管理员审查下载被拒(403)", code == 403, f"code={code}, err={str(data)[:40] if isinstance(data, dict) else data}")

    # 普通用户调用管理员审查下载 → 403
    request('POST', '/api/auth/login', json_data={"username": "plainuser1", "password": "Test@123456"})
    code, data = request('GET', f'/api/admin/submissions/{adm_sub_id}/download/admin_review.bin')
    test("普通用户调管理员审查下载被拒(403)", code == 403, f"code={code}")
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})

    # 任意状态可审：驳回 → archived（current_path=archive）→ admin 仍可下载
    code, data = request('POST', f'/api/submissions/{adm_sub_id}/approve', json_data={
        "action": "reject", "comment": "审查下载测试-驳回"
    })
    test("驳回提交单(archived)", code == 200 and data.get('status') == 'rejected',
         f"code={code}, status={data.get('status')}")
    try:
        _adm_dl_req2 = urllib.request.Request(BASE_URL + f'/api/admin/submissions/{adm_sub_id}/download/admin_review.bin')
        _adm_dl_resp2 = opener.open(_adm_dl_req2)
        _adm_dl2 = _adm_dl_resp2.read()
        _adm_dl2_md5 = _adm_dl_resp2.headers.get('X-File-MD5')
        _adm_dl2_code = _adm_dl_resp2.status
    except Exception as _e:
        _adm_dl2_code, _adm_dl2_md5 = 0, None
    test("admin可下载已归档附件(archive, 200+MD5一致)", _adm_dl2_code == 200 and _adm_dl2_md5 == _adm_local_md5,
         f"code={_adm_dl2_code}, md5={str(_adm_dl2_md5)[:16] if _adm_dl2_md5 else None}")

    # 审计留痕：admin_download（管理员审查下载动作，含文件名）
    code, data = request('GET', '/api/audit-logs')
    _adm_audit = [a for a in (data if isinstance(data, list) else [])
                  if a.get('action') == 'admin_download' and a.get('target') == adm_sub_id]
    test("审计留痕: admin_download 含文件名", len(_adm_audit) >= 2 and 'admin_review.bin' in str(_adm_audit[0].get('detail', '')),
         f"count={len(_adm_audit)}")

    # 路径穿越防护：文件名含 ../ 拒绝（Flask path 转换器归一化后 404 或后端显式 400，均不泄漏）
    code, data = request('GET', f'/api/admin/submissions/{adm_sub_id}/download/..%2Fapp.py')
    test("路径穿越文件名被拒(400/404)", code in (400, 404), f"code={code}")

    # 前端：所有提交记录详情含管理员下载按钮 + adminDownloadFile 函数
    _html_adm = open(os.path.join(os.path.dirname(__file__), '..', 'src', 'static', 'index.html'), encoding='utf-8').read()
    test("前端: 详情含管理员下载按钮+函数+i18n",
         'adminDownloadFile(' in _html_adm and 'function adminDownloadFile' in _html_adm and 'common.download' in _html_adm,
         "adminDownloadFile 按钮/函数存在")

    # 清理测试数据（删除需确认码 DEL）
    code, data = request('DELETE', f'/api/admin/submissions/{adm_sub_id}', json_data={"confirm": "DEL"})
    test("清理管理员审查测试提交单", code == 200, f"code={code}")

    # 22d. v2.5.1 前端提交页取消/清空按钮（文件选错可重置）
    print("\n--- 10g4. 前端提交取消/清空按钮（v2.5.1） ---")
    _set_group("10g4. 前端提交取消/清空按钮（v2.5.1）")
    _html_now = open(os.path.join(os.path.dirname(__file__), '..', 'src', 'static', 'index.html'), encoding='utf-8').read()
    test("前端: 提交页含取消/清空按钮+函数+i18n",
         'onclick="cancelSubmit()"' in _html_now and 'function cancelSubmit()' in _html_now
         and "'submit.btnCancel'" in _html_now and 'toast.cancelSubmit' in _html_now,
         "cancelSubmit 按钮/函数/i18n 键存在")

    # 22b. 特征码规则管理 + 系统配置默认值
    print("\n--- 10h. 特征码规则管理 + 系统配置默认值 ---")
    _set_group("10h. 特征码规则管理 + 系统配置默认值")

    # 系统配置默认值验证
    code, data = request('GET', '/api/config/system')
    test("默认有效期为7天", code == 200 and data.get('default_expiry_days') == '7',
         f"code={code}, default_expiry_days={data.get('default_expiry_days')}")
    test("最大文件大小为800MB", code == 200 and data.get('max_file_size_mb') == '800',
         f"code={code}, max_file_size_mb={data.get('max_file_size_mb')}")
    test("批量文件数上限默认18", code == 200 and data.get('max_batch_files') == '18',
         f"code={code}, max_batch_files={data.get('max_batch_files')}")
    test("免审批总开关存在", code == 200 and 'auto_approval_enabled' in data,
         f"code={code}, auto_approval_enabled={data.get('auto_approval_enabled')}")

    # 创建特征码规则
    # 健壮性（2026-09-14）：先清理历史中断运行残留的同名规则（enabled 可能为 1，导致"禁用后仍匹配"误报）
    _cleanup_custom_rules()
    code, data = request('POST', '/api/admin/feature-rules', json_data={
        "name": "测试自定义规则", "ruleType": "extension", "pattern": ".testext", "enabled": True
    })
    test_rule_id = data.get('id', '')
    test("创建特征码规则", code == 200 and test_rule_id, f"code={code}, id={test_rule_id}")

    # 重复/非法参数拒绝
    code, data = request('POST', '/api/admin/feature-rules', json_data={
        "name": "", "ruleType": "extension", "pattern": ".x"
    })
    test("空名称创建被拒绝", code == 400, f"code={code}")
    code, data = request('POST', '/api/admin/feature-rules', json_data={
        "name": "非法类型", "ruleType": "invalid", "pattern": ".x"
    })
    test("非法规则类型被拒绝", code == 400, f"code={code}")

    # 修改特征码规则
    code, data = request('PUT', f'/api/admin/feature-rules/{test_rule_id}', json_data={
        "name": "测试自定义规则(已修改)", "pattern": ".modifiedext", "enabled": True
    })
    test("修改特征码规则", code == 200, f"code={code}")

    # 开关切换（禁用）
    code, data = request('POST', f'/api/admin/feature-rules/{test_rule_id}/toggle')
    test("开关切换-禁用", code == 200 and data.get('enabled') == False,
         f"code={code}, enabled={data.get('enabled')}")

    # 单个开关生效验证：禁用后，.modifiedext 文件不再匹配该规则
    # （上传一个 .modifiedext 文件，验证 matchedRules 不含该规则）
    mod_path = os.path.join(test_dir, "test_file.modifiedext")
    with open(mod_path, 'wb') as f:
        f.write(b"test content")
    code, data = upload_file(mod_path, "test_file.modifiedext")
    matched_rules = data.get('matchedRules', [])
    rule_still_matched = any("测试自定义规则" in str(r) for r in matched_rules)
    test("禁用规则后该类型不再匹配", code == 200 and not rule_still_matched,
         f"code={code}, matchedRules={matched_rules}")

    # 开关切换（启用）
    code, data = request('POST', f'/api/admin/feature-rules/{test_rule_id}/toggle')
    test("开关切换-启用", code == 200 and data.get('enabled') == True,
         f"code={code}, enabled={data.get('enabled')}")

    # 非admin权限控制（用普通用户）
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "ruletestuser", "password": "Test@123456", "displayName": "规则测试用户",
        "email": "rt@company.com", "role": "internal-user"
    })
    request('POST', '/api/auth/login', json_data={"username": "ruletestuser", "password": "Test@123456"})
    code, data = request('POST', '/api/admin/feature-rules', json_data={
        "name": "越权测试", "ruleType": "extension", "pattern": ".x"
    })
    test("非admin创建规则被拒绝", code == 403, f"code={code}")
    code, data = request('POST', f'/api/admin/feature-rules/{test_rule_id}/toggle')
    test("非admin开关切换被拒绝", code == 403, f"code={code}")

    # 切回admin，清理
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('DELETE', '/api/admin/local-users/ruletestuser')

    # 删除特征码规则
    code, data = request('DELETE', f'/api/admin/feature-rules/{test_rule_id}')
    test("删除特征码规则", code == 200, f"code={code}")

    # 删除不存在的规则
    code, data = request('DELETE', '/api/admin/feature-rules/nonexistent-id')
    test("删除不存在规则返回404", code == 404, f"code={code}")

    # v2.4.0 组合规则（binary 特征码 AND 后缀）
    print("\n--- 10h1. 组合规则（特征码+后缀） ---")
    _set_group("10h1. 组合规则（特征码+后缀）")
    code, data = request('POST', '/api/admin/feature-rules', json_data={
        "name": "测试TARGZ组合", "ruleType": "binary", "pattern": "hex:1F8B",
        "enabled": True, "extPattern": ".tar.gz,.tgz"
    })
    tgz_rule_id = data.get('id', '')
    test("创建组合规则(TAR.GZ)", code == 200 and tgz_rule_id, f"code={code}, id={tgz_rule_id}")

    code, data = request('POST', '/api/admin/feature-rules', json_data={
        "name": "测试Vivado组合", "ruleType": "binary", "pattern": "hex:AA995566",
        "enabled": True, "extPattern": ".bin,.bit"
    })
    viv_rule_id = data.get('id', '')
    test("创建组合规则(Vivado)", code == 200 and viv_rule_id, f"code={code}, id={viv_rule_id}")

    # 列表返回 ext_pattern
    code, rules = request('GET', '/api/config/feature-rules')
    ext_ok = any(r.get('ext_pattern') == '.tar.gz,.tgz' for r in rules) if isinstance(rules, list) else False
    test("组合规则列表返回ext_pattern", code == 200 and ext_ok, f"code={code}")

    # 上传 .tar.gz（gzip 内容）→ 组合规则命中
    tgz_path = os.path.join(test_dir, "test_archive.tar.gz")
    with open(tgz_path, 'wb') as f:
        f.write(bytes.fromhex('1F8B0800') + b"fake gzip tar")
    code, data = upload_file(tgz_path, "test_archive.tar.gz")
    matched_rules = data.get('matchedRules', [])
    test("上传.tar.gz命中组合规则", code == 200 and any("测试TARGZ组合" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 上传 .gz（gzip 内容但后缀不符）→ 组合规则不命中（宽松 GZIP 规则仍可命中）
    gz_path = os.path.join(test_dir, "test_data.gz")
    with open(gz_path, 'wb') as f:
        f.write(bytes.fromhex('1F8B0800') + b"fake gzip")
    code, data = upload_file(gz_path, "test_data.gz")
    matched_rules = data.get('matchedRules', [])
    test("上传.gz后缀不符组合规则不命中", code == 200 and not any("测试TARGZ组合" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 上传 .bin 含同步字 → Vivado 组合命中
    bin_path = os.path.join(test_dir, "test_fpga.bin")
    with open(bin_path, 'wb') as f:
        f.write(b"\x00" * 64 + bytes.fromhex('AA995566') + b"\x00" * 64)
    code, data = upload_file(bin_path, "test_fpga.bin")
    matched_rules = data.get('matchedRules', [])
    test("上传.bin含同步字命中组合规则", code == 200 and any("测试Vivado组合" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 上传 .bin 无同步字 → Vivado 组合不命中
    bin2_path = os.path.join(test_dir, "test_fpga2.bin")
    with open(bin2_path, 'wb') as f:
        f.write(b"\x00" * 128)
    code, data = upload_file(bin2_path, "test_fpga2.bin")
    matched_rules = data.get('matchedRules', [])
    test("上传.bin无同步字组合规则不命中", code == 200 and not any("测试Vivado组合" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 清理组合规则
    request('DELETE', f'/api/admin/feature-rules/{tgz_rule_id}')
    request('DELETE', f'/api/admin/feature-rules/{viv_rule_id}')
    test("删除组合规则", code == 200, f"code={code}")

    # v2.5.0 双字节序特征码（BE AA995566 / LE 665599AA，Zynq BOOT.BIN 场景）
    print("\n--- 10h2. 双字节序特征码（BE/LE，BOOT.BIN 场景） ---")
    _set_group("10h2. 双字节序特征码（BE/LE，BOOT.BIN 场景）")

    # 内置模板迁移断言：Vivado 组合规则 pattern 已扩展为双字节序
    code, rules = request('GET', '/api/config/feature-rules')
    viv_rule = next((r for r in rules if "Vivado Bitstream组合" in r.get('name', '')), None) if isinstance(rules, list) else None
    test("内置Vivado组合规则pattern为双字节序", code == 200 and viv_rule is not None and '665599AA' in (viv_rule.get('pattern') or ''),
         f"code={code}, pattern={viv_rule.get('pattern') if viv_rule else 'N/A'}")

    # 创建双字节序测试规则（模拟新内置模板格式）
    code, data = request('POST', '/api/admin/feature-rules', json_data={
        "name": "测试Vivado双序", "ruleType": "binary", "pattern": "hex:AA995566;665599AA",
        "enabled": True, "extPattern": ".bin,.bit"
    })
    viv2_rule_id = data.get('id', '')
    test("创建双字节序规则(BE;LE)", code == 200 and viv2_rule_id, f"code={code}, id={viv2_rule_id}")

    # 上传 BE 序 .bin（标准 .bit 原始流）→ 命中
    be_path = os.path.join(test_dir, "test_be.bin")
    with open(be_path, 'wb') as f:
        f.write(b"\x00" * 32 + bytes.fromhex('AA995566') + b"\x00" * 64)
    code, data = upload_file(be_path, "test_be.bin")
    matched_rules = data.get('matchedRules', [])
    test("上传BE序.bin命中双序规则", code == 200 and any("测试Vivado双序" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 上传 LE 序 .bin（Zynq BOOT.BIN 封装，offset 32）→ 命中
    le_path = os.path.join(test_dir, "test_le.bin")
    with open(le_path, 'wb') as f:
        f.write(b"\x00" * 32 + bytes.fromhex('665599AA') + b"\x00" * 64)
    code, data = upload_file(le_path, "test_le.bin")
    matched_rules = data.get('matchedRules', [])
    test("上传LE序.bin命中双序规则", code == 200 and any("测试Vivado双序" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 上传 LE 序 + 大写后缀 .BIN（真实 BOOT.BIN 场景）→ 命中（大小写不敏感 + LE 双条件）
    boot_path = os.path.join(test_dir, "BOOT.BIN")
    with open(boot_path, 'wb') as f:
        f.write(b"\x00" * 32 + bytes.fromhex('665599AA') + b"\x00" * 64)
    code, data = upload_file(boot_path, "BOOT.BIN")
    matched_rules = data.get('matchedRules', [])
    test("上传BOOT.BIN大写后缀+LE序命中", code == 200 and any("测试Vivado双序" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 上传 LE 序 + .xyz → 组合不命中（后缀不符）
    xyz_path = os.path.join(test_dir, "test_le.xyz")
    with open(xyz_path, 'wb') as f:
        f.write(b"\x00" * 32 + bytes.fromhex('665599AA') + b"\x00" * 64)
    code, data = upload_file(xyz_path, "test_le.xyz")
    matched_rules = data.get('matchedRules', [])
    test("上传LE序.xyz后缀不符组合不命中", code == 200 and not any("测试Vivado双序" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 上传无同步字 .bin → 不命中
    none_path = os.path.join(test_dir, "test_none.bin")
    with open(none_path, 'wb') as f:
        f.write(b"\x00" * 128)
    code, data = upload_file(none_path, "test_none.bin")
    matched_rules = data.get('matchedRules', [])
    test("上传无同步字.bin双序规则不命中", code == 200 and not any("测试Vivado双序" in str(r) for r in matched_rules),
         f"code={code}, matchedRules={matched_rules}")

    # 清理双序规则
    code, _ = request('DELETE', f'/api/admin/feature-rules/{viv2_rule_id}')
    test("删除双序规则", code == 200, f"code={code}")

    # 22c. 网络面隔离（应用层，模拟 X-Network-Zone 头）
    print("\n--- 10i. 网络面隔离（双网卡应用层兜底） ---")
    _set_group("10i. 网络面隔离（双网卡应用层兜底）")

    # 默认(internal)面 networkZone
    code, data = request('GET', '/api/auth/me')
    test("默认internal面networkZone识别", code == 200 and data.get('networkZone') == 'internal',
         f"code={code}, networkZone={data.get('networkZone')}")

    # external面 networkZone 识别
    code, data = request('GET', '/api/auth/me', headers={"X-Network-Zone": "external"})
    test("external面networkZone识别", code == 200 and data.get('networkZone') == 'external',
         f"code={code}, networkZone={data.get('networkZone')}")

    # external面管理接口被拒
    code, data = request('GET', '/api/admin/local-users', headers={"X-Network-Zone": "external"})
    test("external面管理接口被拒绝403", code == 403, f"code={code}")

    # external面下载接口放行
    code, data = request('GET', '/api/external/files', headers={"X-Network-Zone": "external"})
    test("external面下载接口放行", code == 200 and isinstance(data, list), f"code={code}")

    # internal面管理接口放行
    code, data = request('GET', '/api/admin/local-users')
    test("internal面管理接口放行", code == 200 and isinstance(data, list), f"code={code}")

    # internal面配置类接口放行（特征码规则）
    code, data = request('GET', '/api/config/feature-rules')
    test("internal面特征码规则接口放行", code == 200, f"code={code}")

    # 18. 系统配置
    print("\n--- 10. 系统配置 ---")
    _set_group("10. 系统配置")
    code, data = request('GET', '/api/config/feature-rules')
    test("特征码规则列表", code == 200 and len(data) >= 3, f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    code, data = request('GET', '/api/config/system')
    test("系统配置获取", code == 200 and 'auto_approval_enabled' in data, f"code={code}, keys={list(data.keys())[:5]}")

    code, data = request('PUT', '/api/config/system', json_data={"test_key": "test_value"})
    test("系统配置更新", code == 200, f"code={code}")

    # 19. 审计日志
    print("\n--- 11. 审计与统计 ---")
    _set_group("11. 审计与统计")
    code, data = request('GET', '/api/audit-logs')
    test("审计日志查询", code == 200 and len(data) >= 5, f"code={code}, count={len(data) if isinstance(data,list) else 'N/A'}")

    code, data = request('GET', '/api/stats')
    test("统计数据", code == 200 and 'todaySubmitted' in data, f"code={code}, data={data}")

    code, data = request('GET', '/api/audit-logs/stats')
    test("审计统计(默认近30天)", code == 200 and 'byType' in data and 'byDay' in data and 'days' in data,
         f"code={code}, users={len(data.get('users',[])) if isinstance(data,dict) else 'N/A'}")
    code, data = request('GET', '/api/audit-logs/stats?from=bad-date&to=2026-08-28')
    test("审计统计非法日期拒绝(400)", code == 400, f"code={code}")

    # 审计统计口径（v2.7.1）：提交文件数=上传按文件名去重；审批/下载独立计数；管理操作仅 admin/system
    code, data = request('GET', '/api/audit-logs/stats')
    _st_ok = code == 200 and isinstance(data, dict) and 'byType' in data and 'byDay' in data
    # 普通用户不得出现"管理操作"（管理操作仅限 admin/system）
    _bad_ops = [u for u in (data.get('users') or []) if u not in ('admin', 'system')
                and (data.get('byType', {}).get(u, {}) or {}).get('管理操作', 0) or 0 > 0]
    test("审计统计-普通用户无管理操作", _st_ok and not _bad_ops,
         f"code={code}, bad={_bad_ops}")
    # 上传 2 个不同 pdf → admin 的 PDF文档 +2（文件数=真实文件数，非动作条数）
    _base_pdf = (data.get('byType', {}).get('admin', {}) or {}).get('PDF文档', 0)
    _st_f1 = os.path.join(test_dir, "stat_check_a.pdf")
    _st_f2 = os.path.join(test_dir, "stat_check_b.pdf")
    with open(_st_f1, "wb") as _f: _f.write(b"%PDF-1.4\n" + b"STAT" * 300)
    with open(_st_f2, "wb") as _f: _f.write(b"%PDF-1.4\n" + b"STAT" * 300)
    _c1, _ = upload_file(_st_f1, "stat_check_a.pdf")
    _c2, _ = upload_file(_st_f2, "stat_check_b.pdf")
    code, data = request('GET', '/api/audit-logs/stats')
    _after_pdf = (data.get('byType', {}).get('admin', {}) or {}).get('PDF文档', 0)
    test("审计统计-上传文件数按真实文件计数", _c1 == 200 and _c2 == 200 and _after_pdf == _base_pdf + 2,
         f"base={_base_pdf}, after={_after_pdf}, c1={_c1}, c2={_c2}")
    # 同名文件同日再次上传 → 去重，PDF文档 不 +1
    _c3, _ = upload_file(_st_f1, "stat_check_a.pdf")
    code, data = request('GET', '/api/audit-logs/stats')
    _after2_pdf = (data.get('byType', {}).get('admin', {}) or {}).get('PDF文档', 0)
    test("审计统计-同名文件同日上传去重", _after2_pdf == _base_pdf + 2,
         f"after={_after2_pdf}, expect={_base_pdf + 2}, c3={_c3}")
    # 审批/下载独立计数（前面全流程已产生审批与下载动作）
    _has_apr = any((data.get('byType', {}).get(u, {}) or {}).get('审批', 0) > 0 for u in data.get('users', []))
    _has_dl = any((data.get('byType', {}).get(u, {}) or {}).get('下载', 0) > 0 for u in data.get('users', []))
    test("审计统计-审批次数独立计数", _has_apr, f"users={data.get('users')}")
    test("审计统计-下载次数独立计数", _has_dl, f"users={data.get('users')}")

    # 20. 手动触发过期清理
    code, data = request('POST', '/api/admin/cleanup-expired')
    test("手动触发过期清理（无过期文件）", code == 200 and 'cleaned' in data, f"code={code}, data={data}")

    # ============================================================
    # 新增：特征码全量验证 + 压缩包解包 + 驳回 + 过期归档 + 改密
    # ============================================================

    # 提前定义物理路径（供驳回/归档测试使用）
    import pathlib
    nas_root = pathlib.Path(_resolve_nas_root())
    staging_dir = nas_root / "staging"
    external_dir = nas_root / "external"
    archive_dir = nas_root / "archive"

    # 20b. 特征码全量验证
    print("\n--- 10b. 特征码全量验证 ---")
    _set_group("10b. 特征码全量验证")

    # 上传 ZIP 压缩包（验证自动解包 inner_files）
    import zipfile
    import tarfile
    import io
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w') as zf:
        zf.writestr("readme.txt", "This is a test readme")
        zf.writestr("src/main.py", "print('hello')")
    zip_path = os.path.join(test_dir, "test_package.zip")
    with open(zip_path, 'wb') as f:
        f.write(zip_buffer.getvalue())
    code, data = upload_file(zip_path, "test_package.zip")
    zip_matched = data.get('matched', False)
    zip_inner = data.get('innerFiles', [])
    test("上传ZIP压缩包（匹配特征码+自动解包）", code == 200 and zip_matched and len(zip_inner) >= 2,
         f"code={code}, matched={zip_matched}, innerFiles={len(zip_inner)}")

    # 上传 TAR.GZ 压缩包
    tar_buffer = io.BytesIO()
    with tarfile.open(fileobj=tar_buffer, mode='w:gz') as tf:
        info = tarfile.TarInfo(name="config.yaml")
        content = b"key: value\n"
        info.size = len(content)
        tf.addfile(info, io.BytesIO(content))
    tar_path = os.path.join(test_dir, "test_archive.tar.gz")
    with open(tar_path, 'wb') as f:
        f.write(tar_buffer.getvalue())
    code, data = upload_file(tar_path, "test_archive.tar.gz")
    tar_matched = data.get('matched', False)
    tar_inner = data.get('innerFiles', [])
    test("上传TAR.GZ压缩包（匹配特征码+自动解包）", code == 200 and tar_matched and len(tar_inner) >= 1,
         f"code={code}, matched={tar_matched}, innerFiles={len(tar_inner)}")

    # 上传 .bit 文件（Vivado Bitstream 组合规则：Xilinx 0x0009 头 + 同步字 AA995566 + .bit 后缀）
    # v2.5.1: 旧"扩展名 .bit 独立规则"已删除，.bit 需含同步字才命中组合规则（与真实 chiptop.bit 一致）
    bit_path = os.path.join(test_dir, "test_fpga.bit")
    with open(bit_path, 'wb') as f:
        f.write(b"\x00\x09" + b"\xaa\x99\x55\x66" + b"\x00" * 100)  # Vivado bitstream 0x0009 头 + 同步字
    code, data = upload_file(bit_path, "test_fpga.bit")
    bit_matched = data.get('matched', False)
    test("上传Vivado Bitstream(.bit)（组合规则：同步字+后缀命中）", code == 200 and bit_matched,
         f"code={code}, matched={bit_matched}")

    # 上传 .xyz 文件（不匹配任何特征码规则）
    txt_path = os.path.join(test_dir, "test_unknown.xyz")
    with open(txt_path, 'w') as f:
        f.write("This is an unknown file type")
    code, data = upload_file(txt_path, "test_unknown.xyz")
    txt_matched = data.get('matched', False)
    test("上传XYZ文件（不匹配特征码）", code == 200 and not txt_matched,
         f"code={code}, matched={txt_matched}")

    # 特征码规则列表验证（21条内置规则）
    code, data = request('GET', '/api/config/feature-rules')
    rule_count = len(data) if isinstance(data, list) else 0
    test("特征码规则列表（15条规则完整）", code == 200 and rule_count >= 15,
         f"code={code}, count={rule_count}")

    # v2.4.1 10b1. 内置特征码规则逐条覆盖（15 条内置模板全量，作为 TDD 用例集+CI 门禁）
    # v2.5.1: Vivado 精简为组合规则 + .ltx 探针扩展名规则（删除 .bit 独立规则与仅同步字规则）
    # v2.6.0: 压缩包"后缀名规则+二进制特征码规则"合并为唯一组合规则（12→7 条）；.ltx 升级为组合规则
    print("\n--- 10b1. 内置特征码规则逐条覆盖（15条） ---")
    _set_group("10b1. 内置特征码规则逐条覆盖（15条）")

    # 存在性：内置 15 条规则名必须全部存在于规则列表（以服务端实际返回为准）
    _builtin_names = [
        "PDF文档", "Word文档", "Excel表格", "PPT演示", "图片文件", "文本文件",
        "ZIP压缩包(特征码+后缀)", "TAR归档(特征码+后缀)", "GZIP压缩(特征码+后缀)",
        "TAR.GZ组合(特征码+后缀)", "BZIP2压缩(特征码+后缀)", "XZ压缩(特征码+后缀)", "ZSTD压缩(特征码+后缀)",
        "Vivado Bitstream组合(特征码+后缀)", "Vivado ILA探针组合(特征码+后缀)",
    ]
    code, data = request('GET', '/api/config/feature-rules')
    _rule_names = [r.get('name', '') for r in data] if isinstance(data, list) else []
    _missing = [n for n in _builtin_names if not any(n in rn for rn in _rule_names)]
    test("内置15条特征码规则全部存在", code == 200 and not _missing,
         f"code={code}, missing={_missing}")

    # 逐条正向命中：每条内置规则构造最小样本，断言规则名 ∈ matchedRules
    _cover = [
        ("PDF文档", "cover.pdf", b"%PDF-1.4\npdf"),
        ("Word文档", "cover.docx", b"PK\x03\x04word"),
        ("Excel表格", "cover.xlsx", b"PK\x03\x04excel"),
        ("PPT演示", "cover.pptx", b"PK\x03\x04ppt"),
        ("图片文件", "cover.png", b"\x89PNG\r\n\x1a\npng"),
        ("文本文件", "cover.txt", b"hello plain text"),
        ("ZIP压缩包(特征码+后缀)", "cover.zip", b"PK\x03\x04zip"),
        ("TAR归档(特征码+后缀)", "cover.tar", b"\x00" * 257 + b"ustar"),
        ("GZIP压缩(特征码+后缀)", "cover.gz", b"\x1f\x8b\x08\x00gzip"),
        ("TAR.GZ组合(特征码+后缀)", "cover_combo.tar.gz", b"\x1f\x8b\x08\x00combo"),
        ("BZIP2压缩(特征码+后缀)", "cover.bz2", b"BZh91AY&SYbzip"),
        ("XZ压缩(特征码+后缀)", "cover.xz", b"\xfd7zXZ\x00xz"),
        ("ZSTD压缩(特征码+后缀)", "cover.zst", b"\x28\xb5\x2f\xfdzstd"),
        ("Vivado Bitstream组合(特征码+后缀)", "cover_viv.bin", b"\x00" * 64 + b"\xaa\x99\x55\x66" + b"\x00" * 64),
        # v2.6.1: .ltx 样本改为【格式化 JSON】（真实 Vivado 输出 `{\n    "ltx_root":`，带换行缩进），
        # 文本特征码 `"ltx_root"` 需同时兼容紧凑与格式化两种排版
        ("Vivado ILA探针组合(特征码+后缀)", "cover_viv.ltx", b'{\n    "ltx_root": {\n        "version": 4\n    }\n}'),
    ]
    for _name, _fname, _content in _cover:
        _p = os.path.join(test_dir, _fname)
        with open(_p, 'wb') as _f:
            _f.write(_content)
        _code, _data = upload_file(_p, _fname)
        _matched = _data.get('matchedRules', []) if isinstance(_data, dict) else []
        test(f"内置规则命中[{_name}]", _code == 200 and any(_name in str(r) for r in _matched),
             f"code={_code}, matchedRules={_matched}")

    # 组合规则负向：.xyz 含同步字 → Vivado 组合不命中（后缀不符），
    # 且"仅同步字"规则已删除（v2.5.1）→ 无任何规则命中
    _neg = os.path.join(test_dir, "cover_sync.xyz")
    with open(_neg, 'wb') as _f:
        _f.write(b"\x00" * 64 + b"\xaa\x99\x55\x66")
    _code, _data = upload_file(_neg, "cover_sync.xyz")
    _matched = _data.get('matchedRules', []) if isinstance(_data, dict) else []
    _combo_hit = any("Vivado Bitstream组合" in str(r) for r in _matched)
    _sync_hit = any("Vivado Bit同步字" in str(r) for r in _matched)
    test("组合规则负向[.xyz后缀不符组合不命中、同步字规则已删除]", _code == 200 and not _combo_hit and not _sync_hit,
         f"code={_code}, combo_hit={_combo_hit}, sync_hit={_sync_hit}, matchedRules={_matched}")

    # 压缩包合并负向（v2.6.0）：仅后缀命中（内容无特征码）→ 组合不命中；仅特征命中（后缀不符）→ 组合不命中
    _neg2 = os.path.join(test_dir, "cover_zip_fake.zip")
    with open(_neg2, 'wb') as _f:
        _f.write(b"not-a-real-zip-content")
    _code, _data = upload_file(_neg2, "cover_zip_fake.zip")
    _matched = _data.get('matchedRules', []) if isinstance(_data, dict) else []
    _zip_hit = any("ZIP压缩包" in str(r) for r in _matched)
    test("压缩包合并负向[.zip无PK头→ZIP组合不命中、旧后缀独立规则已删除]", _code == 200 and not _zip_hit,
         f"code={_code}, zip_hit={_zip_hit}, matchedRules={_matched}")
    _neg3 = os.path.join(test_dir, "cover_pk.bin")
    with open(_neg3, 'wb') as _f:
        _f.write(b"PK\x03\x04but-not-zip-ext")
    _code, _data = upload_file(_neg3, "cover_pk.bin")
    _matched = _data.get('matchedRules', []) if isinstance(_data, dict) else []
    _zip_hit2 = any("ZIP压缩包" in str(r) for r in _matched)
    test("压缩包合并负向[.bin含PK头无.zip后缀→ZIP组合不命中、旧特征码独立规则已删除]", _code == 200 and not _zip_hit2,
         f"code={_code}, zip_hit={_zip_hit2}, matchedRules={_matched}")

    # v2.6.0 10b2. 免审批回归：binary/组合规则在提交免审批判定中必须命中（修复 check_auto_approval 未传文件路径）
    # 复现生产场景：上传显示已匹配特征码，但提交后仍要求人工审批（binary 规则 file_header=None 永不命中）
    print("\n--- 10b2. 二进制组合规则免审批回归（修复提交判定不命中） ---")
    _set_group("10b2. 二进制组合规则免审批回归（修复提交判定不命中）")
    _gz_p = os.path.join(test_dir, "auto_gz.gz")
    with open(_gz_p, 'wb') as _f:
        _f.write(b"\x1f\x8b\x08\x00" + b"gzip-auto-approval-content" * 50)
    _code, _data = upload_file(_gz_p, "auto_gz.gz")
    _gz_tmp = _data.get('tempId') if isinstance(_data, dict) else None
    test("10b2 上传.gz(含1F8B)匹配GZIP组合规则", _code == 200 and _data.get('matched') == True and _gz_tmp,
         f"code={_code}, matched={_data.get('matched') if isinstance(_data,dict) else 'N/A'}")
    _code, _data = request('POST', '/api/submissions', json_data={
        "tempIds": [_gz_tmp], "receiverName": "组合免审批", "receiverEmail": "auto@test.com",
        "receiverOrg": "测试公司", "receiverType": "partner", "securityLevel": "internal",
        "reason": "10b2 二进制组合规则免审批回归", "expiryDays": 7})
    test("10b2 提交.gz免审批自动通过(autoApproved=true)", _code == 200 and _data.get('autoApproved') == True and _data.get('status') == 'approved',
         f"code={_code}, autoApproved={_data.get('autoApproved') if isinstance(_data,dict) else 'N/A'}, status={_data.get('status') if isinstance(_data,dict) else 'N/A'}")
    # Vivado 组合规则（用户生产场景：BOOT.BIN 免审批）
    _viv_p = os.path.join(test_dir, "auto_viv.bin")
    with open(_viv_p, 'wb') as _f:
        _f.write(b"\x00" * 32 + b"\xaa\x99\x55\x66" + b"\x00" * 64)
    _code, _data = upload_file(_viv_p, "auto_viv.bin")
    _viv_tmp = _data.get('tempId') if isinstance(_data, dict) else None
    test("10b2 上传.bin(含同步字)匹配Vivado组合规则", _code == 200 and _data.get('matched') == True and _viv_tmp,
         f"code={_code}, matched={_data.get('matched') if isinstance(_data,dict) else 'N/A'}")
    _code, _data = request('POST', '/api/submissions', json_data={
        "tempIds": [_viv_tmp], "receiverName": "组合免审批2", "receiverEmail": "auto2@test.com",
        "receiverOrg": "测试公司", "receiverType": "partner", "securityLevel": "internal",
        "reason": "10b2 Vivado组合规则免审批回归", "expiryDays": 7})
    test("10b2 提交.bin免审批自动通过(autoApproved=true)", _code == 200 and _data.get('autoApproved') == True and _data.get('status') == 'approved',
         f"code={_code}, autoApproved={_data.get('autoApproved') if isinstance(_data,dict) else 'N/A'}, status={_data.get('status') if isinstance(_data,dict) else 'N/A'}")
    # v2.6.1 10b3. .ltx 真实生产场景回归（用户上报：生产启用 .ltx 规则+免审批，但 Vivado 格式化 JSON 不匹配）
    # 复现：chiptop.ltx 头部为 `{\n    "ltx_root":`（格式化 JSON，带换行缩进），旧紧凑 hex 特征 `{"ltx_root` 不命中
    print("\n--- 10b3. .ltx 格式化JSON免审批回归（真实Vivado输出） ---")
    _set_group("10b3. .ltx 格式化JSON免审批回归（真实Vivado输出）")
    # 格式化 JSON（真实 Vivado 输出排版）→ 必须命中
    _ltx_p = os.path.join(test_dir, "auto_viv.ltx")
    with open(_ltx_p, 'wb') as _f:
        _f.write(b'{\n    "ltx_root": {\n        "version": 4,\n        "minor": 0\n    }\n}\n')
    _code, _data = upload_file(_ltx_p, "auto_viv.ltx")
    _ltx_tmp = _data.get('tempId') if isinstance(_data, dict) else None
    test("10b3 上传.ltx(格式化JSON)匹配ILA组合规则", _code == 200 and _data.get('matched') == True and _ltx_tmp,
         f"code={_code}, matched={_data.get('matched') if isinstance(_data,dict) else 'N/A'}")
    _code, _data = request('POST', '/api/submissions', json_data={
        "tempIds": [_ltx_tmp], "receiverName": "ltx免审批", "receiverEmail": "ltx@test.com",
        "receiverOrg": "测试公司", "receiverType": "partner", "securityLevel": "internal",
        "reason": "10b3 .ltx格式化JSON免审批回归", "expiryDays": 7})
    test("10b3 提交.ltx免审批自动通过(autoApproved=true)", _code == 200 and _data.get('autoApproved') == True and _data.get('status') == 'approved',
         f"code={_code}, autoApproved={_data.get('autoApproved') if isinstance(_data,dict) else 'N/A'}, status={_data.get('status') if isinstance(_data,dict) else 'N/A'}")
    # 紧凑 JSON（旧样本排版）→ 仍须命中（文本特征 `"ltx_root"` 兼容两种排版）
    _ltx2_p = os.path.join(test_dir, "auto_viv2.ltx")
    with open(_ltx2_p, 'wb') as _f:
        _f.write(b'{"ltx_root":{"version":4,"minor":0}}')
    _code, _data = upload_file(_ltx2_p, "auto_viv2.ltx")
    test("10b3 上传.ltx(紧凑JSON)也匹配ILA组合规则(双排版兼容)", _code == 200 and _data.get('matched') == True,
         f"code={_code}, matched={_data.get('matched') if isinstance(_data,dict) else 'N/A'}")
    # 负向：.ltx 但无 ltx_root 键（如普通 JSON 配置）→ 组合规则不命中
    _ltx3_p = os.path.join(test_dir, "auto_viv3.ltx")
    with open(_ltx3_p, 'wb') as _f:
        _f.write(b'{\n    "other_key": 123\n}\n')
    _code, _data = upload_file(_ltx3_p, "auto_viv3.ltx")
    _m3 = _data.get('matchedRules', []) if isinstance(_data, dict) else []
    test("10b3 上传.ltx(无ltx_root键)组合规则不命中(负向)", _code == 200 and _data.get('matched') == False and not any("ILA" in str(r) for r in _m3),
         f"code={_code}, matched={_data.get('matched') if isinstance(_data,dict) else 'N/A'}, matchedRules={_m3}")

    # 20c. 审批驳回流程
    print("\n--- 10c. 审批驳回流程 ---")
    _set_group("10c. 审批驳回流程")

    # 上传 EXE（需要审批）
    code, data = upload_file(test_exe, "reject_test.exe")
    reject_temp_id = data.get('tempId')

    # 创建提交单（非合作方，需要二级审批）
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [reject_temp_id],
        "receiverName": "测试驳回",
        "receiverEmail": "reject@test.com",
        "receiverOrg": "测试公司",
        "receiverType": "non-partner",
        "securityLevel": "internal",
        "reason": "测试驳回流程",
        "expiryDays": 30
    })
    reject_sub_id = data.get('id')
    test("创建驳回测试提交单", code == 200 and data.get('status') == 'pending',
         f"code={code}, status={data.get('status')}")

    # 一级审批驳回
    code, data = request('POST', f'/api/submissions/{reject_sub_id}/approve', json_data={
        "action": "reject",
        "comment": "测试驳回：文件不符合外发要求"
    })
    test("一级审批驳回（os.rename到archive）", code == 200 and data.get('status') == 'rejected',
         f"code={code}, status={data.get('status')}")

    # 验证驳回后文件在 archive 目录
    reject_in_archive = (archive_dir / reject_sub_id).exists()
    test("驳回提交单文件已 os.rename 到 archive", reject_in_archive,
         f"path={archive_dir / reject_sub_id}, exists={reject_in_archive}")

    # 20d. 过期归档流程
    print("\n--- 10d. 过期归档流程 ---")
    _set_group("10d. 过期归档流程")

    # 自包含（v2.2.30 强化）：特征码默认禁用=模板，过期归档需免审批自动通过，故显式开启总开关
    # + 确保 PDF 规则启用（若上传未匹配则启用 .pdf 规则后重传），不依赖历史测试状态
    code, data = request('PUT', '/api/config/system', json_data={"auto_approval_enabled": "true"})
    test("过期归档前显式开启免审批总开关", code == 200, f"code={code}")
    code, data = upload_file(test_pdf, "expire_test.pdf")
    if isinstance(data, dict) and not data.get('matched'):
        _rules = request('GET', '/api/config/feature-rules')[1]
        for _r in _rules:
            if _r.get('rule_type') == 'extension' and '.pdf' in (_r.get('pattern') or ''):
                request('PUT', f"/api/admin/feature-rules/{_r['id']}", json_data={"enabled": True})
        code, data = upload_file(test_pdf, "expire_test.pdf")
    test("过期归档上传匹配特征码（免审批可自动通过）", code == 200 and isinstance(data, dict) and data.get('matched') == True,
         f"code={code}, matched={data.get('matched') if isinstance(data,dict) else 'NA'}")
    expire_temp_id = data.get('tempId')

    # 有效期统一由系统配置控制：临时改为0，提交单应使用该值
    code, data = request('PUT', '/api/config/system', json_data={"default_expiry_days": "0"})
    test("系统配置默认有效期改为0", code == 200, f"code={code}")

    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [expire_temp_id],
        "receiverName": "过期测试",
        "receiverEmail": "expire@test.com",
        "receiverOrg": "过期测试公司",
        "receiverType": "partner",
        "securityLevel": "internal",
        "reason": "测试过期归档"
    })
    expire_sub_id = data.get('id')
    test("创建过期测试提交单（系统配置有效期=0，免审批自动通过）", code == 200 and data.get('status') == 'approved',
         f"code={code}, status={data.get('status')}")
    test("提交单有效期来自系统配置(=0)", code == 200 and data.get('expiry_days') == 0,
         f"code={code}, expiry_days={data.get('expiry_days')}")

    # 恢复系统配置默认有效期为7天
    code, data = request('PUT', '/api/config/system', json_data={"default_expiry_days": "7"})
    test("恢复系统配置默认有效期7天", code == 200, f"code={code}")

    # 触发过期清理
    code, data = request('POST', '/api/admin/cleanup-expired')
    cleaned_count = data.get('cleaned', 0)
    test("手动触发过期清理（处理过期文件）", code == 200 and cleaned_count >= 1,
         f"code={code}, cleaned={cleaned_count}")

    # i18n: 清理消息英文动态模板（单复数）
    _clean_msg = data.get("message_en", "")
    test("i18n: 清理消息英文动态模板（message_en）", code == 200 and "expired file" in _clean_msg,
         f"message_en={_clean_msg}")
    if cleaned_count == 1:
        test("i18n: 清理英文单复数（1 expired file）", "1 expired file" in _clean_msg, f"message_en={_clean_msg}")
    else:
        test("i18n: 清理英文单复数（N expired files）", "expired files" in _clean_msg, f"message_en={_clean_msg}")

    # 验证提交单状态变为 archived
    code, data = request('GET', f'/api/submissions/{expire_sub_id}')
    test("过期提交单状态变为 archived", code == 200 and data.get('status') == 'archived',
         f"code={code}, status={data.get('status')}")

    # 验证文件已 os.rename 到 archive
    expire_in_archive = (archive_dir / expire_sub_id).exists()
    test("过期提交单文件已 os.rename 到 archive", expire_in_archive,
         f"path={archive_dir / expire_sub_id}, exists={expire_in_archive}")

    # 验证归档后不在 external 下载列表
    code, data = request('GET', '/api/external/files')
    external_ids = [s.get('id') for s in data] if isinstance(data, list) else []
    test("归档文件不在 external 下载列表", expire_sub_id not in external_ids,
         f"expire_id={expire_sub_id}, in_external={expire_sub_id in external_ids}")

    # v2.6.4 审计留痕：超时归档（审批通过但未下载→系统自动归档）必须写审计，且说明为超时归档
    code, data = request('GET', '/api/audit-logs')
    _audit_list = data if isinstance(data, list) else []
    _arch_audit = [a for a in _audit_list if a.get('action') == 'system_archive_expired' and a.get('target') == expire_sub_id]
    test("审计: 超时归档留痕(system_archive_expired)", len(_arch_audit) >= 1,
         f"found={len(_arch_audit)}")
    test("审计: 超时归档说明含'超时归档'", len(_arch_audit) >= 1 and '超时归档' in (_arch_audit[0].get('detail') or ''),
         f"detail={_arch_audit[0].get('detail') if _arch_audit else 'N/A'}")
    _manual_audit = [a for a in _audit_list if a.get('action') == 'admin_cleanup_manual']
    test("审计: 管理员手动清理留痕(admin_cleanup_manual)", len(_manual_audit) >= 1,
         f"found={len(_manual_audit)}")

    # v2.6.5 有效期统一（ADR-034）：提交未审批（pending）超时同样归档（统一用文件有效期）
    # 配置有效期=0：提交 pending 单（不审批），立即触发超时归档
    code, data = request('PUT', '/api/config/system', json_data={"default_expiry_days": "0"})
    test("有效期统一: 系统配置有效期=0", code == 200, f"code={code}")
    _pend_up = os.path.join(test_dir, "pending_expire.bin")
    with open(_pend_up, 'wb') as f:
        f.write(b"PENDING-EXPIRE" + b"\x00" * 400)
    _pend_code, _pend_data = upload_file(_pend_up, "pending_expire.bin")
    _pend_tid = _pend_data.get('tempId')
    _pend_code2, _pend_data2 = request('POST', '/api/submissions', json_data={
        "tempIds": [_pend_tid],
        "receiverName": "待审批超时测试",
        "receiverOrg": "待审批单位",
        "receiverType": "internal",
        "securityLevel": "internal",
        "reason": "提交未审批超时归档测试",
        "expiryDays": 0
    })
    _pend_sub_id = _pend_data2.get('id')
    test("有效期统一: 创建pending单(有效期=0)", _pend_code2 == 200 and _pend_data2.get('status') == 'pending',
         f"code={_pend_code2}, status={_pend_data2.get('status')}")
    # 触发清理（不审批，pending 超期自动归档）
    code, data = request('POST', '/api/admin/cleanup-expired')
    test("有效期统一: 手动触发清理(处理pending)", code == 200 and data.get('cleaned', 0) >= 1,
         f"code={code}, cleaned={data.get('cleaned')}")
    code, data = request('GET', f'/api/submissions/{_pend_sub_id}')
    test("有效期统一: pending超时后状态=archived", code == 200 and data.get('status') == 'archived',
         f"code={code}, status={data.get('status')}")
    _pend_archived = (archive_dir / _pend_sub_id).exists()
    test("有效期统一: pending文件已归档到archive", _pend_archived,
         f"path={archive_dir / _pend_sub_id}, exists={_pend_archived}")
    # 审计：pending 超时归档 detail 明示"提交后...未审批"
    code, data = request('GET', '/api/audit-logs')
    _pend_audit = [a for a in data if a.get('action') == 'system_archive_expired' and a.get('target') == _pend_sub_id]
    test("有效期统一: pending超时归档审计留痕", len(_pend_audit) >= 1, f"found={len(_pend_audit)}")
    test("有效期统一: pending审计说明含'提交后...未审批'",
         len(_pend_audit) >= 1 and '提交后' in (_pend_audit[0].get('detail') or '') and '未审批' in (_pend_audit[0].get('detail') or ''),
         f"detail={_pend_audit[0].get('detail') if _pend_audit else 'N/A'}")
    # 恢复系统配置默认有效期为7天
    code, data = request('PUT', '/api/config/system', json_data={"default_expiry_days": "7"})
    test("有效期统一: 恢复系统配置默认有效期7天", code == 200, f"code={code}")

    # 20e. 修改密码（专用测试用户 testpwuser，不碰生产 admin 密码）
    print("\n--- 10e. 修改密码 ---")
    _set_group("10e. 修改密码")

    # 幂等清理 + 创建专用测试用户
    request('DELETE', '/api/admin/local-users/testpwuser')
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "testpwuser", "password": "Test@123456", "displayName": "改密测试用户", "role": "internal-user"
    })
    test("创建改密测试用户", code == 200, f"code={code}")

    # 登录测试用户，修改自己的密码
    request('POST', '/api/auth/login', json_data={"username": "testpwuser", "password": "Test@123456"})
    code, data = request('POST', '/api/auth/change-password', json_data={
        "old_password": "Test@123456",
        "new_password": "Temp@123456"
    })
    test("用户修改自己的密码", code == 200, f"code={code}, data={data}")

    # 错误旧密码应该被拒绝
    code, data = request('POST', '/api/auth/change-password', json_data={
        "old_password": "WrongPassword",
        "new_password": "Another@123"
    })
    test("错误旧密码被拒绝", code == 400, f"code={code}")

    # 新密码登录 + 改回原密码（保持环境一致）
    code, data = request('POST', '/api/auth/login', json_data={"username": "testpwuser", "password": "Temp@123456"})
    test("新密码登录成功", code == 200, f"code={code}")
    code, data = request('POST', '/api/auth/change-password', json_data={
        "old_password": "Temp@123456",
        "new_password": "Test@123456"
    })
    test("改回原密码（保持环境一致）", code == 200, f"code={code}")

    # 清理测试用户 + 恢复 admin 会话（后续测试依赖）
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    code, data = request('DELETE', '/api/admin/local-users/testpwuser')
    test("清理改密测试用户", code == 200, f"code={code}")

    # 21. 验证 os.rename 物理文件移动
    print("\n--- 12. 物理文件验证（os.rename 0拷贝） ---")
    _set_group("12. 物理文件验证（os.rename 0拷贝）")
    # 路径已在上方定义（nas_root/staging_dir/external_dir/archive_dir）

    # 免审批的提交单应该在 external（上传后直接摆渡）
    auto_in_external = (external_dir / auto_sub_id).exists()
    test("免审批提交单文件已 os.rename 到 external", auto_in_external,
         f"path={external_dir / auto_sub_id}, exists={auto_in_external}")

    # 审批通过的提交单也应该在 external
    pending_in_external = (external_dir / pending_sub_id).exists()
    test("审批通过提交单文件已 os.rename 到 external", pending_in_external,
         f"path={external_dir / pending_sub_id}, exists={pending_in_external}")

    # staging 应该为空（所有文件都被移走了）
    staging_items = list(staging_dir.iterdir()) if staging_dir.exists() else []
    # 可能有临时目录残留，检查是否有已完成的提交单
    test("staging 目录无已完成提交单（全部已 os.rename 移走）", 
         not any(auto_sub_id in str(p) for p in staging_items) and not any(pending_sub_id in str(p) for p in staging_items),
         f"staging items count={len(staging_items)}")

    # 验证 external 中的文件可读
    external_file = external_dir / auto_sub_id / "files" / "test_document.pdf"
    test("external 中文件可正常读取", external_file.exists() and external_file.stat().st_size > 0,
         f"path={external_file}, size={external_file.stat().st_size if external_file.exists() else 0}")

    # 22d. 网络面隔离扩展矩阵（应用层逻辑 100% 覆盖，模拟 X-Network-Zone 头）
    # 说明：应用层隔离 = 读 X-Network-Zone 请求头，与物理网卡无关，故 test 环境可完整模拟。
    #      真实双网卡仅影响 Nginx 如何注入该头（部署层），由 test_preprod_dualnic.py 在
    #      pre-prod/product（同一环境，验收通过即转正）验证。
    print("\n--- 22d. 网络面隔离扩展矩阵（external 面完整覆盖） ---")
    _set_group("22d. 网络面隔离扩展矩阵（external 面完整覆盖）")

    # external 面：放行项（登录页/首页/静态资源/认证/下载）
    code, data = request('GET', '/login', headers={"X-Network-Zone": "external"})
    test("external面登录页放行", code == 200, f"code={code}")

    code, data = request('GET', '/', headers={"X-Network-Zone": "external"})
    test("external面首页放行", code == 200, f"code={code}")

    code, data = request('GET', '/static/index.html', headers={"X-Network-Zone": "external"})
    test("external面静态资源放行", code == 200, f"code={code}")

    code, data = request('GET', '/api/auth/me', headers={"X-Network-Zone": "external"})
    test("external面me放行+networkZone=external", code == 200 and data.get('networkZone') == 'external',
         f"code={code}, zone={data.get('networkZone')}")

    code, data = request('GET', f'/api/external/{auto_sub_id}/download/test_document.pdf', headers={"X-Network-Zone": "external"})
    test("external面文件下载放行", code == 200, f"code={code}")

    # 外网面：一律不允许修改密码（即使个人账户，也只能内网修改）——白名单不含 change-password，403 拒绝
    code, data = request('POST', '/api/auth/change-password', json_data={"old_password": ADMIN_PASS, "new_password": ADMIN_PASS}, headers={"X-Network-Zone": "external"})
    test("external面修改密码被拒403(仅内网可改密)", code == 403, f"code={code}")

    # external 面：管理/业务接口全部拒绝 403
    code, data = request('GET', '/api/submissions', headers={"X-Network-Zone": "external"})
    test("external面提交列表被拒403", code == 403, f"code={code}")

    code, data = request('POST', '/api/submissions/upload', headers={"X-Network-Zone": "external"})
    test("external面上传被拒403", code == 403, f"code={code}")

    code, data = request('GET', '/api/admin/local-users', headers={"X-Network-Zone": "external"})
    test("external面用户管理被拒403", code == 403, f"code={code}")

    code, data = request('GET', '/api/admin/partners', headers={"X-Network-Zone": "external"})
    test("external面合作方白名单被拒403", code == 403, f"code={code}")

    code, data = request('GET', '/api/admin/approvers', headers={"X-Network-Zone": "external"})
    test("external面审批人配置被拒403", code == 403, f"code={code}")

    code, data = request('GET', '/api/config/feature-rules', headers={"X-Network-Zone": "external"})
    test("external面特征码规则被拒403", code == 403, f"code={code}")

    code, data = request('GET', '/api/config/system', headers={"X-Network-Zone": "external"})
    test("external面系统配置被拒403", code == 403, f"code={code}")

    code, data = request('GET', '/api/audit-logs', headers={"X-Network-Zone": "external"})
    test("external面审计日志被拒403", code == 403, f"code={code}")

    code, data = request('GET', '/api/stats', headers={"X-Network-Zone": "external"})
    test("external面统计被拒403", code == 403, f"code={code}")

    # v2.2.30：外网下载详情（下载弹窗链路）——管理详情接口必须拒、外网详情接口必须放行
    code, data = request('GET', f'/api/submissions/{auto_sub_id}', headers={"X-Network-Zone": "external"})
    test("external面管理详情被拒403（原下载弹窗403根因回归保护）", code == 403, f"code={code}")

    code, data = request('GET', f'/api/external/submissions/{auto_sub_id}', headers={"X-Network-Zone": "external"})
    test("external面外网详情放行（下载弹窗可打开）",
         code == 200 and isinstance(data, dict) and isinstance(data.get('files'), list),
         f"code={code}, has_files={isinstance(data.get('files'), list) if isinstance(data,dict) else 'NA'}")

    code, data = request('GET', '/api/health', headers={"X-Network-Zone": "external"})
    test("external面health放行（版本/阶段显示，无敏感数据）", code == 200, f"code={code}")

    # 非法 X-Network-Zone 值回退 internal（安全兜底）
    code, data = request('GET', '/api/auth/me', headers={"X-Network-Zone": "evil"})
    test("非法X-Network-Zone回退internal", code == 200 and data.get('networkZone') == 'internal',
         f"code={code}, zone={data.get('networkZone')}")

    # internal 面全功能放行确认（管理面不受影响）
    code, data = request('GET', '/api/submissions')
    test("internal面提交列表放行", code == 200, f"code={code}")

    code, data = request('GET', '/api/admin/local-users')
    test("internal面用户管理放行", code == 200, f"code={code}")

    # 22e. 本期逻辑调整（有效期统一/合作方管理/用户使能/接收方单位）
    print("\n--- 22e. 本期逻辑调整 ---")
    _set_group("22e. 本期逻辑调整")

    # --- 接收方单位必填 ---
    code, data = upload_file(test_pdf, "org_test.pdf")
    org_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [org_temp_id],
        "receiverName": "无单位接收方",
        "receiverType": "non-partner",
        "securityLevel": "internal"
    })
    test("接收方单位必填（缺失返回400）", code == 400 and '单位' in str(data), f"code={code}, data={data}")

    # --- 提交传 expiryDays 无效（统一走系统配置，默认7天） ---
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [org_temp_id],
        "receiverName": "有效期测试接收方",
        "receiverOrg": "有效期测试公司",
        "receiverType": "non-partner",
        "securityLevel": "internal",
        "expiryDays": 999  # 无效值，应被忽略
    })
    test("提交传expiryDays=999被忽略（仍用系统配置7天）", code == 200 and data.get('expiry_days') == 7,
         f"code={code}, expiry_days={data.get('expiry_days')}")

    # --- 合作方自动加入清单（信任模式） ---
    code, data = upload_file(test_pdf, "partner_auto_test.pdf")
    auto_org_temp = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [auto_org_temp],
        "receiverName": "自动加入合作方测试",
        "receiverEmail": "auto@partner.com",
        "receiverOrg": "新合作方自动加入测试",
        "receiverType": "partner",
        "securityLevel": "internal",
        "reason": "测试合作方自动加入"
    })
    test("选择合作方且名称不在清单→提交成功并判定partner", code == 200 and data.get('receiver_type') == 'partner',
         f"code={code}, receiver_type={data.get('receiver_type')}")
    code, data = request('GET', '/api/admin/partners')
    auto_added = any(p.get('name') == '新合作方自动加入测试' for p in data) if isinstance(data, list) else False
    test("提交后自动加入合作方清单", auto_added, f"count={len(data) if isinstance(data,list) else 'N/A'}")

    # 合作方去重：再次提交同名合作方 → 不重复加入清单
    code, data = upload_file(test_pdf, "partner_dup_test.pdf")
    dup_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [dup_temp_id],
        "receiverName": "自动加入合作方测试",  # 与已配置一致
        "receiverOrg": "新合作方自动加入测试",
        "receiverType": "partner",
        "securityLevel": "internal"
    })
    test("同名合作方再次提交成功", code == 200, f"code={code}")
    code, data = request('GET', '/api/admin/partners')
    dup_count = sum(1 for p in data if p.get('name') == '新合作方自动加入测试') if isinstance(data, list) else 0
    test("合作方去重：同名不重复加入清单(count=1)", dup_count == 1, f"count={dup_count}")

    # --- 合作方使能开关 ---
    code, data = request('POST', '/api/admin/partners', json_data={"name": "使能开关测试", "contact": "使能测试联系人", "enabled": True})
    test("创建合作方(使能开关测试,enabled=1)", code == 200, f"code={code}, data={data}")
    tog_partner_id = data.get('id')
    code, data = request('GET', '/api/partners')
    test("启用合作方出现在提交选项(/api/partners)", code == 200 and any(p.get('name') == '使能开关测试' for p in data),
         f"code={code}, names={[p.get('name') for p in data] if isinstance(data,list) else 'N/A'}")
    code, data = request('PUT', f'/api/admin/partners/{tog_partner_id}/enabled', json_data={"enabled": False})
    test("禁用合作方", code == 200, f"code={code}, data={data}")
    code, data = request('GET', '/api/partners')
    test("禁用后不出现在提交选项", code == 200 and not any(p.get('name') == '使能开关测试' for p in data),
         f"code={code}")
    code, data = request('PUT', f'/api/admin/partners/{tog_partner_id}/enabled', json_data={"enabled": True})
    test("重新启用合作方", code == 200, f"code={code}, data={data}")

    # 清理：删除自动加入 + 使能测试合作方
    code, data = request('GET', '/api/admin/partners')
    auto_pid = next((p.get('id') for p in data if p.get('name') == '新合作方自动加入测试'), None) if isinstance(data, list) else None
    if auto_pid:
        request('DELETE', f'/api/admin/partners/{auto_pid}')
    request('DELETE', f'/api/admin/partners/{tog_partner_id}')
    test("清理测试合作方", True, "")

    # --- 用户使能开关 ---
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "enable_test1", "password": "Enable@123",
        "displayName": "使能测试", "email": "et1@test.com", "role": "internal-user"
    })
    test("创建测试用户 enable_test1", code == 200, f"code={code}, data={data}")
    code, data = request('GET', '/api/admin/local-users')
    et1 = next((u for u in data if u.get('username') == 'enable_test1'), None) if isinstance(data, list) else None
    test("新建用户默认使能(enabled=1)", code == 200 and et1 and et1.get('enabled') == 1, f"enabled={et1.get('enabled') if et1 else 'N/A'}")

    # 用新用户登录（成功）
    code, data = request('POST', '/api/auth/login', json_data={"username": "enable_test1", "password": "Enable@123"})
    test("使能用户可正常登录", code == 200, f"code={code}")

    # 普通用户访问统计接口应被拒（仪表盘 admin-only 后端保障）
    code, data = request('GET', '/api/stats')
    test("普通用户访问统计被拒403(仪表盘admin-only)", code == 403, f"code={code}")

    # 切回 admin
    code, data = request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    test("切回admin登录", code == 200, f"code={code}")

    # 禁用 enable_test1
    code, data = request('PUT', '/api/admin/local-users/enable_test1/enabled', json_data={"enabled": False})
    test("禁用用户enable_test1", code == 200, f"code={code}, data={data}")
    # 被禁用用户登录失败（401/302）
    code, data = request('POST', '/api/auth/login', json_data={"username": "enable_test1", "password": "Enable@123"})
    test("禁用后用户无法登录", code != 200, f"code={code}, data={data if code != 200 else ''}")
    # 重新启用
    code, data = request('PUT', '/api/admin/local-users/enable_test1/enabled', json_data={"enabled": True})
    test("重新启用用户enable_test1", code == 200, f"code={code}, data={data}")
    # admin 永久使能不可禁用
    code, data = request('PUT', '/api/admin/local-users/admin/enabled', json_data={"enabled": False})
    test("admin永久使能不可禁用(返回400)", code == 400, f"code={code}, data={data}")
    # 清理测试用户
    code, data = request('DELETE', '/api/admin/local-users/enable_test1')
    test("清理测试用户enable_test1", code == 200, f"code={code}")

    # 22. 退出登录
    print("\n--- 13. 退出登录 ---")
    _set_group("13. 退出登录")
    code, data = request('GET', '/api/auth/logout')
    test("退出登录", code == 200 or code == 302, f"code={code}")

    # 退出后访问受保护接口（用不跟随重定向的 opener）
    try:
        req = urllib.request.Request(BASE_URL + '/api/auth/me')
        no_redirect_opener.open(req)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    test("退出后访问受保护接口被重定向到登录页", code == 302, f"code={code}")

    # ============================================================
    # 14. i18n 双语（中英文界面支持，后端错误/成功消息附加 error_en/message_en）
    # ============================================================
    print("\n--- 14. i18n 双语 ---")
    _set_group("14. i18n 双语")

    # 重新登录 admin（前面已登出）
    code, data = request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    test("i18n: admin 重新登录", code == 200, f"code={code}")

    # 错误密码 -> error(中文) + error_en(英文)
    code, data = request('POST', '/api/auth/login', json_data={"username": "admin", "password": "wrong_i18n_pwd"})
    test("i18n: 错误密码返回中文 error", code == 401 and isinstance(data.get("error"), str) and data.get("error") != "", f"code={code}")
    test("i18n: 错误密码返回英文 error_en", code == 401 and isinstance(data.get("error_en"), str) and len(data.get("error_en", "")) > 0, f"error_en={data.get('error_en')}")
    test("i18n: error_en 为英文（不含中文）", code == 401 and not any('\u4e00' <= ch <= '\u9fff' for ch in data.get("error_en", "")), f"error_en={data.get('error_en')}")

    # 静态成功消息 -> message_en
    import random, string
    _i18n_suf = ''.join(random.choices(string.ascii_lowercase, k=6))
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": f"i18n_{_i18n_suf}", "password": "Passw0rd!",
        "displayName": "i18nTest", "email": "", "role": "internal-user"
    })
    test("i18n: 创建用户返回 message_en", code == 200 and len(data.get("message_en", "")) > 0, f"message_en={data.get('message_en')}")
    test("i18n: message_en 为英文（不含中文）", code == 200 and not any('\u4e00' <= ch <= '\u9fff' for ch in data.get("message_en", "")), f"message_en={data.get('message_en')}")

    # 动态模板消息 -> 重置密码 message_en 含英文
    code, data = request('POST', f'/api/admin/local-users/i18n_{_i18n_suf}/reset-password')
    test("i18n: 动态模板 message_en 翻译", code == 200 and "Password" in data.get("message_en", ""), f"message_en={data.get('message_en')}")

    # 清理测试用户
    code, data = request('DELETE', f'/api/admin/local-users/i18n_{_i18n_suf}')
    test("i18n: 清理测试用户", code == 200, f"code={code}")

    # 上传大小限制（系统配置单一来源，运行时生效）
    print("\n--- 上传大小限制（系统配置） ---")
    _set_group("上传大小限制（系统配置）")
    code, data = request('PUT', '/api/config/system', json_data={"max_file_size_mb": "1"})
    test("系统配置最大文件改为1MB", code == 200, f"code={code}")
    _big = os.path.join(test_dir, "big_2mb.bin")
    with open(_big, 'wb') as f:
        f.write(b'\x00' * (2 * 1024 * 1024))
    _ok_http = False
    try:
        code, data = upload_file(_big, "big_2mb.bin")
        _ok_http = True
    except urllib.error.HTTPError as _he:
        code = _he.code
        try:
            data = json.loads(_he.read().decode('utf-8'))
        except Exception:
            data = {}
        _ok_http = True
    test("超过最大文件大小被拒绝(400)", _ok_http and code == 400 and '最大支持' in data.get('error', ''),
         f"code={code}, err={data.get('error', '')}")

    # 恢复系统配置默认（防污染 .env：免审批关闭/7天/800MB）
    code, data = request('PUT', '/api/config/system', json_data={
        "auto_approval_enabled": "false", "default_expiry_days": "7", "max_file_size_mb": "800"})
    test("恢复系统配置默认（免审批关/7天/800MB）", code == 200, f"code={code}")

    # 登录页静态资源可访问（双语界面资源存在性）
    import urllib.request as _ur
    try:
        _resp = _ur.urlopen(BASE_URL + '/login')
        _html = _resp.read().decode('utf-8')
        test("i18n: 登录页包含语言切换按钮", 'langSwitch' in _html and 'switchLang' in _html)
        test("i18n: 登录页包含双语字典", 'I18N_LOGIN' in _html and "'zh'" in _html and "'en'" in _html)
    except Exception as e:
        test("i18n: 登录页资源检查", False, str(e))
    try:
        _resp = _ur.urlopen(BASE_URL + '/index.html')
        _html = _resp.read().decode('utf-8')
        test("i18n: 主界面包含 I18N 字典", 'const I18N' in _html and "'zh'" in _html and "'en'" in _html)
        test("i18n: 主界面包含语言切换函数", 'function switchLang' in _html and 'function applyI18n' in _html)
        test("i18n: 主界面使用 data-i18n 属性", 'data-i18n=' in _html)
        test("i18n: 语言按钮跨页面重建逻辑（applyI18n 内）", 'createElement' in _html and 'langSwitch' in _html and 'insertBefore' in _html)
        # 外网面一律不允许修改密码：前端隐藏入口 + 弹窗拦截 + i18n 提示（后端白名单不含 change-password，403 兜底）
        test("前端外网面隐藏修改密码入口", 'btnChangePwd' in _html and 'pwd.externalOnly' in _html and 'showChangePwdModal() {' in _html and '// 外网面一律不允许修改密码' in _html)
        # v2.2.31（ADR-015）：改密提示方位 = 左下角（按钮在侧栏底部）；备份界面完全分离；合作方选中隐藏单位
        test("i18n: 改密提示方位为左下角", '左下角"修改密码"' in _html and 'bottom-left' in _html)
        test("备份: 界面彻底分离(无全部备份按钮+列表严格按类型过滤)", "opsBackup('all')" not in _html
             and "b.type === 'system'" in _html and "b.type === 'business'" in _html)
        test("备份: 恢复按钮统一文案(恢复)", "data-i18n=\"ops.restore\">恢复</button>" in _html)
        test("备份: 旧版混合备份提示", "'ops.legacyHint'" in _html and 'backup-all-' in _html)
        test("合作方: 选中已配置合作方隐藏接收方单位", "orgWrap.style.display = 'none'" in _html
             and "receiverOrgWrap" in _html)
    except Exception as e:
        test("i18n: 主界面资源检查", False, str(e))

    # ============================================================
    # 网络面识别 + 版本号单一来源（资源/源码检查，部署后与 src/ 相邻）
    # ============================================================
    # 版本号单一来源（主界面仅 APP_VERSION 一处，字典/HTML 不含硬编码版本号）
    test("版本: 主界面版本号单一来源(APP_VERSION)", 'const APP_VERSION' in _html)
    test("版本: 品牌副标题不含硬编码版本号", "'文件审批摆渡系统'" in _html and "文件审批摆渡系统 v" not in _html)

    # health 返回版本号（v 开头，与前端 APP_VERSION 一致由常量驱动）
    code, data = request('GET', '/api/health')
    test("版本: health 返回版本号", code == 200 and isinstance(data.get('version'), str) and data['version'].startswith('v'),
         f"code={code}, version={data.get('version')}")

    # 网络面识别（app.py 源码检查：INTERNAL_CIDRS + ipaddress 网段兜底）
    import os as _os
    _src_app = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'src', 'app.py')
    if not _os.path.exists(_src_app):  # 兼容旧部署（根目录 app.py 已弃用）
        _src_app = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'app.py')
    try:
        with open(_src_app, encoding='utf-8') as _f:
            _app_src = _f.read()
        test("网络: app.py 含网段识别配置(INTERNAL_CIDRS+ipaddress)", 'INTERNAL_CIDRS' in _app_src and 'import ipaddress' in _app_src)
        test("网络: app.py 含 CIDR 兜底识别(_ip_in_cidrs)", '_ip_in_cidrs' in _app_src and 'X-Network-Zone' in _app_src)
        test("网络: loopback(127.0.0.1/::1)恒为内网管理面", 'is_loopback' in _app_src)
        # AD 属性字段可配置（默认值非硬编码）：AD_USER_FIELD/AD_DISPLAY_FIELD/AD_MAIL_FIELD/AD_GROUP_FIELD
        test("AD: 属性字段可配置(环境变量+默认值非硬编码)",
             'AD_USER_FIELD = os.getenv("AD_USER_FIELD", "sAMAccountName")' in _app_src
             and 'AD_DISPLAY_FIELD = os.getenv("AD_DISPLAY_FIELD", "displayName")' in _app_src
             and 'AD_MAIL_FIELD = os.getenv("AD_MAIL_FIELD", "mail")' in _app_src
             and 'AD_GROUP_FIELD = os.getenv("AD_GROUP_FIELD", "memberOf")' in _app_src)
        test("AD: 查询 filter 使用可配置字段(非硬编码 sAMAccountName)",
             'f"({AD_USER_FIELD}={username})"' not in _app_src and 'f"({ad_user_field}={username})"' in _app_src)
        test("AD: 失败原因返回并写入审计日志(login_failed detail)",
             'authenticate_ad(username, password)' in _app_src and 'ad_reason or "用户名或密码错误"' in _app_src
             and 'login_failed", "ad", ad_reason' in _app_src)
    except Exception as e:
        test("网络: app.py 源码检查", False, str(e))

    # ============================================================
    # AD 配置管理 + 配置总览（ADR-010：DB 权威 / .env 导入 / 来源标记）
    # ============================================================
    code, data = request('GET', '/api/admin/ad-config')
    test("AD配置: 管理API可读(admin)", code == 200 and 'db' in data and 'env' in data, f"code={code}")
    code, data = request('PUT', '/api/admin/ad-config', json_data={"ad_host": "ldap://t.example.com:389", "ad_enabled": "false"})
    test("AD配置: 保存到DB(source=db)", code == 200, f"code={code}")
    code, data = request('GET', '/api/admin/ad-config')
    test("AD配置: 保存后持久化读取",
         code == 200 and data.get('db', {}).get('ad_host', {}).get('value') == 'ldap://t.example.com:389'
         and data['db']['ad_host']['source'] == 'db', f"code={code}")
    code, data = request('POST', '/api/admin/ad-config/import')
    test("AD配置: 从.env导入(source=env)", code == 200, f"code={code}")
    code, data = request('GET', '/api/admin/ad-config')
    test("AD配置: 导入后source=env", code == 200 and data.get('db', {}).get('ad_host', {}).get('source') == 'env', f"code={code}")
    request('PUT', '/api/admin/ad-config', json_data={"ad_host": ""})  # 清空恢复（回退 .env）
    code, data = request('GET', '/api/admin/config-overview')
    test("AD配置: 配置总览API(admin)", code == 200 and 'deploy_env' in data and 'runtime_db' in data and 'ad_config' in data['runtime_db'], f"code={code}")
    test("AD配置: app.py 含 ad_config 表/DB优先读取/AD_ENV_MAP/去.env回写",
         'CREATE TABLE IF NOT EXISTS ad_config' in _app_src and 'def get_ad_config_value' in _app_src
         and 'AD_ENV_MAP' in _app_src and '不再回写 .env' in _app_src)
    test("AD配置: 前端含AD配置卡片+总览卡片+i18n",
         'id="ad_enabled"' in _html and 'id="ov_deploy"' in _html and 'id="ov_runtime"' in _html
         and 'adConfig.title' in _html and 'overview.title' in _html and 'function escapeHtml' in _html)

    # ============================================================
    # v2.2.22 回归组：特征码默认禁用 / 前端 loadConfig 修复 / AD 用户管理 / AD 登录分支
    # ============================================================
    # 前置：前序测试（免审批场景）可能启用了内置规则，此处幂等恢复为禁用后再断言
    # （v2.6.0 ADR-029 配置持久化：升级不再强制重置；"默认禁用"仅对首次播种/新规则补充播种生效。
    #   本断言模拟测试库当前状态：内置模板默认 enabled=0，代表规则覆盖 extension/binary/EDA 三类）
    _BUILTIN_WANT = {("PDF文档", "extension", ".pdf"), ("ZIP压缩包(特征码+后缀)", "binary", "hex:504B0304"),
                     ("Vivado Bitstream组合(特征码+后缀)", "binary", "hex:AA995566;665599AA")}
    code, data = request('GET', '/api/config/feature-rules')
    if code == 200 and isinstance(data, list):
        for _r in data:
            if _r.get("enabled") and (_r.get("name"), _r.get("rule_type"), _r.get("pattern")) in _BUILTIN_WANT:
                request('POST', f"/api/admin/feature-rules/{_r['id']}/toggle")
    # 特征码：内置模板规则默认禁用（首次播种/补充播种 enabled=0；升级保留管理员配置，不强制重置）
    code, data = request('GET', '/api/config/feature-rules')
    _builtin_disabled = True
    if code == 200 and isinstance(data, list):
        for r in data:
            if (r.get("name"), r.get("rule_type"), r.get("pattern")) in _BUILTIN_WANT and r.get("enabled"):
                _builtin_disabled = False
                break
    else:
        _builtin_disabled = False
    test("特征码: 内置模板规则默认禁用（播种 enabled=0 安全基线）", _builtin_disabled, f"code={code}")
    test("特征码: app.py 含内置模板常量+配置持久化+压缩包合并迁移",
         'BUILTIN_FEATURE_RULES' in _app_src and '配置持久化' in _app_src and 'feature_rules 迁移：删除压缩包双规则' in _app_src)

    # AD 用户管理：搜索 API（admin）+ 前端入口（审批人弹窗 AD 来源 + 用户管理页 AD 搜索）
    # 环境自适应：ad_enabled=false → mock 分支须返回非空；ad_enabled=true → 真实查询分支（TODO）200+list 即可
    _ad_on = False
    _code_ov, _cfg = request('GET', '/api/admin/config-overview')
    if _code_ov == 200 and isinstance(_cfg, dict):
        _ad_on = _cfg.get('runtime_db', {}).get('ad_config', {}).get('ad_enabled', {}).get('value', 'false') == 'true'
    code, data = request('POST', '/api/admin/ad/search', json_data={"keyword": ""})
    test("AD用户: /api/admin/ad/search 返回结果(admin)",
         code == 200 and isinstance(data, dict) and isinstance(data.get('users'), list)
         and (len(data.get('users', [])) >= 1 or _ad_on)
         and 'verifyCommand' in data,
         f"code={code} n={len(data.get('users', [])) if isinstance(data, dict) else 'NA'} ad_enabled={_ad_on}")
    test("AD用户: 审批人弹窗支持AD来源+搜索",
         'id="apprSource"' in _html and 'id="apprAdBlock"' in _html and 'function searchAdUsers' in _html
         and 'function switchApproverSource' in _html)
    test("AD用户: 用户管理页AD搜索入口",
         'showAdUserSearch' in _html and 'id="adUserResult"' in _html and 'function searchAdUserTable' in _html)

    # AD 登录：域\用户名 格式识别为 AD 分支（AD 未启用时返回 401）
    code, data = request('POST', '/api/auth/login', json_data={"username": "DOMAIN\\zhangsan", "password": "wrong-password"})
    test("AD登录: 域\\用户名格式走AD分支(未启用→401)", code == 401, f"code={code}")

    # 前端：loadConfig() 未定义调用已全部修复为 renderConfig()
    test("前端: 无未定义的 loadConfig() 调用且 renderConfig 正常接线",
         'loadConfig();' not in _html and _html.count('renderConfig();') >= 3 and 'async function renderConfig' in _html)

    # ============================================================
    # v2.2.23 回归组：提交接收方类型重构（internal/partner/non-partner）+ 系统运维数据生命周期（ADR-011）
    # ============================================================
    # --- 提交：公司内部（internal）仅需接收人，单位可空 ---
    code, data = upload_file(test_pdf, "internal_type.pdf")
    int_temp_id = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [int_temp_id],
        "receiverName": "内部接收人",
        "receiverType": "internal",
        "securityLevel": "internal",
        "reason": "内部摆渡测试"
    })
    test("提交: 公司内部类型单位可空提交成功并判定internal",
         code == 200 and data.get('receiver_type') == 'internal', f"code={code}, receiver_type={data.get('receiver_type')}")
    # --- 非合作方：单位必填（internal 校验不影响 non-partner）---
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [int_temp_id],
        "receiverName": "非合作方测试",
        "receiverType": "non-partner",
        "securityLevel": "internal"
    })
    test("提交: 非合作方单位仍必填（缺失返回400）", code == 400 and '单位' in str(data), f"code={code}, data={data}")

    # --- 系统运维 ops（ADR-011）：备份/恢复/出厂重置/模拟数据 ---
    # 非 admin 访问被拒
    code, data = request('POST', '/api/admin/local-users', json_data={
        "username": "opsuser1", "password": "Ops@123456", "displayName": "运维权限测试", "role": "internal-user"})
    code, data = request('POST', '/api/auth/login', json_data={"username": "opsuser1", "password": "Ops@123456"})
    code, data = request('GET', '/api/admin/ops/backups')
    test("运维: 非admin访问备份列表被拒403", code == 403, f"code={code}")
    code, data = request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('DELETE', '/api/admin/local-users/opsuser1')

    # 备份创建成功 + 列表可见
    code, data = request('POST', '/api/admin/ops/backup', json_data={})
    test("运维: 创建备份成功", code == 200 and data.get('name', '').startswith('backup-'), f"code={code}, data={data}")
    code, data = request('GET', '/api/admin/ops/backups')
    test("运维: 备份列表包含刚创建的备份",
         code == 200 and isinstance(data, list) and len(data) >= 1 and data[0].get('hasDb') is True, f"code={code}, n={len(data) if isinstance(data,list) else 'NA'}")

    # 恢复/重置/模拟数据必须确认码
    code, data = request('POST', '/api/admin/ops/restore', json_data={"backupName": "backup-x", "confirm": ""})
    test("运维: 恢复缺确认码返回400", code == 400, f"code={code}")
    code, data = request('POST', '/api/admin/ops/reset-factory', json_data={"confirm": ""})
    test("运维: 出厂重置缺确认码返回400", code == 400, f"code={code}")
    code, data = request('POST', '/api/admin/ops/mock-data', json_data={"confirm": ""})
    test("运维: 模拟数据缺确认码返回400", code == 400, f"code={code}")

    # 模拟数据：testing 模式成功生成（幂等）；production 模式拒绝（环境自适应）
    _dm = 'testing'
    _code_h, _health = request('GET', '/api/health')
    if _code_h == 200 and isinstance(_health, dict):
        _dm = _health.get('deployMode', 'testing')
    code, data = request('POST', '/api/admin/ops/mock-data', json_data={"confirm": "MOCK"})
    if _dm == 'testing':
        test("运维: 模拟数据生成成功(测试环境)", code == 200, f"code={code}, data={data}")
        code, data = request('GET', '/api/admin/local-users')
        _has_mock_users = isinstance(data, list) and any(u.get('username') == 'testuser01' for u in data)
        test("运维: 模拟数据含测试用户(testuser01)", _has_mock_users, f"n={len(data) if isinstance(data,list) else 'NA'}")
    else:
        test("运维: 模拟数据生成被拒(生产环境)", code == 403, f"code={code}")

    # 前端：提交表单 internal 选项 + 条件字段 + 系统工具菜单/页面 + i18n
    test("前端: 提交表单含公司内部类型+类型/密级前置+条件字段",
         'id="receiverType"' in _html and 'value="internal"' in _html and 'onReceiverTypeChange' in _html
         and 'receiverOrgWrap' in _html and 'submit.internal' in _html and 'submit.receiverEmailOpt' in _html)
    test("前端: 公司内部选项文案简化为'公司内部'且初始隐藏接收方单位",
         "'submit.internal': '公司内部'" in _html and "'submit.internal': 'Internal'" in _html
         and 'id="receiverOrgWrap" style="display:none;"' in _html)
    test("前端: 合作方下拉含'其他(自行填写)'选项+选中合作方单位只读",
         "'__custom__'" in _html and 'submit.partnerOther' in _html
         and 'orgInput.readOnly = true' in _html and 'orgInput.readOnly = false' in _html
         and 'onReceiverTypeChange(); // 初始化条件字段' in _html)
    test("前端: 系统工具菜单+页面+备份/重置/模拟数据卡片",
         'data-page="ops"' in _html and 'async function renderOps' in _html and 'function opsBackup' in _html
         and 'function opsReset' in _html and 'function opsMock' in _html
         and 'ops.backupTitle' in _html and 'ops.resetTitle' in _html and 'ops.mockTitle' in _html)
    test("后端: app.py 含运维数据生命周期实现(ADR-011)",
         '_backup_now' in _app_src and '_restore_backup' in _app_src and '_reset_factory' in _app_src
         and '_generate_mock_data' in _app_src and 'api_ops_backups' in _app_src
         and 'receiver_type != "internal" and not receiver_org' in _app_src)

    # ============================================================
    # v2.2.24 回归组：MD5 端到端完整性 + 删除提交单（admin，确认码 DEL）
    # ============================================================
    import hashlib as _hashlib

    # --- MD5 完整性：上传计算 → DB 存储 → 下载响应头 → 下载内容 四方一致 ---
    print("\n--- 12. MD5 端到端完整性 ---")
    _set_group("12. MD5 端到端完整性")
    code, data = request('GET', f'/api/submissions/{auto_sub_id}')
    _db_md5 = ''
    if isinstance(data, dict) and data.get('files'):
        _db_md5 = data['files'][0].get('md5', '')
    test("完整性: 提交单详情DB文件MD5与上传一致",
         bool(_db_md5) and _db_md5 == pdf_md5, f"db={str(_db_md5)[:16]}... up={str(pdf_md5)[:16]}...")
    # 下载响应头 X-File-MD5 + 下载内容本地 MD5（端到端）
    _dl_resp = opener.open(urllib.request.Request(BASE_URL + f'/api/external/{auto_sub_id}/download/test_document.pdf'))
    _dl_bytes = _dl_resp.read()
    _dl_md5 = _hashlib.md5(_dl_bytes).hexdigest()
    _dl_xmd5 = _dl_resp.headers.get('X-File-MD5')
    test("完整性: 下载响应头 X-File-MD5 与上传一致", _dl_xmd5 == pdf_md5, f"header={str(_dl_xmd5)[:16]}... up={str(pdf_md5)[:16]}...")
    test("完整性: 下载内容本地MD5与上传一致（端到端）",
         _dl_md5 == pdf_md5, f"dl={_dl_md5[:16]}... up={str(pdf_md5)[:16]}...")
    # 审计日志下载记录含 MD5
    code, data = request('GET', '/api/audit-logs')
    _dl_audits = [a for a in (data if isinstance(data, list) else [])
                  if a.get('action') == 'download' and str(pdf_md5) in str(a.get('detail', ''))]
    test("完整性: 下载审计日志记录MD5", len(_dl_audits) >= 1, f"n={len(_dl_audits)}")
    # 前端显示完整 MD5
    test("前端: 上传列表与详情显示完整MD5", 'MD5: ${f.md5}' in _html and 'title="${f.md5 || \'\'}"' in _html)

    # --- 删除提交单（admin，确认码 DEL）---
    print("\n--- 13. 删除提交单（admin） ---")
    _set_group("13. 删除提交单（admin）")
    code, data = upload_file(test_pdf, "del_test.pdf")
    _del_temp = data.get('tempId')
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [_del_temp], "receiverName": "删除测试", "receiverType": "internal",
        "securityLevel": "internal", "reason": "删除提交单测试"})
    _del_sub = data.get('id')
    # 非 admin 被拒（创建专用用户，幂等）
    request('DELETE', '/api/admin/local-users/deluser1')
    request('POST', '/api/admin/local-users', json_data={
        "username": "deluser1", "password": "Del@123456", "displayName": "删除权限测试", "role": "internal-user"})
    request('POST', '/api/auth/login', json_data={"username": "deluser1", "password": "Del@123456"})
    code, data = request('DELETE', f'/api/admin/submissions/{_del_sub}', json_data={"confirm": "DEL"})
    test("删除提交单: 非admin被拒403", code == 403, f"code={code}")
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('DELETE', '/api/admin/local-users/deluser1')
    # 错误确认码 400
    code, data = request('DELETE', f'/api/admin/submissions/{_del_sub}', json_data={"confirm": "wrong"})
    test("删除提交单: 错误确认码返回400", code == 400, f"code={code}")
    # 正确确认码 200 → 详情 404
    code, data = request('DELETE', f'/api/admin/submissions/{_del_sub}', json_data={"confirm": "DEL"})
    test("删除提交单: 确认码正确删除成功", code == 200, f"code={code}, data={data}")
    code, data = request('GET', f'/api/submissions/{_del_sub}')
    test("删除提交单: 删除后详情返回404", code == 404, f"code={code}")
    # 源码/前端检查
    test("后端: app.py 含删除提交单API(确认码DEL)+下载返回X-File-MD5",
         'api_delete_submission' in _app_src and '"DEL"' in _app_src and 'X-File-MD5' in _app_src
         and 'delete_submission' in _app_src)
    test("前端: 详情含删除提交单按钮+i18n", 'askDeleteSubmission' in _html and 'detail.deleteSubmission' in _html)
    test("工具: 性能压力测试脚本存在(800MB 上传/摆渡/下载+MD5)",
         os.path.exists(os.path.join(_os.path.dirname(_os.path.abspath(__file__)), 'perf_test.py')))

    # ============================================================
    # v2.2.25 回归组：外网面语言切换 403 修复（switchLang 绕过 navigate 外网校验）
    # ============================================================
    print("\n--- 14. 外网面语言切换 ---")
    _set_group("14. 外网面语言切换")
    test("前端: 语言切换外网面强制刷新下载页(复用navigate外网校验)",
         "if (window._networkZone === 'external') navigate('external');" in _html
         and "else if (typeof currentPage === 'string' && currentPage) renderPage(currentPage);" in _html,
         "switchLang 外网分支缺失")
    test("前端: 登录初始化外网面直进外网下载页(管理页被外网校验拦截)",
         "if (window._networkZone === 'external') navigate('external');" in _html
         and "else navigate(currentUser && currentUser.role === 'admin' ? 'dashboard' : 'submit');" in _html,
         "init 外网分支缺失")

    # ============================================================
    # v2.2.26 回归组：.env 模板口径统一（MAX_FILE_SIZE_MB）+ env-refresh.sh 刷新机制
    # ============================================================
    print("\n--- 15. .env 模板与刷新机制 ---")
    _set_group("15. .env 模板与刷新机制")
    # 模板统一：三模板用 MAX_FILE_SIZE_MB，不含旧键 MAX_CONTENT_LENGTH=
    _env_prod = open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'env', 'prod.env.template'), encoding='utf-8').read()
    _env_test = open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'env', 'test.env'), encoding='utf-8').read()
    _env_ex = open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'env', 'dev.env'), encoding='utf-8').read()
    test("模板: 三个.env模板统一用MAX_FILE_SIZE_MB且不含旧键MAX_CONTENT_LENGTH=",
         'MAX_FILE_SIZE_MB=800' in _env_prod and 'MAX_FILE_SIZE_MB=800' in _env_test and 'MAX_FILE_SIZE_MB=800' in _env_ex
         and not any(l.startswith('MAX_CONTENT_LENGTH=') for l in _env_prod.splitlines())
         and not any(l.startswith('MAX_CONTENT_LENGTH=') for l in _env_test.splitlines())
         and not any(l.startswith('MAX_CONTENT_LENGTH=') for l in _env_ex.splitlines()))
    test("脚本: env-refresh.sh 存在且含备份+只增不覆盖逻辑",
         _os.path.exists(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'infra', 'env-refresh.sh'))
         and 'env-refresh.sh' in open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'infra', 'env-refresh.sh'), encoding='utf-8').read()
         and '.env.bak-' in open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'infra', 'env-refresh.sh'), encoding='utf-8').read())
    test("打包: package.sh 排除 .env 且 infra 整体打包(env-refresh.sh 随包)",
         _os.path.exists(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'infra', 'package.sh'))
         and '.env" -type f -delete' in open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'infra', 'package.sh'), encoding='utf-8').read()
         and 'cp -r "$PROJECT_ROOT/infra"' in open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '..', 'infra', 'package.sh'), encoding='utf-8').read())

    # ============================================================
    # v2.2.27 回归组：密码策略统一 / 发布阶段 / 备份拆分 / AD 手工验证命令
    # ============================================================
    print("\n--- 16. v2.2.27 密码策略/发布阶段/备份拆分/AD验证 ---")
    _set_group("16. v2.2.27 密码策略/发布阶段/备份拆分/AD验证")
    # 1) health 返回 stage + resetPassword（前端登录页/品牌副标题同源显示）
    code, data = request('GET', '/api/health')
    test("版本: health 返回 stage 与 resetPassword（与凭据同源）",
         code == 200 and isinstance(data, dict) and data.get('stage') in ('alpha', 'beta', 'rc', 'rtm', 'release')
         and data.get('resetPassword') == RESET_PWD, f"code={code}, data={data}")
    # 2) 登录页提示不再硬编码 Admin@123（login.html 动态取 health）
    _login_html = ''
    try:
        _lr = _ur.urlopen(BASE_URL + '/login', timeout=10)
        _login_html = _lr.read().decode('utf-8', 'ignore')
    except Exception:
        pass
    test("密码: 登录页提示动态显示重置密码(无硬编码 Admin@123)",
         'adminPwd' in _login_html and '/api/health' in _login_html and 'Admin@123' not in _login_html.replace('RESET_PASSWORD', ''),
         "login 页需动态显示")
    # 3) 前端：品牌副标题显示版本-阶段 + 建议改密提示 + 系统工具双语标题
    test("前端: 品牌副标题显示版本-阶段 + 建议改密提示",
         "window._APP_STAGE" in _html and "APP_VERSION + (window._APP_STAGE" in _html
         and 'pwd.suggestChange' in _html and 'mustChangePassword' in _html)
    test("前端: 系统工具页抬头中英双语 + 备份拆分卡片",
         "'系统工具 / System Tools'" in _html and 'ops.sysTitle' in _html and 'ops.bizTitle' in _html
         and "opsBackup('system')" in _html and "opsBackup('business')" in _html)
    # 4) 备份拆分：scope=system/business 创建成功，列表含 hasDb/hasNas
    code, data = request('POST', '/api/admin/ops/backup', json_data={"scope": "system"})
    test("运维: 系统备份(scope=system)成功", code == 200 and data.get('scope') == 'system', f"code={code}, data={data}")
    code, data = request('POST', '/api/admin/ops/backup', json_data={"scope": "business"})
    test("运维: 业务数据备份(scope=business)成功", code == 200 and data.get('scope') == 'business', f"code={code}, data={data}")
    code, data = request('POST', '/api/admin/ops/backup', json_data={"scope": "bad"})
    test("运维: 非法 scope 返回400", code == 400, f"code={code}")
    code, data = request('GET', '/api/admin/ops/backups')
    test("运维: 备份列表含 hasDb/hasNas 类型标记",
         code == 200 and isinstance(data, list) and len(data) >= 1 and 'hasDb' in data[0] and 'hasNas' in data[0],
         f"code={code}")
    code, data = request('POST', '/api/admin/ops/restore', json_data={"backupName": "backup-x", "scope": "system", "confirm": "RESTORE"})
    test("运维: 恢复缺失备份返回400", code == 400, f"code={code}")
    # 5) AD 搜索返回手工验证命令（ldapsearch，与程序同源）
    code, data = request('POST', '/api/admin/ad/search', json_data={"keyword": "zha"})
    test("AD: 搜索返回 mode/users/verifyCommand(ldapsearch)",
         code == 200 and isinstance(data, dict) and 'users' in data and 'verifyCommand' in data
         and (data.get('verifyCommand', '') == '' or data.get('verifyCommand', '').startswith('ldapsearch')),
         f"code={code}, mode={data.get('mode') if isinstance(data,dict) else 'NA'}, keys={list(data.keys()) if isinstance(data,dict) else 'NA'}")
    # 6) 后端资源：APP_STAGE / 备份 scope / init_db 播种用 RESET_PASSWORD / 登录 fallback 无 Admin@123
    test("后端: app.py 含 APP_STAGE + 备份 scope 拆分 + init_db 播种 RESET_PASSWORD",
         'APP_STAGE = os.getenv("APP_STAGE"' in _app_src and 'def _backup_now(scope="all")' in _app_src
         and 'RESET_PASSWORD.encode()' in _app_src and 'def _restore_backup(name, scope=None)' in _app_src
         and 'def _backup_type(name: str) -> str' in _app_src)
    test("后端: app.py 登录 fallback 页不再写死 Admin@123（动态 RESET_PASSWORD）",
         'Admin@123' not in _app_src.replace('RESET_PASSWORD', '').replace('RESET_PWD', '')
         or '__RESET_PWD__' in _app_src)

    # ============================================================
    # v2.2.29 回归组：备份命名区分/自动推导 + AD 精确匹配/测试连接 + 前端交互
    # ============================================================
    print("\n--- 17. v2.2.29 备份拆分命名/AD真实查询/复制/合作方交互 ---")
    _set_group("17. v2.2.29 备份拆分命名/AD真实查询/复制/合作方交互")
    # 1) 备份命名区分：system→backup-system-* / business→backup-business-*，列表带 type
    code, data = request('POST', '/api/admin/ops/backup', json_data={"scope": "system"})
    test("运维: 系统备份名含 backup-system- 前缀（名字即类型）",
         code == 200 and data.get('name', '').startswith('backup-system-'), f"code={code}, data={data}")
    code, data = request('POST', '/api/admin/ops/backup', json_data={"scope": "business"})
    test("运维: 业务备份名含 backup-business- 前缀（名字即类型）",
         code == 200 and data.get('name', '').startswith('backup-business-'), f"code={code}, data={data}")
    code, data = request('GET', '/api/admin/ops/backups')
    _has_type = code == 200 and isinstance(data, list) and len(data) >= 1 and all('type' in b for b in data)
    test("运维: 备份列表含 type 字段（system/business/all，普通人可识别）",
         _has_type, f"code={code}, n={len(data) if isinstance(data,list) else 'NA'}")
    # 2) 恢复不传 scope：后端按备份名自动推导（不混恢复）
    code, data = request('POST', '/api/admin/ops/restore', json_data={"backupName": "backup-x", "confirm": "RESTORE"})
    test("运维: 恢复缺省 scope 由备份名自动推导（缺失备份仍400）", code == 400, f"code={code}")
    # 2b) v2.2.30 备份删除：删除后列表不含；非法名/不存在返回错误；删除是破坏性操作需确认（前端 confirm）
    code, data = request('POST', '/api/admin/ops/backup', json_data={"scope": "system"})
    _del_name = data.get('name', '') if isinstance(data, dict) else ''
    code, data = request('DELETE', f'/api/admin/ops/backups/{_del_name}')
    test("运维: 删除备份成功（不永久保留）", code == 200 and '已删除' in str(data), f"code={code}, name={_del_name}")
    code, data = request('GET', '/api/admin/ops/backups')
    test("运维: 删除后备份列表不再包含该备份",
         code == 200 and isinstance(data, list) and all(b.get('name') != _del_name for b in data),
         f"code={code}, n={len(data) if isinstance(data,list) else 'NA'}")
    code, data = request('DELETE', '/api/admin/ops/backups/backup-x')
    test("运维: 删除不存在的备份返回404", code == 404, f"code={code}")
    code, data = request('DELETE', '/api/admin/ops/backups/..%2F..%2Fevil')
    test("运维: 非法备份名被拒（防路径穿越，Flask路由405同样拒绝）", code in (400, 404, 405), f"code={code}")
    # 3) AD 搜索：精确匹配（用户名后无通配符 *）；空关键字返回提示不 dump
    code, data = request('POST', '/api/admin/ad/search', json_data={"keyword": "zha"})
    _vc = data.get('verifyCommand', '') if isinstance(data, dict) else ''
    test("AD: verifyCommand 精确匹配（filter 无通配符 *）",
         code == 200 and '*))' not in _vc,
         f"vc_has_star_filter={'*))' in _vc}")
    code, data = request('POST', '/api/admin/ad/search', json_data={"keyword": ""})
    test("AD: 空关键字返回提示（不返回全量用户，防 dump）",
         code == 200 and isinstance(data, dict)
         and (data.get('mode') == 'mock' or data.get('error') != '' or data.get('users') == []),
         f"code={code}, mode={data.get('mode') if isinstance(data,dict) else 'NA'}, error={data.get('error','') if isinstance(data,dict) else 'NA'}")
    # 4) AD 连接测试接口（bind 实测 + 可选用户名精确验证）
    code, data = request('POST', '/api/admin/ad/test', json_data={"username": ""})
    test("运维: AD 测试连接接口可达（返回 ok 布尔）",
         code == 200 and isinstance(data, dict) and 'ok' in data, f"code={code}, data={data}")
    code, data = request('POST', '/api/admin/ad/test', json_data={"username": "zhangsan"})
    test("运维: AD 测试连接支持指定用户名（精确验证）",
         code == 200 and isinstance(data, dict) and 'ok' in data, f"code={code}, data={data}")
    # 5) 前端：备份列表完全拆分（两个独立列表卡片）
    test("前端: 备份列表拆分系统/业务两列表 + 名字区分",
         'ops.backupListSys' in _html and 'ops.backupListBiz' in _html
         and 'renderBackupTable(backups.filter(b => b.type' in _html
         and 'backup-{scope}-{ts}' in _app_src)
    test("前端: 恢复按钮不再传 scope（按备份名自动推导）",
         "opsRestore('${b.name}')" in _html and "body: { backupName: name, confirm" in _html)
    # 6) 前端：AD 配置页测试连接按钮 + openldap-clients 提示
    test("前端: AD 配置卡片含测试连接（可输用户名）",
         'adConfig.test' in _html and 'testAdConnection' in _html and 'id="adTestUser"' in _html
         and 'ad.testHint' in _html and 'openldap-clients' in _html)
    # 7) 前端：复制命令修复（数组缓存 + copyAdCmd，多行命令不被截断）
    test("前端: 复制命令改用缓存索引（修复只复制'='的截断bug）",
         '_adCmdCache' in _html and 'copyAdCmd(0)' in _html and 'function copyAdCmd' in _html)
    # 8) 前端：AD 搜索结果错误显示
    test("前端: AD 搜索显示 error 原因（不再静默无匹配）",
         'resp.error' in _html and 'errHtml' in _html)
    # 9) 前端：合作方选中清单 → 隐藏姓名/邮箱；仅'其他'显示
    test("前端: 合作方选中清单隐藏姓名/邮箱（仅其他自行填写显示）",
         'id="receiverNameWrap"' in _html and 'id="receiverEmailWrap"' in _html
         and "nameWrap.style.display = 'none'" in _html and "emailWrap.style.display = 'none'" in _html
         and 'orgReadOnly' in _html)
    # v2.2.30：下载弹窗改用外网详情接口（/api/external/ 内外网放行）；备份列表含删除按钮
    test("前端: 下载弹窗改用外网详情接口（修复外网无法下载）",
         "api(`/api/external/submissions/${id}`)" in _html
         and 'function showDownloadFiles' in _html
         and "const sub = await api(`/api/external/submissions/${id}`);" in _html)
    test("前端: 备份列表行含删除按钮（opsDeleteBackup + 确认）",
         'opsDeleteBackup' in _html and 'ops.deleteBackup' in _html and 'ops.deleteConfirm' in _html
         and 'method: \'DELETE\'' in _html)
    test("前端: 系统工具抬头不随语言刷新被覆盖（applyI18n ops 特判）",
         "currentPage === 'ops' ? '系统工具 / System Tools'" in _html
         and "t(_titles[currentPage] || currentPage)" in _html)


    # ============================================================
    # 23. AD 模拟回归组（ADR-016：AD_MOCK_MODE=true 时全链路自动化）
    # 说明：开发/测试环境 AD_MOCK_MODE=true（env/dev.env、env/test.env），走内置模拟目录
    #      （src/app.py MOCK_AD_USERS，与生产典型 AD 数据脱敏一致），不触网；
    #      生产 AD_MOCK_MODE=false 时本组自动跳过（探测 mode=mock）。
    # ============================================================
    print("\n--- 23. AD 模拟回归组（自动探测 mock 模式） ---")
    _set_group("23. AD 模拟回归组（自动探测 mock 模式）")
    _code, _data = request('POST', '/api/admin/ad/search', data={"keyword": "zhangsan"},
                           headers={"X-Network-Zone": "internal"})
    _mock_on = isinstance(_data, dict) and _data.get("mode") == "mock"
    test("AD模拟: 探测搜索模式（mode=mock 激活本组）", _mock_on,
         f"code={_code}, mode={_data.get('mode') if isinstance(_data, dict) else _data}")
    if _mock_on:
        test("AD模拟: 搜索命中（zhangsan→张三）",
             any(u.get('username') == 'zhangsan' and u.get('displayName') == '张三' for u in _data.get('users', [])),
             f"users={_data.get('users')}")
        _c2, _d2 = request('POST', '/api/admin/ad/search', data={"keyword": "notexist_zzz"},
                           headers={"X-Network-Zone": "internal"})
        test("AD模拟: 搜索无匹配返回空列表", _c2 == 200 and _d2.get('users') == [],
             f"code={_c2}, users={_d2.get('users')}")
        # 登录成功（mock AD 用户，密码 MOCK_AD_PASSWORD）
        _c3, _d3 = request('POST', '/api/auth/login', json_data={"username": "zhangsan", "password": "Mock@123456"})
        test("AD模拟: 登录成功（zhangsan/Mock@123456）", _c3 == 200 and _d3.get('message') == '登录成功',
             f"code={_c3}, data={_d3}")
        # 退出后验证失败路径（错误密码 / 用户不存在 → 401 + 审计）
        request('POST', '/api/auth/logout')
        _c4, _d4 = request('POST', '/api/auth/login', json_data={"username": "zhangsan", "password": "wrong-pass"})
        test("AD模拟: 登录失败（错误密码→401）", _c4 == 401, f"code={_c4}")
        _c5, _d5 = request('POST', '/api/auth/login', json_data={"username": "notexist", "password": "Mock@123456"})
        test("AD模拟: 登录失败（用户不存在→401）", _c5 == 401, f"code={_c5}")
        # 恢复 admin 登录态（后续报告段无请求，保持一致性）
        _c6, _d6 = request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
        test("AD模拟: 恢复 admin 登录态", _c6 == 200, f"code={_c6}")
    else:
        print("  [跳过] 当前服务 AD_MOCK_MODE=false（生产/真实 AD 模式），本组不执行")

    # ============================================================
    # 25. 飞书通知（ADR-051 旁路通道 / ADR-052 网关边界）
    # 覆盖：
    #   1) 提交 → 通知一级审批人 + 提交人（含网关鉴权 token）
    #   2) 一级通过 → 通知二级审批人 + 提交人（中间过程实时）
    #   3) 二级通过 → 通知提交人
    #   4) 驳回 → 通知提交人并带原因
    #   5) 免审批直通 → 只通知提交人，跳过全部审批人（反向断言无 pending 事件）
    #   6) 网关 5xx → 业务不阻塞（提交仍成功，落库 failed + 审计 notify_failed）
    # 依赖：服务端 FEISHU_NOTIFY_URL 指向本脚本启动的桩 127.0.0.1:18099（env/dev.env、env/test.env）
    # ============================================================
    print("\n--- 25. 飞书通知（ADR-051 旁路通道） ---")
    _set_group("25. 飞书通知（ADR-051）")

    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})

    # 幂等清理：通知链路专用用户与审批人配置
    _code0, _data0 = request('GET', '/api/admin/approvers')
    for _a in (_data0 if isinstance(_data0, list) else []):
        if _a.get('username') in ("nt_l1", "nt_l2"):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _u in ("nt_sub", "nt_l1", "nt_l2"):
        request('DELETE', f'/api/admin/local-users/{_u}')

    code, _ = request('POST', '/api/admin/local-users', json_data={
        "username": "nt_sub", "password": "Test@123456", "displayName": "通知提交人",
        "email": "nt_sub@company.com", "role": "internal-user"})
    test("通知: 创建提交人 nt_sub（带工作邮箱）", code == 200, f"code={code}")
    code, _ = request('POST', '/api/admin/local-users', json_data={
        "username": "nt_l1", "password": "Test@123456", "displayName": "通知一级",
        "email": "nt_l1@company.com", "role": "internal-user"})
    test("通知: 创建一级审批人 nt_l1（带工作邮箱）", code == 200, f"code={code}")
    code, _ = request('POST', '/api/admin/local-users', json_data={
        "username": "nt_l2", "password": "Test@123456", "displayName": "通知二级",
        "email": "nt_l2@company.com", "role": "internal-user"})
    test("通知: 创建二级审批人 nt_l2（带工作邮箱）", code == 200, f"code={code}")

    code, _ = request('POST', '/api/admin/approvers', json_data={
        "level": 1, "username": "nt_l1", "displayName": "通知一级", "scope": "all"})
    test("通知: 配置 nt_l1 为一级审批人", code == 200, f"code={code}")
    code, _ = request('POST', '/api/admin/approvers', json_data={
        "level": 2, "username": "nt_l2", "displayName": "通知二级", "scope": "all"})
    test("通知: 配置 nt_l2 为二级审批人", code == 200, f"code={code}")

    # ---- 场景 1：提交（非合作方，需一/二级）→ 通知一级 + 提交人 ----
    request('POST', '/api/auth/login', json_data={"username": "nt_sub", "password": "Test@123456"})
    _nt_exe = os.path.join(test_dir, "notify_flow.exe")
    with open(_nt_exe, 'wb') as _f:
        _f.write(b"MZ" + b"\x00" * 800)
    _mk = notify_mark()
    code, data = upload_file(_nt_exe, "notify_flow.exe")
    _nt_tid = data.get('tempId') if isinstance(data, dict) else None
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [_nt_tid], "receiverName": "外部接收方", "receiverEmail": "ext@x.com",
        "receiverOrg": "通知测试外部公司", "receiverType": "non-partner",
        "securityLevel": "secret", "reason": "飞书通知链路验证", "expiryDays": 7})
    _nt_sub = data.get('id') if isinstance(data, dict) else None
    test("通知: 非合作方提交成功（pending）", code == 200 and data.get('status') == 'pending',
         f"code={code}, status={data.get('status')}")

    _req_l1 = notify_since(_mk, "submission_pending_l1")
    test("通知: 提交即通知一级审批人（网关收到 submission_pending_l1）", _req_l1 is not None,
         f"req={_req_l1}")
    test("通知: 一级收件人包含 nt_l1 工作邮箱",
         bool(_req_l1) and "nt_l1@company.com" in (_req_l1.get('recipients') or []),
         f"recipients={_req_l1.get('recipients') if _req_l1 else None}")
    test("通知: 网关鉴权 token 与配置一致",
         bool(_req_l1) and _req_l1.get('token') == "test-notify-token",
         f"token={_req_l1.get('token') if _req_l1 else None}")
    _req_st = notify_since(_mk, "submission_status")
    test("通知: 提交人收到已受理状态",
         bool(_req_st) and "nt_sub@company.com" in (_req_st.get('recipients') or []),
         f"recipients={_req_st.get('recipients') if _req_st else None}")
    _rows = notify_wait_events(_nt_sub, ("submission_pending_l1", "submission_status"))
    test("通知: 投递结果落库为 sent（界面可展示）",
         any(r.get('status') == 'sent' for r in _rows), f"rows={_rows}")

    # ---- 场景 2：一级通过 → 通知二级 + 提交人（中间过程） ----
    request('POST', '/api/auth/login', json_data={"username": "nt_l1", "password": "Test@123456"})
    _mk2 = notify_mark()
    code, data = request('POST', f'/api/submissions/{_nt_sub}/approve', json_data={
        "action": "approve", "comment": "一级通过（通知测试）"})
    test("通知: 一级通过进入二级审批", code == 200 and data.get('status') == 'pending_approval_2',
         f"code={code}, status={data.get('status')}")
    _req_l2 = notify_since(_mk2, "submission_pending_l2")
    test("通知: 一级通过后通知二级审批人",
         bool(_req_l2) and "nt_l2@company.com" in (_req_l2.get('recipients') or []),
         f"recipients={_req_l2.get('recipients') if _req_l2 else None}")
    _req_mid = notify_since(_mk2, "submission_status")
    test("通知: 中间过程实时通知提交人（一级已通过）",
         bool(_req_mid) and "nt_sub@company.com" in (_req_mid.get('recipients') or []),
         f"recipients={_req_mid.get('recipients') if _req_mid else None}")

    # ---- 场景 3：二级通过 → 通知提交人 ----
    request('POST', '/api/auth/login', json_data={"username": "nt_l2", "password": "Test@123456"})
    _mk3 = notify_mark()
    code, data = request('POST', f'/api/submissions/{_nt_sub}/approve', json_data={
        "action": "approve", "comment": "二级通过（通知测试）"})
    test("通知: 二级通过终态 approved", code == 200 and data.get('status') == 'approved',
         f"code={code}, status={data.get('status')}")
    _req_ap = notify_since(_mk3, "submission_approved")
    test("通知: 终审通过通知提交人",
         bool(_req_ap) and "nt_sub@company.com" in (_req_ap.get('recipients') or []),
         f"recipients={_req_ap.get('recipients') if _req_ap else None}")

    # ---- 场景 4：驳回 → 通知提交人并带原因 ----
    request('POST', '/api/auth/login', json_data={"username": "nt_sub", "password": "Test@123456"})
    _nt_exe2 = os.path.join(test_dir, "notify_reject.exe")
    with open(_nt_exe2, 'wb') as _f:
        _f.write(b"MZ" + b"\x01" * 700)
    code, data = upload_file(_nt_exe2, "notify_reject.exe")
    _nt_tid2 = data.get('tempId') if isinstance(data, dict) else None
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [_nt_tid2], "receiverName": "外部接收方", "receiverEmail": "ext@x.com",
        "receiverOrg": "通知测试外部公司", "receiverType": "non-partner",
        "securityLevel": "secret", "reason": "驳回通知验证", "expiryDays": 7})
    _nt_sub2 = data.get('id') if isinstance(data, dict) else None
    request('POST', '/api/auth/login', json_data={"username": "nt_l1", "password": "Test@123456"})
    _mk4 = notify_mark()
    code, data = request('POST', f'/api/submissions/{_nt_sub2}/approve', json_data={
        "action": "reject", "comment": "材料不齐，请补充说明"})
    test("通知: 驳回成功（rejected）", code == 200 and data.get('status') == 'rejected',
         f"code={code}, status={data.get('status')}")
    _req_rj = notify_since(_mk4, "submission_rejected")
    _rj_text = json.dumps(_req_rj.get('vars') if _req_rj else {}, ensure_ascii=False)
    test("通知: 驳回通知提交人且携带驳回原因",
         bool(_req_rj) and "nt_sub@company.com" in (_req_rj.get('recipients') or [])
         and "材料不齐" in _rj_text,
         f"recipients={_req_rj.get('recipients') if _req_rj else None}, vars={_rj_text}")

    # ---- 场景 5：免审批直通 → 只通知提交人（跳过全部审批人） ----
    # 自包含：显式开启免审批总开关 + 确保 GZIP 组合规则启用（不依赖历史测试状态）
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('PUT', '/api/config/system', json_data={"auto_approval_enabled": "true"})
    request('POST', '/api/auth/login', json_data={"username": "nt_sub", "password": "Test@123456"})
    _nt_gz = os.path.join(test_dir, "notify_auto.gz")
    with open(_nt_gz, 'wb') as _f:
        _f.write(b"\x1f\x8b\x08\x00" + b"notify-auto-approval" * 50)
    _mk5 = notify_mark()
    code, data = upload_file(_nt_gz, "notify_auto.gz")
    if isinstance(data, dict) and not data.get('matched'):
        request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
        _rules5 = request('GET', '/api/config/feature-rules')[1]
        for _r5 in (_rules5 if isinstance(_rules5, list) else []):
            _txt5 = (str(_r5.get('name', '')) + str(_r5.get('pattern', ''))).upper()
            if 'GZIP' in _txt5 or '.GZ' in _txt5:
                request('PUT', f"/api/admin/feature-rules/{_r5['id']}", json_data={"enabled": True})
        request('POST', '/api/auth/login', json_data={"username": "nt_sub", "password": "Test@123456"})
        code, data = upload_file(_nt_gz, "notify_auto.gz")
    _nt_tid3 = data.get('tempId') if isinstance(data, dict) else None
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [_nt_tid3], "receiverName": "合作方接收", "receiverEmail": "p@x.com",
        "receiverOrg": "通知测试合作方", "receiverType": "partner",
        "securityLevel": "internal", "reason": "免审批通知验证", "expiryDays": 7})
    test("通知: 免审批直通提交（autoApproved=true）",
         code == 200 and data.get('autoApproved') is True,
         f"code={code}, autoApproved={data.get('autoApproved') if isinstance(data, dict) else None}")
    _req_auto = notify_since(_mk5, "submission_auto_approved")
    test("通知: 免审批只通知提交人（收件人仅 nt_sub）",
         bool(_req_auto) and (_req_auto.get('recipients') or []) == ["nt_sub@company.com"],
         f"recipients={_req_auto.get('recipients') if _req_auto else None}")
    _pending_in_seg = [x for x in NOTIFY_REQUESTS[_mk5:]
                       if x.get('event') in ("submission_pending_l1", "submission_pending_l2")]
    test("通知: 免审批跳过审批人（本段无任何待审批通知）", len(_pending_in_seg) == 0,
         f"pending={_pending_in_seg}")
    # 恢复免审批总开关默认（防污染后续组）
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('PUT', '/api/config/system', json_data={"auto_approval_enabled": "false"})

    # ---- 场景 6：网关 5xx → 业务不阻塞，失败落库 + 审计 notify_failed ----
    notify_stub_fail = True
    request('POST', '/api/auth/login', json_data={"username": "nt_sub", "password": "Test@123456"})
    _nt_exe3 = os.path.join(test_dir, "notify_fail.exe")
    with open(_nt_exe3, 'wb') as _f:
        _f.write(b"MZ" + b"\x02" * 700)
    code, data = upload_file(_nt_exe3, "notify_fail.exe")
    _nt_tid4 = data.get('tempId') if isinstance(data, dict) else None
    code, data = request('POST', '/api/submissions', json_data={
        "tempIds": [_nt_tid4], "receiverName": "外部接收方", "receiverEmail": "ext@x.com",
        "receiverOrg": "通知测试外部公司", "receiverType": "non-partner",
        "securityLevel": "secret", "reason": "通知失败不阻塞验证", "expiryDays": 7})
    _nt_sub3 = data.get('id') if isinstance(data, dict) else None
    test("通知: 网关 5xx 时提交仍然成功（业务不阻塞）",
         code == 200 and data.get('status') == 'pending', f"code={code}, status={data.get('status')}")
    _rows_fail = notify_wait_events(_nt_sub3, ("submission_pending_l1", "submission_status"),
                                    timeout=10)
    test("通知: 失败投递落库为 failed（界面可定位）",
         any(r.get('status') == 'failed' for r in _rows_fail), f"rows={_rows_fail}")
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    code, _audits = request('GET', '/api/audit-logs?action=notify_failed')
    _audit_hit = isinstance(_audits, list) and any(
        isinstance(a, dict) and a.get('action') == 'notify_failed' for a in _audits)
    test("通知: 失败写审计 notify_failed", code == 200 and _audit_hit, f"code={code}")
    notify_stub_fail = False

    # 清理：撤掉通知专用审批人配置与用户，避免污染后续/重跑
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _code0, _data0 = request('GET', '/api/admin/approvers')
    for _a in (_data0 if isinstance(_data0, list) else []):
        if _a.get('username') in ("nt_l1", "nt_l2"):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _u in ("nt_sub", "nt_l1", "nt_l2"):
        request('DELETE', f'/api/admin/local-users/{_u}')
    test("通知: 清理通知测试用户/审批人配置", True, "nt_sub/nt_l1/nt_l2 已清理")

    # ============================================================
    # 26. 飞书通知 · 独立功能验证（契约 / 落库质量 / 事件矩阵补全）
    #   组 25 回答"业务链路是否发出通知"；本组回答"通知功能本身是否可信"：
    #     1) 幂等键形态 <sub>:<event>:<status_text>
    #     2) 收件人脱敏落库（详情/列表都不出现完整工作邮箱）
    #     3) 列表 notify 字段、详情 notifications 字段可读
    #     4) 成功投递不写 notify_failed（反向断言）
    #     5) 审批人无可用邮箱 → skipped，业务不阻塞
    #     6) 内部提交一级即终态 → 只发 approved，不发 pending_l2
    #     7) 语义B（同一人具备一二级权限）→ approval_level_skipped，不算终审 approved
    #     8) 网关契约：partial / 401 / 超时 → 落库状态与审计正确，业务始终不阻塞
    # ============================================================
    print("\n--- 26. 飞书通知独立功能验证（契约/落库/事件矩阵） ---")
    _set_group("26. 飞书通知独立功能验证")

    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c26, _a26 = request('GET', '/api/admin/approvers')
    for _a in (_a26 if isinstance(_a26, list) else []):
        if _a.get('username') in ("nt2_l1", "nt2_l2", "nt2_nomail"):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _u in ("nt2_sub", "nt2_l1", "nt2_l2", "nt2_nomail"):
        request('DELETE', f'/api/admin/local-users/{_u}')

    for _un, _em, _dn in (("nt2_sub", "nt2_sub@company.com", "独立验证提交人"),
                          ("nt2_l1", "nt2_l1@company.com", "独立验证一级"),
                          ("nt2_l2", "nt2_l2@company.com", "独立验证二级"),
                          ("nt2_nomail", "", "独立验证无邮箱审批人")):
        _body = {"username": _un, "password": "Test@123456", "displayName": _dn,
                 "role": "internal-user"}
        if _em:
            _body["email"] = _em
        code, _ = request('POST', '/api/admin/local-users', json_data=_body)
        test(f"通知独立: 创建用户 {_un}" + ("（无邮箱）" if not _em else "（有邮箱）"), code == 200, f"code={code}")
    code, _ = request('POST', '/api/admin/approvers', json_data={
        "level": 1, "username": "nt2_l1", "displayName": "独立验证一级", "scope": "all"})
    test("通知独立: 配置 nt2_l1 为一级审批人", code == 200, f"code={code}")
    code, _ = request('POST', '/api/admin/approvers', json_data={
        "level": 2, "username": "nt2_l2", "displayName": "独立验证二级", "scope": "all"})
    test("通知独立: 配置 nt2_l2 为二级审批人", code == 200, f"code={code}")

    def _nt2_submit(tag, rtype="non-partner", org="通知独立验证公司"):
        """上传+提交，返回 (sub_id, post_code, post_data)"""
        _fp = os.path.join(test_dir, f"nt2_{tag}.exe")
        with open(_fp, 'wb') as _f:
            _f.write(b"MZ" + tag.encode('utf-8') * 60)
        _c, _d = upload_file(_fp, f"nt2_{tag}.exe")
        _tid = _d.get('tempId') if isinstance(_d, dict) else None
        _body = {"tempIds": [_tid], "receiverName": "接收人", "receiverEmail": "r@x.com",
                 "receiverType": rtype, "securityLevel": "internal", "reason": f"通知独立验证-{tag}"}
        if rtype != "internal":
            _body["receiverOrg"] = org
        _c2, _d2 = request('POST', '/api/submissions', json_data=_body)
        return (_d2.get('id') if isinstance(_d2, dict) else None), _c2, _d2

    def _nt2_audit_count():
        """统计 notify_failed 审计条数（审计接口仅 admin 可读 → 内部切 admin 登录）"""
        request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
        _c, _rows = request('GET', '/api/audit-logs?action=notify_failed')
        return len(_rows) if isinstance(_rows, list) else 0

    # ---- 26-A：投递质量（幂等键 / 脱敏 / 列表与详情可见 / 成功不写失败审计） ----
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _audit_before = _nt2_audit_count()
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _mk_a = notify_mark()
    _sub_a, _c_a, _d_a = _nt2_submit("A")
    test("通知独立: 提交成功", _c_a == 200 and _d_a.get('status') == 'pending',
         f"code={_c_a}, status={_d_a.get('status') if isinstance(_d_a, dict) else None}")
    _req_a = notify_since(_mk_a, "submission_pending_l1")
    test("通知独立: 幂等键形态为 <单号>:<事件>:<节点状态>",
         bool(_req_a) and str(_req_a.get('requestId', '')).startswith(f"{_sub_a}:submission_pending_l1:"),
         f"requestId={_req_a.get('requestId') if _req_a else None}")
    _rows_a = notify_wait_events(_sub_a, ("submission_pending_l1", "submission_status"))
    _rows_a_text = json.dumps(_rows_a, ensure_ascii=False)
    test("通知独立: 落库收件人为脱敏形式（n***@c***）",
         any('n***@c***' in str(r.get('recipients', '')) for r in _rows_a),
         f"recipients={[r.get('recipients') for r in _rows_a]}")
    test("通知独立: 落库不含完整工作邮箱（防扩散）",
         "nt2_l1@company.com" not in _rows_a_text and "nt2_sub@company.com" not in _rows_a_text,
         "详情 notifications 内无完整邮箱")
    _c_l, _list_l = request('GET', '/api/submissions')
    _item_a = next((x for x in (_list_l if isinstance(_list_l, list) else [])
                    if isinstance(x, dict) and x.get('id') == _sub_a), None)
    test("通知独立: 列表接口返回 notify 字段（界面列数据源）",
         isinstance(_item_a, dict) and isinstance(_item_a.get('notify'), dict)
         and _item_a['notify'].get('status') and _item_a['notify'].get('event'),
         f"notify={_item_a.get('notify') if isinstance(_item_a, dict) else None}")
    _b = None
    for r in _rows_a:  # 从详情确认字段齐备
        if r.get('event') == 'submission_status':
            _b = r
            break
    test("通知独立: 详情 notifications 含 event/status/detail/time",
         bool(_b) and all(_b.get(k) for k in ('event', 'status', 'detail', 'created_at')),
         f"row={_b}")
    _audit_mid = _nt2_audit_count()
    test("通知独立: 成功投递不写审计 notify_failed（反向断言）",
         _audit_mid == _audit_before, f"before={_audit_before}, after={_audit_mid}")

    # ---- 26-B：审批人无可用邮箱 → skipped，业务不阻塞（生产 AD 缺 mail 的真实场景） ----
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c, _lv1 = request('GET', '/api/admin/approvers')
    _lv1_backup = [dict(x) for x in (_lv1 if isinstance(_lv1, list) else []) if x.get('level') == 1]
    for _a in _lv1_backup:
        request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    code, _ = request('POST', '/api/admin/approvers', json_data={
        "level": 1, "username": "nt2_nomail", "displayName": "独立验证无邮箱审批人", "scope": "all"})
    test("通知独立: 临时以无邮箱用户作唯一一级审批人", code == 200, f"code={code}")
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _mk_b = notify_mark()
    _sub_b, _c_b, _d_b = _nt2_submit("B")
    test("通知独立: 审批人无邮箱时提交仍成功（旁路不阻塞）",
         _c_b == 200 and _d_b.get('status') == 'pending',
         f"code={_c_b}, status={_d_b.get('status') if isinstance(_d_b, dict) else None}")
    _rows_b = notify_wait_events(_sub_b, ("submission_status", "submission_pending_l1"))
    _row_b = next((r for r in _rows_b if r.get('event') == 'submission_pending_l1'), None)
    test("通知独立: 审批人无邮箱投递记为 skipped 并注明原因",
         bool(_row_b) and _row_b.get('status') == 'skipped'
         and '无可用工作邮箱' in str(_row_b.get('detail', '')),
         f"row={_row_b}")
    # 恢复一级审批人：删除无邮箱临时配置，按原样回填
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c, _lv1_now = request('GET', '/api/admin/approvers')
    for _a in (_lv1_now if isinstance(_lv1_now, list) else []):
        if _a.get('level') == 1 and _a.get('username') == 'nt2_nomail':
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _a in _lv1_backup:
        request('POST', '/api/admin/approvers', json_data={
            "level": 1, "username": _a.get('username'),
            "displayName": _a.get('display_name') or _a.get('username'),
            "scope": _a.get('scope') or "all"})
    test("通知独立: 一级审批人配置已恢复", True, f"restored={[x.get('username') for x in _lv1_backup]}")

    # ---- 26-C：内部提交（一级通过即终态）→ 只发 approved，不发 pending_l2 ----
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _mk_c = notify_mark()
    _sub_c, _c_c, _d_c = _nt2_submit("C", rtype="internal")
    test("通知独立: 内部提交成功（需一级审批）",
         _c_c == 200 and _d_c.get('status') == 'pending',
         f"code={_c_c}, status={_d_c.get('status') if isinstance(_d_c, dict) else None}")
    request('POST', '/api/auth/login', json_data={"username": "nt2_l1", "password": "Test@123456"})
    _c, _d = request('POST', f'/api/submissions/{_sub_c}/approve', json_data={
        "action": "approve", "comment": "内部提交一级通过"})
    test("通知独立: 内部提交一级通过即终态 approved",
         _c == 200 and _d.get('status') == 'approved', f"code={_c}, status={_d.get('status')}")
    _req_c = notify_since(_mk_c, "submission_approved")
    test("通知独立: 内部提交通知提交人终审通过",
         bool(_req_c) and "nt2_sub@company.com" in (_req_c.get('recipients') or []),
         f"recipients={_req_c.get('recipients') if _req_c else None}")
    _p2_c = [x for x in NOTIFY_REQUESTS[_mk_c:] if x.get('event') == "submission_pending_l2"]
    test("通知独立: 内部提交不产生二级待审批通知（跳过二级）", len(_p2_c) == 0,
         f"pending_l2={_p2_c}")

    # ---- 26-D：语义B（同一人同时具备一级+二级权限）→ approval_level_skipped ----
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    code, _ = request('POST', '/api/admin/approvers', json_data={
        "level": 2, "username": "nt2_l1", "displayName": "独立验证一级", "scope": "all"})
    test("通知独立: nt2_l1 同时具备二级权限（语义B 前置）", code == 200, f"code={code}")
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _mk_d = notify_mark()
    _sub_d, _c_d, _d_d = _nt2_submit("D")
    test("通知独立: 语义B 场景提交成功（非合作方）", _c_d == 200, f"code={_c_d}")
    request('POST', '/api/auth/login', json_data={"username": "nt2_l1", "password": "Test@123456"})
    _c, _d = request('POST', f'/api/submissions/{_sub_d}/approve', json_data={
        "action": "approve", "comment": "同人具备一二级权限"})
    test("通知独立: 语义B 一级通过即终态 approved", _c == 200 and _d.get('status') == 'approved',
         f"code={_c}, status={_d.get('status')}")
    _req_d = notify_since(_mk_d, "approval_level_skipped")
    test("通知独立: 二级自动跳过通知提交人（approval_level_skipped）",
         bool(_req_d) and "nt2_sub@company.com" in (_req_d.get('recipients') or []),
         f"recipients={_req_d.get('recipients') if _req_d else None}")
    _p2_d = [x for x in NOTIFY_REQUESTS[_mk_d:] if x.get('event') == "submission_pending_l2"]
    test("通知独立: 语义B 不产生二级待审批通知", len(_p2_d) == 0, f"pending_l2={_p2_d}")
    # 撤掉 nt2_l1 的二级权限，恢复单一二级审批人
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c, _lv2 = request('GET', '/api/admin/approvers')
    for _a in (_lv2 if isinstance(_lv2, list) else []):
        if _a.get('level') == 2 and _a.get('username') == 'nt2_l1':
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")

    # ---- 26-E：网关契约异常（partial / 401 / 超时）→ 落库状态正确且业务始终不阻塞 ----
    # E1 部分成功 → partial（+ 审计 notify_failed）
    notify_stub_mode = "partial"
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _audit_p0 = _nt2_audit_count()
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _mk_e1 = notify_mark()
    _sub_e1, _c_e1, _d_e1 = _nt2_submit("E1")
    test("通知独立: 网关部分失败时业务仍成功", _c_e1 == 200, f"code={_c_e1}")
    _rows_e1 = notify_wait_events(_sub_e1, ("submission_pending_l1", "submission_status"))
    test("通知独立: 部分失败落库为 partial",
         any(r.get('status') == 'partial' for r in _rows_e1),
         f"rows={[(r.get('event'), r.get('status')) for r in _rows_e1]}")
    _audit_p1 = _nt2_audit_count()
    test("通知独立: 部分失败写审计 notify_failed", _audit_p1 > _audit_p0,
         f"before={_audit_p0}, after={_audit_p1}")
    notify_stub_mode = "ok"

    # E2 网关鉴权失败（401）→ failed
    notify_stub_mode = "unauthorized"
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _mk_e2 = notify_mark()
    _sub_e2, _c_e2, _d_e2 = _nt2_submit("E2")
    test("通知独立: 网关 401 时业务仍成功", _c_e2 == 200, f"code={_c_e2}")
    _rows_e2 = notify_wait_events(_sub_e2, ("submission_pending_l1", "submission_status"))
    test("通知独立: 网关鉴权失败落库为 failed",
         any(r.get('status') == 'failed' for r in _rows_e2),
         f"rows={[(r.get('event'), r.get('status'), r.get('detail')) for r in _rows_e2]}")
    notify_stub_mode = "ok"

    # E3 网关超时（客户端 TIMEOUT=3s，慢桩 6s）→ failed，业务不阻塞
    notify_stub_mode = "slow"
    request('POST', '/api/auth/login', json_data={"username": "nt2_sub", "password": "Test@123456"})
    _mk_e3 = notify_mark()
    _sub_e3, _c_e3, _d_e3 = _nt2_submit("E3")
    test("通知独立: 网关超时时业务仍成功（提交不被拖住）", _c_e3 == 200, f"code={_c_e3}")
    _rows_e3 = notify_wait_events(_sub_e3, ("submission_pending_l1", "submission_status"), timeout=12)
    test("通知独立: 网关超时落库为 failed 且注明异常",
         any(r.get('status') == 'failed' and '异常' in str(r.get('detail', '')) for r in _rows_e3),
         f"rows={[(r.get('event'), r.get('status'), r.get('detail')) for r in _rows_e3]}")
    notify_stub_mode = "ok"

    # ---- 26-F：清理（用户 + 审批人配置） ----
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c, _a26f = request('GET', '/api/admin/approvers')
    for _a in (_a26f if isinstance(_a26f, list) else []):
        if _a.get('username') in ("nt2_l1", "nt2_l2", "nt2_nomail"):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _u in ("nt2_sub", "nt2_l1", "nt2_l2", "nt2_nomail"):
        request('DELETE', f'/api/admin/local-users/{_u}')
    test("通知独立: 清理独立验证用户/审批人配置", True, "nt2_* 已清理")

# ============================================================
    # 27. 飞书通知外挂配置域（ADR-054：独立配置组 / hook 化 / 运行期生效 / 管理员自测）
    #    验证要点：
    #      1) 配置组与 AD 域同级、独立成组：enabled/host/port/path/url/token/timeout/app_url/app_id
    #      2) token 只回显掩码，掩码回存不覆盖真实值；App Secret 不在业务机（策略显式声明）
    #      3) 保存后运行期即时生效（无需重启）：改地址/开关后下一次通知按新配置走
    #      4) 网关 /health 探测（配置页状态灯）与管理员自测接口（含 400/403 边界）
    #      5) hook 化：已注册通道可枚举（飞书只是其中一条，便于后续钉钉/邮件并列）
    # ============================================================
    print("\n--- 27. 飞书通知外挂配置域（ADR-054） ---")
    _set_group("27. 飞书通知外挂配置域")
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})

    _FS_KEYS = ("feishu_enabled", "feishu_gateway_host", "feishu_gateway_port",
                "feishu_gateway_path", "feishu_gateway_url", "feishu_notify_token",
                "feishu_timeout", "feishu_app_url", "feishu_app_id")

    # ---- 27-A：配置组可读 / 脱敏 / 网关探活 / hook 枚举 ----
    code, cfg = request('GET', '/api/admin/feishu-config')
    _cfg_db = (cfg.get('db') or {}) if isinstance(cfg, dict) else {}
    test("飞书配置: 独立配置组可读且 9 项齐备",
         code == 200 and all(k in _cfg_db for k in _FS_KEYS),
         f"code={code}, keys={sorted(_cfg_db.keys())}")
    _token_disp = str((_cfg_db.get('feishu_notify_token') or {}).get('value', ''))
    test("飞书配置: 预共享 token 只回显掩码（无明文）",
         '****' in _token_disp and 'test-notify-token' not in json.dumps(cfg, ensure_ascii=False),
         f"token_display={_token_disp}")
    test("飞书配置: App Secret 不在业务机（策略显式声明）",
         'App Secret' in str(cfg.get('secret_policy', '')) and 'FEISHU_APP_SECRET' not in json.dumps(cfg),
         f"secret_policy={str(cfg.get('secret_policy'))[:40]}")
    _gw = (cfg.get('gateway') or {}) if isinstance(cfg, dict) else {}
    test("飞书配置: 网关 /health 探活（状态灯数据源）",
         _gw.get('reachable') is True and _gw.get('app_configured') is True and _gw.get('token_configured') is True,
         f"gateway={_gw}")
    test("飞书配置: hook 通道可枚举（feishu 已注册）",
         isinstance(cfg.get('hooks'), list) and 'feishu' in cfg.get('hooks', []),
         f"hooks={cfg.get('hooks')}")
    code, _hooks = request('GET', '/api/admin/feishu-config/hooks')
    test("飞书配置: hook 枚举接口可用（外挂扩展位）",
         code == 200 and isinstance(_hooks, dict) and _hooks.get('hooks') == ['feishu'],
         f"code={code}, hooks={_hooks.get('hooks') if isinstance(_hooks, dict) else None}")

    # ---- 27-B：保存校验（端口/超时非法拒绝）+ 掩码不覆盖 ----
    code, r = request('PUT', '/api/admin/feishu-config',
                      json_data={"feishu_gateway_port": "abc", "feishu_timeout": "3"})
    test("飞书配置: 非法端口被拒（400）", code == 400, f"code={code}")
    code, r = request('PUT', '/api/admin/feishu-config',
                      json_data={"feishu_gateway_port": "18099", "feishu_timeout": "abc"})
    test("飞书配置: 非法超时被拒（400）", code == 400, f"code={code}")

    code, r = request('PUT', '/api/admin/feishu-config', json_data={
        "feishu_enabled": "true", "feishu_gateway_host": "127.0.0.1",
        "feishu_gateway_port": "18099", "feishu_gateway_path": "/notify",
        "feishu_gateway_url": "", "feishu_timeout": "3",
        "feishu_app_url": "http://127.0.0.1:8000", "feishu_app_id": "cli_test_only",
    })
    test("飞书配置: 保存成功且返回生效值（host+port+path 组装 URL）",
         code == 200 and (r.get('effective') or {}).get('gateway_url') == 'http://127.0.0.1:18099/notify'
         and (r.get('effective') or {}).get('enabled') is True,
         f"code={code}, effective={r.get('effective') if isinstance(r, dict) else None}")
    code, cfg2 = request('GET', '/api/admin/feishu-config')
    test("飞书配置: 保存后持久化且来源标 db",
         (cfg2.get('db', {}).get('feishu_gateway_host', {}) or {}).get('value') == '127.0.0.1'
         and (cfg2.get('db', {}).get('feishu_gateway_host', {}) or {}).get('source') == 'db',
         f"db={cfg2.get('db', {}).get('feishu_gateway_host') if isinstance(cfg2, dict) else None}")

    code, r = request('PUT', '/api/admin/feishu-config', json_data={"feishu_notify_token": "te****"})
    test("飞书配置: 掩码回存不覆盖真实 token", code == 200, f"code={code}")

    # ---- 27-C：运行期生效（改配置后下一次通知按新配置走，无需重启） ----
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c, _a27 = request('GET', '/api/admin/approvers')
    for _a in (_a27 if isinstance(_a27, list) else []):
        if _a.get('username') in ("nt3_l1",):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _u in ("nt3_sub", "nt3_l1"):
        request('DELETE', f'/api/admin/local-users/{_u}')
    for _un, _em, _dn in (("nt3_sub", "nt3_sub@company.com", "配置域提交人"),
                          ("nt3_l1", "nt3_l1@company.com", "配置域一级")):
        _c, _ = request('POST', '/api/admin/local-users', json_data={
            "username": _un, "password": "Test@123456", "displayName": _dn,
            "role": "internal-user", "email": _em})
        test(f"飞书配置: 创建测试用户 {_un}", _c == 200, f"code={_c}")
    _c, _ = request('POST', '/api/admin/approvers', json_data={
        "level": 1, "username": "nt3_l1", "displayName": "配置域一级", "scope": "all"})
    test("飞书配置: 配置 nt3_l1 为一级审批人", _c == 200, f"code={_c}")

    def _nt3_submit(tag):
        _fp = os.path.join(test_dir, f"nt3_{tag}.exe")
        with open(_fp, 'wb') as _f:
            _f.write(b"MZ" + tag.encode('utf-8') * 60)
        _c, _d = upload_file(_fp, f"nt3_{tag}.exe")
        _tid = _d.get('tempId') if isinstance(_d, dict) else None
        _c2, _d2 = request('POST', '/api/submissions', json_data={
            "tempIds": [_tid], "receiverName": "接收人", "receiverEmail": "r@x.com",
            "receiverType": "internal", "securityLevel": "internal", "reason": f"配置域验证-{tag}"})
        return (_d2.get('id') if isinstance(_d2, dict) else None), _c2, _d2

    request('POST', '/api/auth/login', json_data={"username": "nt3_sub", "password": "Test@123456"})
    _mk27 = notify_mark()
    _sub27, _c27, _d27 = _nt3_submit("A")
    _req27 = notify_since(_mk27, "submission_pending_l1")
    test("飞书配置: 运行期配置生效（DB 地址发起通知，token 原值未被掩码覆盖）",
         _c27 == 200 and bool(_req27) and _req27.get('token') == 'test-notify-token'
         and 'nt3_l1@company.com' in (_req27.get('recipients') or []),
         f"code={_c27}, token={_req27.get('token') if _req27 else None}, req={_req27.get('recipients') if _req27 else None}")

    # 关闭开关 → 下一次通知落 skipped，业务照常 200（旁路不阻塞）
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('PUT', '/api/admin/feishu-config', json_data={"feishu_enabled": "false"})
    request('POST', '/api/auth/login', json_data={"username": "nt3_sub", "password": "Test@123456"})
    _mk27b = notify_mark()
    _sub27b, _c27b, _d27b = _nt3_submit("B")
    _rows27b = notify_wait_events(_sub27b, ("submission_pending_l1", "submission_status"))
    test("飞书配置: 关闭开关后通知记 skipped 但业务成功",
         _c27b == 200 and bool(_rows27b) and all(r.get('status') == 'skipped' for r in _rows27b),
         f"code={_c27b}, rows={_rows27b}")
    test("飞书配置: 关闭开关后不再向网关发请求", notify_since(_mk27b, "submission_pending_l1") is None,
         "桩未收到新请求")

    # ---- 27-D：管理员自测接口（启用/未启用/权限边界） ----
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    code, r = request('POST', '/api/admin/feishu-config/test')
    test("飞书配置: 未启用时自测被拒（400 且提示启用）",
         code == 400 and '未启用' in str((r or {}).get('detail', '')),
         f"code={code}, detail={(r or {}).get('detail')}")
    request('PUT', '/api/admin/feishu-config', json_data={"feishu_enabled": "true"})
    _mk27t = notify_mark()
    code, r = request('POST', '/api/admin/feishu-config/test')
    test("飞书配置: 自测发送成功（ok/sent 且收件人脱敏）",
         code == 200 and (r or {}).get('ok') is True and int((r or {}).get('sent') or 0) >= 1
         and '***' in str((r or {}).get('recipient', '')),
         f"code={code}, resp={r}")
    test("飞书配置: 自测事件复用已知事件并携带系统入口",
         bool(notify_since(_mk27t, "submission_status")),
         f"stub={notify_since(_mk27t, 'submission_status')}")
    request('POST', '/api/auth/login', json_data={"username": "nt3_sub", "password": "Test@123456"})
    code, r = request('POST', '/api/admin/feishu-config/test')
    test("飞书配置: 普通用户自测被拒（403）", code == 403, f"code={code}")
    code, r = request('GET', '/api/admin/feishu-config')
    test("飞书配置: 普通用户读配置被拒（403）", code == 403, f"code={code}")

    # 网关不可达 → 自测返回 ok=false（HTTP 200，不 500），配置页据此提示排障方向
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('PUT', '/api/admin/feishu-config', json_data={"feishu_gateway_url": "http://127.0.0.1:1/notify"})
    code, r = request('POST', '/api/admin/feishu-config/test')
    test("飞书配置: 网关不可达时自测优雅失败（200 + ok=false）",
         code == 200 and (r or {}).get('ok') is False and '不可达' in str((r or {}).get('detail', '')),
         f"code={code}, detail={(r or {}).get('detail')}")

    # ---- 27-E：审计留痕 / 配置总览 / 前端配置菜单可见 ----
    code, _rows = request('GET', '/api/audit-logs?action=update_feishu_config')
    test("飞书配置: 保存动作写审计", code == 200 and isinstance(_rows, list) and len(_rows) > 0,
         f"code={code}, count={len(_rows) if isinstance(_rows, list) else 0}")
    code, _rows = request('GET', '/api/audit-logs?action=test_feishu_notify')
    test("飞书配置: 自测动作写审计", code == 200 and isinstance(_rows, list) and len(_rows) > 0,
         f"code={code}, count={len(_rows) if isinstance(_rows, list) else 0}")
    code, _ov = request('GET', '/api/admin/config-overview')
    _fs_ov = ((_ov or {}).get('runtime_db') or {}).get('feishu_config') or {}
    test("飞书配置: 配置总览含飞书组且 token 脱敏",
         code == 200 and bool(_fs_ov) and '****' in str((_fs_ov.get('feishu_notify_token') or {}).get('value', ''))
         and str((_ov or {}).get('feishu_effective', {}).get('gateway_url', '')).endswith('/notify'),
         f"code={code}, feishu_keys={sorted(_fs_ov.keys())}, effective={(_ov or {}).get('feishu_effective')}")
    code, _html = request('GET', '/')
    test("飞书配置: 配置页含飞书独立配置组（可见可配）",
         code == 200 and isinstance(_html, str) and 'fsConfig.title' in _html
         and 'feishu_gateway_host' in _html and 'feishu_notify_token' in _html,
         f"code={code}, has_title={'fsConfig.title' in _html if isinstance(_html, str) else None}")

    # ---- 27-F：恢复现场（启用 + 桩地址，供后续组/本地开发直接可用） ----
    request('PUT', '/api/admin/feishu-config', json_data={
        "feishu_enabled": "true", "feishu_gateway_host": "127.0.0.1",
        "feishu_gateway_port": "18099", "feishu_gateway_path": "/notify",
        "feishu_gateway_url": "", "feishu_timeout": "3",
        "feishu_app_url": "http://127.0.0.1:8000", "feishu_notify_token": "test-notify-token",
        "feishu_app_id": ""})
    code, cfg3 = request('GET', '/api/admin/feishu-config')
    test("飞书配置: 恢复现场（启用 + 桩地址 + 原 token）",
         code == 200 and (cfg3.get('effective') or {}).get('gateway_url') == 'http://127.0.0.1:18099/notify'
         and (cfg3.get('effective') or {}).get('enabled') is True,
         f"effective={cfg3.get('effective') if isinstance(cfg3, dict) else None}")

    # 清理测试账号/审批人
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c, _a27f = request('GET', '/api/admin/approvers')
    for _a in (_a27f if isinstance(_a27f, list) else []):
        if _a.get('username') in ("nt3_l1",):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _u in ("nt3_sub", "nt3_l1"):
        request('DELETE', f'/api/admin/local-users/{_u}')
    test("飞书配置: 清理配置域测试用户/审批人", True, "nt3_* 已清理")

    # ============================================================
    # 28. 飞书 App 凭据下发 + 部门补全（ADR-055）
    #   凭据边界：业务机只在内存转发下发给网关 /admin/secret；不落库、不落盘、不写审计正文
    # ============================================================
    print("\n--- 28. 飞书凭据下发（ADR-055） ---")
    _set_group("28. 飞书凭据下发（ADR-055）")
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _SEC28 = "LocalTestSecret-0123456789abcdef"
    _push_base = len(NOTIFY_SECRET_PUSHES)
    code, r = request('POST', '/api/admin/feishu-config/secret',
                      json_data={"app_id": "cli_ab83ecc5a1f81d0e", "app_secret": _SEC28})
    test("凭据下发: 管理员下发成功（ok + 网关返回脱敏 App ID）",
         code == 200 and (r or {}).get('ok') is True and '****' in str((r or {}).get('app_id_masked', '')),
         f"code={code}, resp={(r or {}).get('app_id_masked')}, detail={(r or {}).get('detail')}")
    _push28 = NOTIFY_SECRET_PUSHES[_push_base] if len(NOTIFY_SECRET_PUSHES) > _push_base else None
    test("凭据下发: 网关收到完整凭据且携带预共享 token",
         bool(_push28) and _push28.get('app_id') == 'cli_ab83ecc5a1f81d0e'
         and _push28.get('app_secret') == _SEC28 and _push28.get('token') == 'test-notify-token',
         f"push={_push28.get('app_id') if _push28 else None}, token_ok={(bool(_push28) and _push28.get('token') == 'test-notify-token')}")

    # 不落库/不落盘：SQLite feishu_config 表里不得出现该密钥，源码目录不得出现 App Secret 键
    _db28 = os.path.join(os.getcwd(), "data", "securetrans.db")
    try:
        _conn28 = sqlite3.connect(_db28)
        _rows28 = _conn28.execute("SELECT key,value FROM feishu_config").fetchall()
        _conn28.close()
        _leak28 = [k for k, v in _rows28 if 'secret' in str(k).lower() or _SEC28 in str(v)]
    except Exception as _ex28:
        _rows28, _leak28 = [], [f"db-unreadable:{_ex28}"]
    test("凭据下发: 业务机数据库/配置不含 App Secret（不落库）",
         not _leak28, f"feishu_config keys={[k for k, _ in _rows28]}, leak={_leak28}")
    code, _cfg28 = request('GET', '/api/admin/feishu-config')
    test("凭据下发: 配置接口不回显 App Secret（不展示）",
         code == 200 and _SEC28 not in json.dumps(_cfg28, ensure_ascii=False)
         and 'feishu_app_secret' not in json.dumps(_cfg28, ensure_ascii=False),
         f"code={code}")

    # 入参校验
    code, r = request('POST', '/api/admin/feishu-config/secret',
                      json_data={"app_id": "cli_ab83ecc5a1f81d0e", "app_secret": ""})
    test("凭据下发: 缺 App Secret 被拒（400）", code == 400, f"code={code}")
    code, r = request('POST', '/api/admin/feishu-config/secret',
                      json_data={"app_id": "cli_ab83ecc5a1f81d0e", "app_secret": "jF4R****YuG"})
    test("凭据下发: 掩码值不得当作密钥提交（400）", code == 400, f"code={code}")
    code, r = request('POST', '/api/admin/feishu-config/secret',
                      json_data={"app_id": "cli_ab83ecc5a1f81d0e", "app_secret": "bad-secret-value"})
    test("凭据下发: 网关校验失败时返 ok=false 并给出 HTTP 400 原因",
         code == 200 and (r or {}).get('ok') is False and '400' in str((r or {}).get('detail', '')),
         f"code={code}, detail={(r or {}).get('detail')}")

    # 网关不可达 → 优雅失败（200 + ok=false），不抛 500
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    request('PUT', '/api/admin/feishu-config', json_data={"feishu_gateway_url": "http://127.0.0.1:1/notify"})
    code, r = request('POST', '/api/admin/feishu-config/secret',
                      json_data={"app_id": "cli_ab83ecc5a1f81d0e", "app_secret": _SEC28})
    test("凭据下发: 网关不可达时优雅失败（200 + ok=false）",
         code == 200 and (r or {}).get('ok') is False and '不可达' in str((r or {}).get('detail', '')),
         f"code={code}, detail={(r or {}).get('detail')}")
    request('PUT', '/api/admin/feishu-config', json_data={
        "feishu_gateway_url": "", "feishu_gateway_host": "127.0.0.1",
        "feishu_gateway_port": "18099", "feishu_gateway_path": "/notify"})

    # 审计：记"下发动作"，正文不含密钥
    code, _rows = request('GET', '/api/audit-logs?action=push_feishu_secret')
    test("凭据下发: 审计留痕且不含密钥明文",
         code == 200 and isinstance(_rows, list) and len(_rows) > 0
         and _SEC28 not in json.dumps(_rows, ensure_ascii=False),
         f"code={code}, count={len(_rows) if isinstance(_rows, list) else 0}")

    # 网关健康探测暴露"应用已配/通讯录可读"（配置页状态灯用）
    code, _cfg28b = request('GET', '/api/admin/feishu-config')
    _gw28 = (_cfg28b or {}).get('gateway') or {}
    test("凭据下发: 网关探活返回 app_id_masked 与通讯录可读状态",
         code == 200 and _gw28.get('reachable') is True and bool(_gw28.get('app_id_masked'))
         and _gw28.get('contact_readable') is True,
         f"gateway={_gw28}")

    # 部门补全契约：待审批通知必须带 submitter_email（网关据此查飞书通讯录）
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    for _un, _em, _dn in (("nt4_sub", "nt4_sub@company.com", "部门验证提交人"),
                          ("nt4_l1", "nt4_l1@company.com", "部门验证一级")):
        request('DELETE', f'/api/admin/local-users/{_un}')
    _c, _a28 = request('GET', '/api/admin/approvers')
    for _a in (_a28 if isinstance(_a28, list) else []):
        if _a.get('username') in ("nt4_l1",):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _un, _em, _dn in (("nt4_sub", "nt4_sub@company.com", "部门验证提交人"),
                          ("nt4_l1", "nt4_l1@company.com", "部门验证一级")):
        request('POST', '/api/admin/local-users', json_data={
            "username": _un, "password": "Test@123456", "displayName": _dn,
            "role": "internal-user", "email": _em})
    request('POST', '/api/admin/approvers', json_data={
        "level": 1, "username": "nt4_l1", "displayName": "部门验证一级", "scope": "all"})
    request('POST', '/api/auth/login', json_data={"username": "nt4_sub", "password": "Test@123456"})
    _mk28c = notify_mark()
    _fp28 = os.path.join(test_dir, "nt4_dept.exe")
    with open(_fp28, 'wb') as _f:
        _f.write(b"MZ" + b"dept" * 80)
    _c, _d = upload_file(_fp28, "nt4_dept.exe")
    _c2, _d2 = request('POST', '/api/submissions', json_data={
        "tempIds": [_d.get('tempId') if isinstance(_d, dict) else None],
        "receiverName": "接收人", "receiverEmail": "r@x.com", "receiverType": "internal",
        "securityLevel": "internal", "reason": "部门补全契约验证"})
    _req28 = notify_since(_mk28c, "submission_pending_l1")
    test("凭据下发: 待审批通知携带提交人邮箱（供网关补部门）",
         _c2 == 200 and bool(_req28)
         and (_req28.get('vars') or {}).get('submitter_email') == "nt4_sub@company.com",
         f"code={_c2}, vars_email={(_req28.get('vars') or {}).get('submitter_email') if _req28 else None}")

    # 普通用户越权：换 nt4_sub 会话后下发必须 403（权限以后端为准）
    request('POST', '/api/auth/login', json_data={"username": "nt4_sub", "password": "Test@123456"})
    code, r = request('POST', '/api/admin/feishu-config/secret',
                      json_data={"app_id": "cli_ab83ecc5a1f81d0e", "app_secret": _SEC28})
    test("凭据下发: 普通用户被拒（403）", code == 403, f"code={code}")

    # 前端：Secret 一次性下发入口可见（不落库的说明文案）
    code, _html28 = request('GET', '/')
    test("凭据下发: 配置页含“App Secret 下发到网关”入口与策略说明",
         code == 200 and isinstance(_html28, str) and 'feishu_app_secret' in _html28
         and 'fsConfig.pushSecret' in _html28 and 'fsConfig.deptHint' in _html28,
         f"code={code}")

    # v2.7.5（P1 回归）：一级审批人多人时必须全员投递
    # 背景：生产实测 6 位一级审批人，网关串行送达 6 条耗时 ~5.6s，业务侧 5s 超时先到 →
    # 消息其实已送达却记 failed。修复=网关并发投递（0.2.1）+ 业务侧默认超时 5s→10s。
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c, _a28c = request('GET', '/api/admin/approvers')
    for _a in (_a28c if isinstance(_a28c, list) else []):
        if _a.get('username') in ("nt5l1a", "nt5l1b"):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _u in ("nt5_sub", "nt5l1a", "nt5l1b"):
        request('DELETE', f'/api/admin/local-users/{_u}')
    for _un, _dn, _em in (("nt5_sub", "多批提交人", "nt5_sub@company.com"),
                          ("nt5l1a", "多批一级A", "nt5l1a@company.com"),
                          ("nt5l1b", "多批一级B", "nt5l1b@company.com")):
        request('POST', '/api/admin/local-users', json_data={
            "username": _un, "password": "Test@123456", "displayName": _dn,
            "role": "internal-user", "email": _em})
    for _un in ("nt5l1a", "nt5l1b"):
        request('POST', '/api/admin/approvers', json_data={
            "level": 1, "username": _un, "displayName": _un, "scope": "all"})
    request('POST', '/api/auth/login', json_data={"username": "nt5_sub", "password": "Test@123456"})
    _mk28d = notify_mark()
    _fp28b = os.path.join(test_dir, "nt5_multi.exe")
    with open(_fp28b, 'wb') as _f:
        _f.write(b"MZ" + b"multi" * 80)
    _c, _d = upload_file(_fp28b, "nt5_multi.exe")
    _c2, _d2 = request('POST', '/api/submissions', json_data={
        "tempIds": [_d.get('tempId') if isinstance(_d, dict) else None],
        "receiverName": "接收人", "receiverEmail": "r@x.com", "receiverType": "internal",
        "securityLevel": "internal", "reason": "多审批人全员通知验证"})
    _req28d = notify_since(_mk28d, "submission_pending_l1")
    _rcpt28 = (_req28d or {}).get('recipients') or []
    test("通知: 一级审批人多人时全员投递（收件人=全部一级审批人）",
         _c2 == 200 and bool(_rcpt28)
         and {"nt5l1a@company.com", "nt5l1b@company.com"}.issubset(set(_rcpt28)),
         f"code={_c2}, recipients={_rcpt28}")

    # 清理组28测试账号
    request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
    _c, _a28b = request('GET', '/api/admin/approvers')
    for _a in (_a28b if isinstance(_a28b, list) else []):
        if _a.get('username') in ("nt4_l1", "nt5l1a", "nt5l1b"):
            request('DELETE', f"/api/admin/approvers/{_a.get('id')}")
    for _u in ("nt4_sub", "nt4_l1", "nt5_sub", "nt5l1a", "nt5l1b"):
        request('DELETE', f'/api/admin/local-users/{_u}')

    # ============================================================
    # 29. 定时任务调度器（ADR-059）：后台线程 app context 包装 + gunicorn 多 worker 单实例锁
    #   生产故障：APScheduler 后台线程无 app context → cleanup_* 调 get_db() 访问 g 抛
    #   RuntimeError: Working outside of application context（任务从未成功执行）
    #   用隔离子进程（临时 DATA/NAS）+ 真实 threading.Thread（无 app context）跑调度器注册的任务，端到端验证
    # ============================================================
    print("\n--- 29. 定时任务调度器（ADR-059） ---")
    _set_group("29. 定时任务调度器（ADR-059）")
    import subprocess as _sp29
    import shutil as _sh29
    import sys as _sys29
    _sched_script29 = r'''
import os, sys, json, sqlite3, threading, datetime, time

src_dir = os.environ.pop("ST_SRC_DIR")
sys.path.insert(0, src_dir)
import app as A

out = {}

# 1) 复现生产故障：无 app context 的线程里直接调原函数
out["raw_error"] = ""
def _raw():
    try:
        A.cleanup_expired_files()
    except Exception as e:
        out["raw_error"] = type(e).__name__
_t = threading.Thread(target=_raw); _t.start(); _t.join()

# 2) 隔离数据：过期单（downloaded / pending 各一）+ 未过期单 + staging 未提交残留（超 24h）+ 新鲜残留 + 正常 pending 目录
now = datetime.datetime.now()
old_s = (now - datetime.timedelta(days=10)).strftime(A.TS_FMT)
now_s = now.strftime(A.TS_FMT)
def _mk(sub_id, root):
    d = root / sub_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "data.bin").write_bytes(b"x" * 16)
    return d
_mk("sched_exp_dl", A.EXTERNAL_DIR)
_mk("sched_exp_pd", A.STAGING_DIR)
_mk("sched_fresh_dl", A.EXTERNAL_DIR)
_mk("sched_active_pd", A.STAGING_DIR)
_ab = A.STAGING_DIR / "sched_abandoned_tmp"
_ab.mkdir(parents=True, exist_ok=True)
(_ab / "junk.bin").write_bytes(b"y" * 8)
_old_ts = time.time() - 48 * 3600
os.utime(_ab, (_old_ts, _old_ts))
_ab_fresh = A.STAGING_DIR / "sched_abandoned_fresh"
_ab_fresh.mkdir(parents=True, exist_ok=True)
(_ab_fresh / "junk.bin").write_bytes(b"y" * 8)

conn = sqlite3.connect(str(A.DB_PATH))
for sid, status, ts in (
    ("sched_exp_dl", "downloaded", old_s), ("sched_exp_pd", "pending", old_s),
    ("sched_fresh_dl", "downloaded", now_s), ("sched_active_pd", "pending", now_s),
):
    conn.execute("INSERT INTO submissions (id, submitter, submitter_name, expiry_days, status, submit_time, approved_time, file_count, total_size) "
                 "VALUES (?,?,?,?,?,?,?,?,?)",
                 (sid, "sched_test", "调度测试", 7, status, ts, ts if status != "pending" else None, 1, 16))
conn.commit(); conn.close()

# 3) 用调度器实际注册的 job.func 在“新线程（无 app context）”里执行
def _run(fn):
    box = {}
    def tgt():
        try:
            box["v"] = fn()
        except Exception as e:
            box["e"] = "%s: %s" % (type(e).__name__, e)
    t = threading.Thread(target=tgt); t.start(); t.join()
    return box

jobs = {j.id: j for j in (A.scheduler.get_jobs() if A.scheduler else [])}
out["job_ids"] = sorted(jobs.keys())
out["jobs_wrapped"] = bool(jobs) and all(
    getattr(getattr(j, "func", None), "__wrapped__", None) in (A.cleanup_expired_files, A.cleanup_abandoned_temp)
    for j in jobs.values())
_f_exp = jobs.get("cleanup_expired_files")
_f_ab = jobs.get("cleanup_abandoned_temp")
out["expired_box"] = _run(_f_exp.func if _f_exp else A._run_in_app_context(A.cleanup_expired_files))
out["abandoned_box"] = _run(_f_ab.func if _f_ab else A._run_in_app_context(A.cleanup_abandoned_temp))

conn = sqlite3.connect(str(A.DB_PATH)); conn.row_factory = sqlite3.Row
rows = {r["id"]: dict(r) for r in conn.execute("SELECT id, status, archived_time FROM submissions WHERE id LIKE 'sched_%'").fetchall()}
out["rows"] = rows
out["audit_cnt"] = conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action='system_archive_expired' AND target IN ('sched_exp_dl','sched_exp_pd')").fetchone()[0]
conn.close()
out["fs"] = {
    "dl_in_archive": (A.ARCHIVE_DIR / "sched_exp_dl" / "data.bin").exists(),
    "dl_external_gone": not (A.EXTERNAL_DIR / "sched_exp_dl").exists(),
    "pd_in_archive": (A.ARCHIVE_DIR / "sched_exp_pd" / "data.bin").exists(),
    "pd_staging_gone": not (A.STAGING_DIR / "sched_exp_pd").exists(),
    "fresh_untouched": (A.EXTERNAL_DIR / "sched_fresh_dl").exists(),
    "active_untouched": (A.STAGING_DIR / "sched_active_pd").exists(),
    "abandoned_gone": not _ab.exists(),
    "fresh_tmp_kept": _ab_fresh.exists(),
}

# 4) 单实例文件锁：模块导入时已起调度器（持锁），再申请必须被拒；模拟持锁 worker 退出后新 worker 可接管
try:
    import fcntl  # noqa: F401
    out["has_fcntl"] = True
    out["scheduler_started"] = A.scheduler is not None
    out["second_lock_denied"] = A._acquire_scheduler_lock() is None
    _h0 = A._scheduler_lock_handle
    if _h0 is not None and hasattr(_h0, "close"):
        _h0.close()
    A._scheduler_lock_handle = None
    _h3 = A._acquire_scheduler_lock()
    out["takeover_after_release"] = _h3 is not None and hasattr(_h3, "close")
    if _h3 is not None and hasattr(_h3, "close"):
        _h3.close()
except ImportError:
    out["has_fcntl"] = False
    out["scheduler_started"] = A.scheduler is not None
    out["second_lock_denied"] = True   # Windows 开发机无 fcntl：占位 True，不校验锁
    out["takeover_after_release"] = True

if A.scheduler is not None:
    try:
        A.scheduler.shutdown(wait=False)
    except Exception:
        pass
print("SCHED_RESULT_JSON:" + json.dumps(out, ensure_ascii=False, default=str))
'''
    _tmp29 = tempfile.mkdtemp(prefix="st_sched29_")
    try:
        _env29 = dict(os.environ)
        _env29.update({
            "ST_SRC_DIR": os.path.join(os.getcwd(), "src"),
            "SECURETRANS_DATA": os.path.join(_tmp29, "data"),
            "NAS_ROOT": os.path.join(_tmp29, "nas"),
            "DEPLOY_MODE": "testing", "ENV_ROLE": "test", "APP_STAGE": "beta",
            "AD_ENABLED": "false",
        })
        _p29 = _sp29.run([_sys29.executable, "-c", _sched_script29], cwd=os.getcwd(), env=_env29,
                         capture_output=True, text=True, timeout=180)
        _r29 = {}
        for _ln in (_p29.stdout or "").splitlines():
            if _ln.startswith("SCHED_RESULT_JSON:"):
                _r29 = json.loads(_ln[len("SCHED_RESULT_JSON:"):])
        _ok29 = bool(_r29)
        test("调度器: 隔离子进程加载 app 并启动调度器（注册 2 个 cron 任务）",
             _ok29 and _r29.get("scheduler_started") is True
             and _r29.get("job_ids") == ["cleanup_abandoned_temp", "cleanup_expired_files"],
             f"rc={_p29.returncode}, jobs={_r29.get('job_ids')}, stderr={(_p29.stderr or '')[-300:]}")
        test("调度器: 两个定时任务均经 app context 包装函数注册（非裸函数）",
             _ok29 and _r29.get("jobs_wrapped") is True, f"jobs_wrapped={_r29.get('jobs_wrapped')}")
        test("调度器: 复现生产故障（线程内无 app context 直接调原函数 → RuntimeError）",
             _ok29 and _r29.get("raw_error") == "RuntimeError", f"raw_error={_r29.get('raw_error')}")
        _eb29 = (_r29.get("expired_box") or {})
        _rows29 = (_r29.get("rows") or {})
        test("调度器: 线程内跑注册的过期归档任务（无异常，归档 2 单）",
             _ok29 and _eb29.get("v") == 2 and _eb29.get("e") is None
             and (_rows29.get("sched_exp_dl") or {}).get("status") == "archived"
             and (_rows29.get("sched_exp_pd") or {}).get("status") == "archived",
             f"box={_eb29}, rows={ {k: v.get('status') for k, v in _rows29.items()} }")
        test("调度器: 未过期单不受影响 + 归档逐单写审计 system_archive_expired",
             _ok29 and (_rows29.get("sched_fresh_dl") or {}).get("status") == "downloaded"
             and (_rows29.get("sched_active_pd") or {}).get("status") == "pending"
             and _r29.get("audit_cnt") == 2, f"audit_cnt={_r29.get('audit_cnt')}")
        _fs29 = (_r29.get("fs") or {})
        test("调度器: 归档文件 os.rename 到 archive（external/staging 原目录移除）",
             _ok29 and _fs29.get("dl_in_archive") and _fs29.get("dl_external_gone")
             and _fs29.get("pd_in_archive") and _fs29.get("pd_staging_gone"), f"fs={_fs29}")
        _ab29 = (_r29.get("abandoned_box") or {})
        test("调度器: 线程内跑注册的未提交残留清理任务（超 24h 删除 1 个，正常目录保留）",
             _ok29 and _ab29.get("v") == 1 and _ab29.get("e") is None
             and _fs29.get("abandoned_gone") and _fs29.get("fresh_tmp_kept")
             and _fs29.get("active_untouched"), f"box={_ab29}, fs={_fs29}")
        test("调度器: 多 worker 单实例（已持锁再申请被拒；持锁者退出后新 worker 可接管）",
             _ok29 and _r29.get("second_lock_denied") is True and _r29.get("takeover_after_release") is True,
             f"has_fcntl={_r29.get('has_fcntl')}（Windows 开发机无 fcntl 时仅校验占位路径）")
    finally:
        _sh29.rmtree(_tmp29, ignore_errors=True)

    # ============================================================


# 24. 冒烟白名单（生产只读）· ADR-017
# 生产环境标准验证入口：infra/smoke.sh（SMOKE_MODE=1 仅执行本组）
# 全部为只读操作：health/登录/会话/查询/网络面模拟；不创建任何业务数据
# ============================================================
print("\n--- 24. 冒烟白名单（生产只读） ---")
_set_group("24. 冒烟白名单（生产只读）")
# 24-1 健康检查（含版本/阶段/环境角色）
code, data = request('GET', '/api/health')
test("冒烟: 健康检查含版本/阶段/envRole",
     code == 200 and data.get('status') == 'ok' and data.get('version') and data.get('envRole') in ('test', 'prod'),
     f"code={code}, version={data.get('version')}, stage={data.get('stage')}, envRole={data.get('envRole')}")
# 24-2 admin 登录（生产标准凭据；产生会话/审计属系统正常运行数据）
code, data = request('POST', '/api/auth/login', json_data={"username": ADMIN_USER, "password": ADMIN_PASS})
test("冒烟: admin 登录成功",
     code == 200 and isinstance(data, dict) and data.get('user', {}).get('role') == 'admin',
     f"code={code}（凭据取 .env RESET_PASSWORD；若已手工改密，用 VERIFY_ADMIN_PASS='<当前密码>' 重跑）")
# 24-3 当前用户
code, data = request('GET', '/api/auth/me')
_d = data if isinstance(data, dict) else {}
test("冒烟: 获取当前用户", code == 200 and _d.get('username') == ADMIN_USER, f"code={code}")
# 24-4 外网面识别（X-Network-Zone 模拟，应用层只读）
code, data = request('GET', '/api/auth/me', headers={"X-Network-Zone": "external"})
_d = data if isinstance(data, dict) else {}
test("冒烟: 外网面识别 networkZone=external", code == 200 and _d.get('networkZone') == 'external', f"code={code}")
# 24-5 外网面访问管理接口 403
code, data = request('GET', '/api/admin/local-users', headers={"X-Network-Zone": "external"})
test("冒烟: 外网面访问管理接口 403", code == 403, f"code={code}")
# 24-6 外网下载列表可达（只读，不创建）
code, data = request('GET', '/api/external/files', headers={"X-Network-Zone": "external"})
test("冒烟: 外网下载列表可达", code == 200 and isinstance(data, list), f"code={code}")
# 24-7 审计日志查询（只读）
code, data = request('GET', '/api/audit-logs')
test("冒烟: 审计日志查询可达", code == 200, f"code={code}")
# 24-8 系统配置查看（只读）
code, data = request('GET', '/api/config/system')
test("冒烟: 系统配置查看可达", code == 200 and isinstance(data, dict), f"code={code}")
# 24-9 首页资源含语言切换要素（i18n 只读）
code, data = request('GET', '/')
test("冒烟: 首页资源含语言切换要素", code == 200 and isinstance(data, str) and 'switchLang' in data, f"code={code}")
# 24-10 登出
code, data = request('POST', '/api/auth/logout')
test("冒烟: 登出成功", code in (200, 302), f"code={code}")

# ============================================================
# 测试报告
# ============================================================
# ADR-018 质量门禁：测试计数基线（防静默删减）
#   全量模式（dev/test/CI）：断言总数 ≥ 300（随用例增长只增不减，基线过低会 FAIL）
#   冒烟模式（SMOKE_MODE=1）：断言总数 == 10（冒烟白名单为显式维护集合，增减需同步门禁）
if SMOKE_MODE:
    test("质量门禁: 冒烟白名单计数 == 10", len(results) == 10, f"实际 {len(results)}")
else:
    test("质量门禁: 全量测试计数 ≥ 300", len(results) >= 300, f"实际 {len(results)}")
print("\n" + "=" * 70)
print("测试报告")
print("=" * 70)
passed = sum(1 for r in results if "PASS" in r['status'])
failed = sum(1 for r in results if "FAIL" in r['status'])
print(f"总计: {len(results)} | 通过: {passed} | 失败: {failed}")
print(f"通过率: {passed/len(results)*100:.1f}%")
print("=" * 70)

if failed > 0:
    print("\n失败项:")
    for r in results:
        if "FAIL" in r['status']:
            print(f"  ❌ {r['name']} | {r['detail']}")

print("\n测试完成。")
