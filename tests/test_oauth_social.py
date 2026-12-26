import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from app.oauth_social import SocialOAuth, OAuthError

PUBLIC = 'https://social.exemplo.com.br'
BASE = 'http://127.0.0.1:19999'

class SocialOAuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p = Path(self.tmp.name)
        (p/'key').write_text('technical-key')
        self.now = 1000
        self.calls = []
        self.account = []
        self.o = SocialOAuth(db=p/'states', key_path=p/'key', base=BASE, public_url=PUBLIC, clock=lambda: self.now, transport=self.transport)
        self.operator = 'a'*43

    def tearDown(self): self.tmp.cleanup()

    def transport(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if '/social-connect/' in path:
            self.account = [{'id':'postiz-id', 'name':'Conta', 'identifier':'instagram-standalone', 'disabled':False}]
            return {'id':'postiz-id', 'internalId':'provider-id', 'providerIdentifier':'instagram-standalone'}
        if path.endswith('/integrations'): return self.account
        provider = path.split('/')[-1]
        host = 'www.instagram.com' if provider == 'instagram-standalone' else 'www.tiktok.com'
        callback = '/integrations/social/'+provider+('/' if provider == 'tiktok-business' else '')
        client = 'client_id' if provider == 'instagram-standalone' else 'client_key'
        return {'url':'https://'+host+'/oauth/authorize?'+urlencode({'state':'upstream-state','redirect_uri':PUBLIC+callback, client:'real-looking-client'})}

    def start(self, provider='instagram-standalone'):
        url = self.o.iniciar(provider, self.operator)
        return parse_qs(urlsplit(url).query)['state'][0]

    def test_success_replaces_state_and_verifies_live_account(self):
        state = self.start()
        self.assertNotEqual(state, 'upstream-state')
        result = self.o.terminar('instagram-standalone', self.operator, state, 'code')
        self.assertEqual(result['provider_account_id'], 'provider-id')
        self.assertEqual(result['id'], 'postiz-id')
        post = self.calls[-2]
        self.assertEqual(post[2]['json']['state'], 'upstream-state')
        with self.assertRaises(OAuthError): self.o.terminar('instagram-standalone', self.operator, state, 'code')

    def test_expiration_operator_provider(self):
        state = self.start()
        with self.assertRaises(OAuthError): self.o.terminar('instagram-standalone', 'b'*43, state, 'code')
        with self.assertRaises(OAuthError): self.o.terminar('tiktok-business', self.operator, state, 'code')
        self.now += 600
        with self.assertRaises(OAuthError): self.o.terminar('instagram-standalone', self.operator, state, 'code')
        self.assertFalse(any('/social-connect/' in x[1] for x in self.calls))

    def test_tiktok_url_and_incomplete_credentials(self):
        state = self.start('tiktok-business')
        self.assertEqual(len(state), 43)
        def bad(*a, **k):
            return {'url':'https://www.instagram.com/oauth?'+urlencode({'state':'s', 'redirect_uri':PUBLIC+'/integrations/social/instagram-standalone', 'client_id':'undefined'})}
        self.o.transport = bad
        with self.assertRaises(OAuthError): self.start()

    def test_destino_do_postiz_so_loopback_ou_servico_do_compose(self):
        p = Path(self.tmp.name)
        for ruim in ('https://postiz.exemplo.com.br', 'http://postiz.exemplo.com.br', 'http://10.0.0.5:5000', 'http://u:s@postiz:5000', 'http://postiz:5000/x', 'http://2130706433', ''):
            with self.subTest(ruim=ruim), self.assertRaises(ValueError):
                SocialOAuth(db=p/'s2', key_path=p/'key', base=ruim, public_url=PUBLIC)
        SocialOAuth(db=p/'s2', key_path=p/'key', base='http://postiz:5000', public_url=PUBLIC)

    def test_wrong_redirect_and_invalid_code(self):
        self.o.transport = lambda *a, **k: {'url':'https://evil.example/?state=s'}
        with self.assertRaises(OAuthError): self.start()
        self.o.transport = self.transport
        state = self.start()
        with self.assertRaises(OAuthError): self.o.terminar('instagram-standalone', self.operator, state, '')

    def test_refuses_unverified_account(self):
        orig = self.transport
        def not_visible(method, path, **kwargs):
            result = orig(method, path, **kwargs)
            if path.endswith('/integrations'): return []
            return result
        self.o.transport = not_visible
        state = self.start()
        with self.assertRaises(OAuthError): self.o.terminar('instagram-standalone', self.operator, state, 'code')

class YoutubeChannelTest(unittest.TestCase):
    CHANNEL = 'UC' + 'a' * 22

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = Path(self.tmp.name)
        (p/'key').write_text('technical-key')
        self.pages, self.connected, self.calls = [{'id': self.CHANNEL, 'name': 'Aurora'}], {'success': True}, []
        self.o = SocialOAuth(db=p/'states', key_path=p/'key', base=BASE, public_url=PUBLIC, clock=lambda: 1000, transport=self.transport)

    def transport(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get('json')))
        if path.endswith('/social-connect/youtube'):
            return {'id': 'postiz-yt', 'internalId': 'google-user', 'providerIdentifier': 'youtube', 'inBetweenSteps': True, 'pages': self.pages}
        if path.endswith('/provider/postiz-yt/connect'): return self.connected
        if path.endswith('/integrations'):
            return [{'id': 'postiz-yt', 'name': 'Aurora', 'identifier': 'youtube', 'disabled': False}]
        return {'url': 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode({'state': 'upstream-state', 'redirect_uri': PUBLIC + '/integrations/social/youtube', 'client_id': 'real-looking-client'})}

    def finish(self):
        state = parse_qs(urlsplit(self.o.iniciar('youtube', 'a'*43)).query)['state'][0]
        return self.o.terminar('youtube', 'a'*43, state, 'code')

    def test_confirms_the_channel_chosen_at_google(self):
        self.assertEqual(self.finish()['provider_account_id'], self.CHANNEL)
        self.assertIn(('POST', '/api/integrations/public/provider/postiz-yt/connect', {'state': 'upstream-state', 'id': self.CHANNEL}), self.calls)

    def test_refuses_when_the_channel_is_not_certain(self):
        for pages in ([], None, [{'id': 'outro'}], [{'id': self.CHANNEL}, {'id': 'UC' + 'b' * 22}]):
            with self.subTest(pages=pages):
                self.pages, self.calls = pages, []
                with self.assertRaises(OAuthError): self.finish()
                self.assertFalse(any(path.endswith('/connect') for _, path, _ in self.calls))

    def test_refuses_when_postiz_does_not_confirm(self):
        self.connected = {'success': False}
        with self.assertRaises(OAuthError): self.finish()

if __name__ == '__main__': unittest.main()
