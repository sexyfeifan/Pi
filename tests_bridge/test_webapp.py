"""Run in the Cue 2.1.0 image with --network none. Neither ASGI app opens a socket."""
import ipaddress
import os
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

if not find_spec('cinebridge'):
    raise unittest.SkipTest('Use the original Cue 2.1.0 image with --network none')

import httpx

from cinebridge import __version__
from nasbridge import webapp, worker

SITE = 'pi.local:8766'
ORIGIN = 'http://' + SITE
GET = {'X-Cue-Request': '1'}
POST = {**GET, 'Origin': ORIGIN, 'Sec-Fetch-Site': 'same-origin'}
DOWNLOAD = '/api/nas/download'
SWITCH = '/api/nas/switch'
REPLACE = '/api/nas/replace'
DELETE_PREVIEW = '/api/nas/delete-preview'
DELETE = '/api/nas/delete'
TASKS = '/api/nas/tasks'
MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40
JOB_ID = 'b' * 32
CONFIRMATION = '0123456789abcdef' * 4


class Recorder:
    """Replace only the storage/download boundary. Validate real worker request parsing."""
    ready = {'thunder': True, 'motrix': True}

    def __init__(self):
        self.orders = []
        self.sources = []
        self.plans = []
        self.actions = []
        self.rows = []
        self.decline = False

    def tasks(self):
        return self.rows

    async def submit(self, magnet, title, downloader, kind, *, source_rid=None, auto_candidates=None):
        if self.decline:
            raise worker.Declined('未投递')
        self.sources.append(source_rid)
        self.plans.append(auto_candidates)
        self.orders.append((magnet, title, downloader, kind))
        task = dict(id='fixture', title=title, kind=kind, status='queued',
                    downloader='thunder' if downloader == 'auto' else downloader,
                    progress=None, message='', created_at=1)
        self.rows.append(task)
        return dict(task=task, duplicate=False)

    async def switch(self, jid):
        if self.decline:
            raise worker.Declined('未投递')
        self.actions.append(('switch', jid))
        return dict(task=dict(id=jid, downloader='motrix'), duplicate=False)

    async def replace(self, jid, rid, magnet, title, **options):
        if self.decline:
            raise worker.Declined('未投递')
        action = ('replace', jid, rid, magnet, title)
        self.actions.append((*action, options) if options else action)
        return dict(task=dict(id=jid, title=title), duplicate=True)

    async def delete_preview(self, jid):
        if self.decline:
            raise worker.Declined('未投递')
        self.actions.append(('delete-preview', jid))
        return dict(id=jid, confirmation=CONFIRMATION, name='样片.mkv')

    async def delete(self, jid, confirmation):
        if self.decline:
            raise worker.Declined('未投递')
        self.actions.append(('delete', jid, confirmation))
        return dict(id=jid, deleted=True)


class WebAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {"PI_MODE": "both"}))
        sandbox = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.multiple(webapp, SITE=SITE, LAN=(ipaddress.ip_network('127.0.0.0/24'),), EDGE_HOST='pi.example.org', EDGE_ORIGIN='https://pi.example.org', EDGE_PEER='127.0.0.15'))
        app = webapp.create_app(directory=Path(sandbox), worker=False, use_default_source=False, demo_mode=False)
        self.app = webapp.attach(app)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(self.local_client())
        self.jobs = Recorder()
        self.api = worker.build(self.jobs)
        # Keep the real webapp.forward, request encoding, worker Order model and responses.
        # Replace the Unix socket transport with an in-memory ASGI hop; no worker lifespan.
        self.transport = self.enterContext(patch.object(
            webapp.httpx, 'AsyncHTTPTransport', side_effect=lambda **kw: httpx.ASGITransport(app=self.api)))
        self.store = app.state.store
        self.rid = self.store.cache_resource({'title': '样片', 'magnet': MAGNET}, 'fixture')['id']
        self.commands = [(DOWNLOAD, {'rid': self.rid}), (SWITCH, {'id': JOB_ID}),
                         (REPLACE, {'id': JOB_ID, 'rid': self.rid}),
                         (DELETE_PREVIEW, {'id': JOB_ID}),
                         (DELETE, {'id': JOB_ID, 'confirmation': CONFIRMATION})]

    def local_client(self, addr='127.0.0.24'):
        transport = httpx.ASGITransport(app=self.app, client=(addr, 4567))
        return httpx.AsyncClient(transport=transport, base_url=ORIGIN, trust_env=False)

    async def test_native_cue_and_frontend_contract(self):
        h = (await self.client.get('/healthz')).json()
        self.assertEqual(h['app'], 'Pi')
        self.assertEqual((h['version'], h['demo_mode']), (__version__, False))
        state = (await self.client.get('/api/cue/state', headers=GET)).json()
        self.assertEqual(state['mode'], 'magnet')
        self.assertFalse(state['has_115'])
        self.assertFalse(state['tasks'])
        ui = (await self.client.get('/static/app.js')).text
        for selector in ('copy-magnet', 'copy-raw-magnet', 'data-row-rid', 'data-magnet', 'row-actions'):
            self.assertIn(selector, ui)
        self.transport.assert_not_called()

    async def test_cue_search_to_worker_and_task_list(self):
        imported = await self.client.post('/api/import', headers=POST, json={'title': '离线样片', 'magnet': MAGNET})
        self.assertEqual(imported.status_code, 200)
        search = await self.client.get('/api/search', headers=GET, params={'q': '离线样片'})
        hit = search.json()['items'][0]
        self.assertEqual(hit['id'], imported.json()['id'])
        r = await self.client.post(DOWNLOAD, headers=POST, json={
            'rid': hit['id'], 'title': '界面上的文件名', 'kind': 'movie', 'downloader': 'auto'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.jobs.orders, [(MAGNET, hit['title'], 'auto', 'movie')])
        self.assertEqual(self.jobs.sources, [hit['id']])
        self.assertFalse(r.json()['duplicate'])
        self.assertEqual(r.json()['task']['downloader'], 'thunder')
        self.transport.assert_called_once_with(uds=webapp.SOCKET, retries=0)
        listed = await self.client.get(TASKS, headers=GET)
        self.assertEqual(listed.json(), {'tasks': [r.json()['task']], 'ready': self.jobs.ready, 'engines': ['thunder', 'motrix']})
        self.assertEqual(self.store.tasks(), [])
        for response in (r, listed):
            self.assertNotIn('magnet:', response.text)
            self.assertEqual(response.headers['cache-control'], 'no-store')

    async def test_auto_source_freezes_only_known_eligible_rids(self):
        def resource(letter, year, release):
            return self.store.cache_resource({
                'title': '离线样片', 'year': year,
                'name': f'离线样片.{year}.{release}',
                'magnet': 'magnet:?xt=urn:btih:' + letter * 40,
            }, 'fixture')['id']

        first = resource('a', 2024, '2160p.国语')
        other_year = resource('b', 2022, '1080p.国语')
        wrong_quality = resource('c', 2024, '720p.国语')
        wrong_language = resource('d', 2024, '1080p.英文')
        eligible = resource('e', 2024, '1080p.国语')
        data = {'rid': first, 'auto_source': {
            'languages': ['zh-audio'], 'qualities': [2160, 1080],
            'candidates': [first, other_year, wrong_quality, wrong_language, eligible, eligible],
        }}
        result = await self.client.post(DOWNLOAD, headers=POST, json=data)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.jobs.plans, [[{'rid': eligible, 'title': '离线样片', 'digest': 'e'*40}]])
        for private in (eligible, 'e'*40, 'magnet:', 'auto_candidates'):
            self.assertNotIn(private, result.text)

    async def test_auto_source_does_not_accept_custom_links_or_external_fields(self):
        for data in [
            {'magnet': MAGNET, 'auto_source': {'candidates': []}},
            {'rid': self.rid, 'auto_source': True},
            {'rid': self.rid, 'auto_candidates': []},
            {'rid': self.rid, 'auto_source': {'candidates': [MAGNET]}},
            {'rid': self.rid, 'auto_source': {'candidates': [], 'directory': 'x'}},
            {'rid': self.rid, 'auto_source': {'candidates': ['x'] * 21}},
        ]:
            r = await self.client.post(DOWNLOAD, headers=POST, json=data)
            self.assertEqual(r.status_code, 422)
            self.assertNotIn('magnet:', r.text)
        self.transport.assert_not_called()

    async def test_ready_watchlist_and_tv(self):
        sid = self.store.save_subscription(dict(user_id='fixture', enabled=True))['id']
        self.app.state.engine.ingest(sid, [dict(subject_id='100', title='样片 第一季')])
        with self.store.write_db() as db:
            db.execute("UPDATE watchlist SET status='ready_magnet',best_magnet=? WHERE subscription_id=?",
                       (MAGNET, sid))
        state = (await self.client.get('/api/cue/state', headers=GET)).json()
        item = state['watchlist'][0]
        r = await self.client.post(DOWNLOAD, headers=POST, json={
            'magnet': item['best_magnet'], 'title': '显示标题', 'downloader': 'motrix', 'kind': 'tv'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.jobs.orders, [(MAGNET, '样片 第一季', 'motrix', 'tv')])
        self.assertEqual(self.jobs.sources, [None])
        self.assertNotIn('magnet:', r.text)
        self.assertEqual(self.store.watchlist()[0]['status'], 'ready_magnet')

    async def test_explicit_thunder_and_server_title_limit(self):
        rid = self.store.cache_resource({'title': '名' * 205, 'magnet': MAGNET}, 'fixture')['id']
        r = await self.client.post(DOWNLOAD, headers=POST, json={'rid': rid, 'downloader': 'thunder'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.jobs.orders, [(MAGNET, '名' * 200, 'thunder', 'movie')])

    async def test_switch_and_replace_only_use_stored_sources(self):
        for jid in [JOB_ID, 'Legacy_job-01', 'z' * 128]:
            switched = await self.client.post(SWITCH, headers=POST, json={'id': jid})
            replaced = await self.client.post(REPLACE, headers=POST, json={'id': jid, 'rid': self.rid})
            for response in (switched, replaced):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['task']['id'], jid)
                self.assertNotIn('magnet:', response.text)
                self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertFalse(switched.json()['duplicate'])
            self.assertTrue(replaced.json()['duplicate'])
            self.assertEqual(replaced.json()['task']['title'], '样片')
            self.assertEqual(self.jobs.actions[-2:], [
                ('switch', jid), ('replace', jid, self.rid, MAGNET, '样片')])
        self.assertEqual(self.jobs.orders, [])

    async def test_replace_with_explicit_downloader_keeps_server_source(self):
        for engine in ('thunder', 'motrix'):
            r = await self.client.post(REPLACE, headers=POST, json={
                'id': JOB_ID, 'rid': self.rid, 'downloader': engine})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self.jobs.actions[-1], (
                'replace', JOB_ID, self.rid, MAGNET, '样片', {'downloader': engine}))
            self.assertNotIn('magnet:', r.text)

    async def test_preview_and_confirm_are_separate_uncached_posts(self):
        for path in (DELETE_PREVIEW, DELETE):
            r = await self.client.get(path, headers=GET)
            self.assertEqual(r.status_code, 405)
        self.transport.assert_not_called()
        preview = await self.client.post(DELETE_PREVIEW, headers=POST, json={'id': JOB_ID})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()['confirmation'], CONFIRMATION)
        self.assertEqual(self.jobs.actions, [('delete-preview', JOB_ID)])
        result = await self.client.post(DELETE, headers=POST, json={
            'id': JOB_ID, 'confirmation': preview.json()['confirmation']})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()['deleted'])
        self.assertNotIn(CONFIRMATION, result.text)
        self.assertEqual(self.jobs.actions, [
            ('delete-preview', JOB_ID), ('delete', JOB_ID, CONFIRMATION)])
        self.assertFalse(self.jobs.orders)
        for response in (preview, result):
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertNotIn('magnet:', response.text)

    async def test_confirmation_is_required_strict_lowercase_and_never_echoed(self):
        for body in (
            '{"id":"' + JOB_ID + '","confirmation":"' + CONFIRMATION + '","confirmation":"other"}',
            '{"id":"' + JOB_ID + '"}',
        ):
            r = await self.client.post(DELETE, headers={**POST, 'Content-Type': 'application/json'},
                                       content=body)
            self.assertEqual(r.status_code, 422)
            self.assertNotIn(CONFIRMATION, r.text)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.api),
                                     base_url='http://worker') as c:
            for value in [None, False, [], {}, 123, '', CONFIRMATION.upper(), 'z' * 64,
                          'a' * 63, 'a' * 65, CONFIRMATION + '\n', ' ' + CONFIRMATION]:
                payload = {'id': JOB_ID, 'confirmation': value}
                for response in (await self.client.post(DELETE, headers=POST, json=payload),
                                 await c.post('/delete', json=payload)):
                    self.assertEqual(response.status_code, 422)
                    self.assertNotIn(CONFIRMATION, response.text)
        self.transport.assert_not_called()
        self.assertFalse(self.jobs.actions)

    async def test_reject_untrusted_action_fields_and_missing_resources(self):
        bad_rid = self.store.cache_resource({'title': '无效', 'magnet': 'bad'}, 'fixture')['id']
        for path, valid in self.commands[1:]:
            invalid = [[], {}, {'rid': self.rid}, {**valid, 'title': '伪造标题'},
                       {**valid, 'kind': 'movie'}, {**valid, 'magnet': MAGNET},
                       {**valid, 'files': ['file']}, {**valid, 'directory': '/tmp'}]
            invalid.extend({**valid, 'id': v} for v in [
                '', 42, None, [], '中', '../escape', 'a\n', 'a b', 'a' * 129])
            if path == REPLACE:
                invalid.append({'id': JOB_ID})
                invalid.extend({**valid, 'downloader': v} for v in [
                    'auto', '', 'unknown', 'THUNDER', None, 42])
                invalid.extend({**valid, 'rid': v} for v in [
                    '', 42, None, [], 'missing', bad_rid, 'a' * 257, 'r/path', MAGNET])
            else:
                invalid.append({**valid, 'downloader': 'motrix'})
                invalid.append({**valid, 'rid': self.rid})
                if path == DELETE_PREVIEW:
                    invalid.append({**valid, 'confirmation': CONFIRMATION})
                if path == DELETE:
                    invalid.append({'confirmation': CONFIRMATION})
            for payload in invalid:
                with self.subTest(path=path, payload=payload):
                    r = await self.client.post(path, headers=POST, json=payload)
                    self.assertEqual(r.status_code, 422)
                    self.assertNotIn('magnet:', r.text)
        with patch.object(self.app.state.engine, 'resolve', side_effect=ValueError('secret=' + MAGNET)):
            r = await self.client.post(REPLACE, headers=POST, json={'id': JOB_ID, 'rid': self.rid})
            self.assertEqual(r.status_code, 422)
            self.assertNotIn('secret', r.text)
            self.assertNotIn('magnet:', r.text)
        self.transport.assert_not_called()

    async def test_worker_rejects_unexpected_or_malformed_fields_privately(self):
        source = dict(rid=self.rid, magnet=MAGNET, title='样片')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.api),
                                     base_url='http://worker') as c:
            for path, data in [
                ('/switch', {'id': JOB_ID, 'magnet': MAGNET}),
                ('/switch', {'id': 'x' * 129}),
                ('/replace', {**source, 'id': '../bad'}),
                ('/replace', {**source, 'id': JOB_ID, 'rid': 'invalid/id'}),
                ('/replace', {**source, 'id': JOB_ID, 'token': 'private-token'}),
                ('/replace', {**source, 'id': JOB_ID, 'downloader': 'auto'}),
                ('/replace', {**source, 'id': JOB_ID, 'downloader': None}),
                ('/replace', {**source, 'id': JOB_ID, 'magnet': MAGNET + 'x' * 16384}),
                ('/delete-preview', {'id': JOB_ID, 'confirmation': CONFIRMATION}),
                ('/delete-preview', {'id': '../bad'}),
                ('/delete', {'id': JOB_ID}),
                ('/delete', {'id': '../bad', 'confirmation': CONFIRMATION}),
                ('/delete', {'id': JOB_ID, 'confirmation': CONFIRMATION, 'files': ['/tmp']}),
                ('/download', {**source, 'downloader': 'auto', 'kind': 'tv', 'id': JOB_ID}),
            ]:
                r = await c.post(path, json=data)
                self.assertEqual(r.status_code, 422)
                self.assertNotIn('magnet:', r.text)
                self.assertNotIn('private-token', r.text)
                self.assertNotIn(CONFIRMATION, r.text)
        self.assertFalse(self.jobs.actions or self.jobs.orders)

    async def test_invalid_input_is_not_forwarded(self):
        bad = self.store.cache_resource({'title': '无效', 'magnet': 'not-a-magnet'}, 'fixture')['id']
        for payload in [None, [], {}, {'rid': 'missing'}, {'rid': bad}, {'rid': 'x' * 257},
                        {'magnet': MAGNET}, {'rid': self.rid, 'magnet': MAGNET},
                        {'rid': self.rid, 'title': 123}, {'rid': self.rid, 'kind': 'unknown'},
                        {'rid': self.rid, 'downloader': 'other'}, {'rid': self.rid, 'directory': 'arbitrary'}]:
            with self.subTest(payload_type=type(payload).__name__):
                r = await self.client.post(DOWNLOAD, headers=POST, json=payload)
                self.assertIn(r.status_code, (400, 422))
                self.assertNotIn('magnet:', r.text)
        for path, _ in self.commands:
            for body, mime, expected in [('{}', 'text/plain', 400), ('{', 'application/json', 422),
                                        ('{"id":"a","id":"b"}', 'application/json', 422),
                                        ('x' * 24001, 'application/json', 400)]:
                r = await self.client.post(path, headers={**POST, 'Content-Type': mime}, content=body)
                self.assertEqual(r.status_code, expected)
        self.transport.assert_not_called()

    async def test_same_origin_and_lan_required(self):
        for headers in [GET, {'Origin': ORIGIN}, {**POST, 'Origin': 'https://other.invalid'},
                        {**POST, 'Sec-Fetch-Site': 'cross-site'}, {**POST, 'Host': 'other.invalid'},
                        {**POST, 'X-Forwarded-For': '127.0.0.24'}, {**POST, 'X-Real-IP': '127.0.0.24'}]:
            for path, data in self.commands:
                with self.subTest(path=path, fields=sorted(headers)):
                    r = await self.client.post(path, headers=headers, json=data)
                    self.assertEqual(r.status_code, 403)
        for headers in [{}, {**GET, 'Origin': 'https://other.invalid'}, {**GET, 'Sec-Fetch-Site': 'cross-site'}]:
            self.assertEqual((await self.client.get(TASKS, headers=headers)).status_code, 403)
        async with self.local_client('198.51.100.33') as outside:
            self.assertEqual((await outside.get(TASKS, headers=GET)).status_code, 403)
            for path, data in self.commands:
                self.assertEqual((await outside.post(path, headers=POST, json=data)).status_code, 403)
        self.transport.assert_not_called()

    async def test_decline_and_offline_are_distinct(self):
        self.jobs.decline = True
        for path, data in self.commands:
            declined = await self.client.post(path, headers=POST, json=data)
            self.assertEqual((declined.status_code, declined.json()['detail']), (409, '未投递'))
        self.transport.side_effect = httpx.ConnectError('internal socket error')
        for path, data in self.commands:
            offline = await self.client.post(path, headers=POST, json=data)
            self.assertEqual(offline.status_code, 503)
            self.assertNotIn('internal', offline.text)
        self.assertFalse(self.jobs.orders or self.jobs.actions)

    async def test_status_snapshot_is_only_consulted_on_authenticated_read(self):
        with patch.object(webapp.library_status, "annotate") as decorate:
            self.assertEqual((await self.client.get(TASKS)).status_code, 403)
            decorate.assert_not_called()
            self.assertEqual((await self.client.get(TASKS, headers=GET)).status_code, 200)
            decorate.assert_called_once_with([])

    async def test_lucky_https_requires_exact_peer_port_and_authenticated_origin(self):
        host = "pi.example.org:8443"
        edge = "https://" + host
        self.enterContext(patch.multiple(webapp, PROXY_MODE="lucky", EDGE_HOST=host, EDGE_ORIGIN=edge))
        header = {"X-Forwarded-Proto": "https", "Origin": edge, **GET}
        peer = httpx.ASGITransport(app=self.app, client=(webapp.EDGE_PEER, 42000))
        pw = "local-test-password"
        self.assertEqual((await self.client.post("/api/cue/remote-access", headers=POST,
                         json={"enabled": True, "password": pw})).status_code, 200)
        async with httpx.AsyncClient(transport=peer, base_url=edge, headers=header) as c:
            self.assertEqual((await c.get("/")).status_code, 401)
            self.assertEqual((await c.get(TASKS)).status_code, 401)
            self.assertEqual((await c.get("/", headers={"Host": "pi.example.org"})).status_code, 403)
            self.assertEqual((await c.get("/", headers={"X-Forwarded-Proto": ""})).status_code, 403)
            response = await c.post("/api/auth/login", json={"password": pw})
            self.assertEqual(response.status_code, 200)
            self.assertIn("Secure", response.headers["set-cookie"])
            self.assertIn("HttpOnly", response.headers["set-cookie"])
            self.assertTrue((await c.get("/api/cue/state")).json()["is_external_request"])
            self.assertEqual((await c.get(TASKS)).status_code, 200)
            for h in ({"Origin": "https://pi.example.org"}, {"X-Cue-Request": ""},
                      {"X-Forwarded-Proto": "http"}, {"Sec-Fetch-Site": "cross-site"}):
                self.assertEqual((await c.post(DOWNLOAD, headers=h, json={})).status_code, 403)
            self.assertEqual((await c.post("/api/auth/logout", json={})).status_code, 200)
            self.assertEqual((await c.get(TASKS)).status_code, 401)
        self.assertFalse(self.jobs.orders or self.jobs.actions)

    async def test_public_route_requires_tunnel_and_password(self):
        edge = 'https://' + webapp.EDGE_HOST
        h = {'X-Forwarded-Proto':'https', 'CF-Ray':'simulated', 'CF-Connecting-IP':'203.0.113.80',
             'Origin':edge,'Sec-Fetch-Site':'same-origin','X-Cue-Request':'1'}
        transport=httpx.ASGITransport(app=self.app, client=(webapp.EDGE_PEER,12345))
        async with httpx.AsyncClient(base_url=edge,transport=transport,headers=h) as c:
            self.assertEqual((await c.get('/')).status_code,403)
            pw='test-only-local-password'
            r=await self.client.post('/api/cue/remote-access',headers=POST,json={'enabled':True,'password':pw})
            self.assertEqual(r.status_code,200)
            for path in ['/', '/api/cue/state','/api/nas/tasks','/static/app.js','/api/cue/shortcut?key=ignored', '/api/yingyu/poster/' + 'a' * 32]:
                self.assertEqual((await c.get(path)).status_code,401,path)
            for path, data in self.commands:
                self.assertEqual((await c.post(path, json=data)).status_code, 401)
            self.assertEqual((await c.get('/',headers={'X-Forwarded-Proto':'http'})).status_code,308)
            self.assertEqual((await c.get('/',headers={'CF-Ray':''})).status_code,403)
            a=await c.post('/api/auth/login',json={'password':pw})
            self.assertEqual(a.status_code,200)
            self.assertIn('Secure',a.headers['set-cookie'])
            self.assertIn('HttpOnly',a.headers['set-cookie'])
            self.assertEqual((await c.get('/')).status_code,200)
            self.assertEqual((await c.get(TASKS)).status_code,200)
            poster = '/api/yingyu/poster/' + 'a' * 32
            with patch('nasbridge.yingyu.Boards.image', AsyncMock(return_value=('image/jpeg', b'fixture'))):
                image = await c.get(poster)
                self.assertEqual(image.status_code, 200)
                self.assertEqual(image.headers['cache-control'], 'private, max-age=1800')
            with patch('nasbridge.yingyu.Boards.image', AsyncMock(return_value=None)):
                self.assertEqual((await c.get(poster)).headers['cache-control'], 'private, no-store')
            for path, data in self.commands:
                for extra in [{'Origin': 'https://example.com'}, {'Origin': ''}, {'X-Cue-Request': ''},
                              {'Sec-Fetch-Site': 'cross-site'}, {'CF-Ray': ''}]:
                    self.assertEqual((await c.post(path, headers=extra, json=data)).status_code, 403)
            self.assertFalse(self.jobs.orders or self.jobs.actions)
            for path, data in self.commands:
                r = await c.post(path, json=data)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers['cache-control'], 'private, no-store')
                self.assertNotIn('magnet:', r.text)
            self.assertEqual(len(self.jobs.orders),1)
            self.assertEqual(len(self.jobs.actions), 4)
            outside = httpx.ASGITransport(app=self.app,client=('127.0.0.200',1200))
            async with httpx.AsyncClient(base_url=edge,transport=outside,headers=h,cookies=c.cookies) as untrusted:
                self.assertEqual((await untrusted.get(TASKS)).status_code,403)
            self.assertEqual((await c.post('/api/auth/logout',json={})).status_code,200)
            self.assertEqual((await c.get(TASKS)).status_code,401)
