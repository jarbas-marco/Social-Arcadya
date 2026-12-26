import json, tempfile, unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from dataclasses import replace
from app import ads_canais_oauth as oauth
from app.auth import SessaoAtiva, criar_usuario
from app.config import load_config, gerar_segredos
from app.conectores import salvar_app_oauth_google, GADS_SCOPE
from app.marcas import criar_marca
from app.db import init_db, connect

class ConsentimentoGestaoTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);d=Path(self.tmp.name)
        self.cfg=load_config({"SOCIAL_PUBLIC_URL":"https://social.example.test","SOCIAL_CONFIG_DIR":str(d/'config'),"SOCIAL_STATE_DIR":str(d/'state'),"SOCIAL_POSTIZ_URL":"http://127.0.0.1:19999"})
        gerar_segredos(self.cfg.config_dir);init_db(self.cfg.db_path)
        m=criar_marca(self.cfg.db_path,slug='minha-marca',nome='Central sintética')
        u=criar_usuario(self.cfg.db_path,username='gestor_teste',nome='Operador sintético',senha='AmbienteDescartavel!998',papel='aprovador',marcas_slugs=['minha-marca'])
        self.s=SessaoAtiva('sid',u['id'],'gestor_teste','Operador sintético','aprovador','csrf',(m['id'],),9999999999)
        self.conta='1234567890'; self.arq=self.cfg.config_dir/'alcadas-ads-canais.json'
        self.acl={p:{"contas":[self.conta],"administrar_conta":[self.s.username],"autorizar_verba":[]} for p in oauth.REDE}
        self.gravar()
        salvar_app_oauth_google(self.cfg,client_id='identidade-de-teste.apps.googleusercontent.com',client_secret='segredo-ficticio-do-cliente')
    def gravar(self):
        self.arq.write_text(json.dumps({"versao":1,**self.acl}));self.arq.chmod(0o600)
    def inicio(self,prov):
        kw={'app_id':'12345678','app_secret':'ficticio-nao-e-uma-credencial'} if prov=='tiktok_ads' else {'login_customer_id':'1112223333'}
        url,n=oauth.iniciar(self.cfg,self.s,prov,self.conta,clock=lambda:100,**kw)
        q=parse_qs(urlsplit(url).query);return url,n,q['state'][0]
    def fim(self,prov,n,s,**kw):
        a=dict(nonce=n,state=s,code='codigo-sintetico',clock=lambda:108,troca=lambda *a,**k: self.fail('troca não esperada'))
        a.update(kw);return oauth.concluir(self.cfg,self.s,prov,**a)
    def test_google_sem_token_legado_pkce_offline_e_replay_bloqueado(self):
        u,n,s=self.inicio('google_ads');q=parse_qs(urlsplit(u).query)
        self.assertEqual(q['scope'],[GADS_SCOPE]);self.assertEqual(q['code_challenge_method'],['S256']);self.assertNotIn('secret',u)
        def troca(url,*,dados,json_body):
            self.assertEqual(url,oauth.GOOGLE_TOKEN_URI);self.assertFalse(json_body);self.assertIn('code_verifier',dados)
            return {'scope':GADS_SCOPE,'refresh_token':'refresh-ficticio-para-teste'}
        conta,cred=self.fim('google_ads',n,s,troca=troca);self.assertEqual(conta,self.conta);self.assertEqual(cred['login_customer_id'],'1112223333');self.assertNotIn('developer_token',cred)
        with self.assertRaises(oauth.ConsentimentoErro):self.fim('google_ads',n,s)
        with connect(self.cfg.db_path) as db:
            self.assertEqual(db.execute("select code_verifier_cifrado from conectores_oauth_states where state=?",(s,)).fetchone()[0],"")
            self.assertFalse(db.execute("select 1 from conectores_integracao limit 1").fetchone())
    def test_tiktok_anunciante_exato(self):
        u,n,s=self.inicio('tiktok_ads')
        self.assertNotIn('ficticio',u)
        def troca(url,*,dados,json_body):
            self.assertEqual(url,oauth.TIKTOK_TOKEN);self.assertTrue(json_body);self.assertIn('auth_code',dados)
            return {'code':0,'data':{'advertiser_ids':[self.conta],'access_token':'ficticio-para-teste'}}
        conta,c=self.fim('tiktok_ads',n,s,troca=troca);self.assertEqual(set(c),{'access_token'});self.assertEqual(conta,self.conta)
        for resposta in [{'code':0,'data':{'advertiser_ids':[self.conta,'456'],'access_token':'amplo'}},{'code':0,'data':{'advertiser_ids':['123'],'access_token':'outro'}},{'code':1,'data':{'advertiser_ids':[self.conta],'access_token':'outro'}}]:
            _,n,s=self.inicio('tiktok_ads')
            with self.assertRaises(oauth.ConsentimentoErro):self.fim('tiktok_ads',n,s,troca=lambda *a,**kw:resposta)
    def test_diagnostico_google_acionavel_sem_repassar_envelope(self):
        from app.ads_canais_oauth_web import _recusa_conta
        for cod in ("CUSTOMER_NOT_ENABLED", "USER_PERMISSION_DENIED", "SERVICE_DISABLED", "outro"):
            msg=_recusa_conta("google_ads",{"motivo_conta":cod,"erro":"valor-reservado","conta_id":"valor-reservado"})
            self.assertNotIn("valor-reservado",msg)
            if cod=="CUSTOMER_NOT_ENABLED": self.assertIn("não está habilitada",msg)
    def test_recusa_de_escopo_cookie_incorreto_e_provedor_cruzado(self):
        _,n,s=self.inicio('google_ads')
        with self.assertRaises(oauth.ConsentimentoErro):self.fim('tiktok_ads',n,s)
        with self.assertRaises(PermissionError):self.fim('google_ads','a'*43,s)
        with self.assertRaises(oauth.ConsentimentoErro):self.fim('google_ads',n,s,troca=lambda *a,**kw:{'scope':'email','refresh_token':'outro'})
    def test_expiracao_revogacao_e_cancelamento_sem_troca(self):
        _,n,s=self.inicio('google_ads')
        with self.assertRaises(oauth.ConsentimentoErro):self.fim('google_ads',n,s,clock=lambda:701)
        with self.assertRaises(oauth.ConsentimentoErro):self.fim('google_ads',n,s,cancelado=True)
        with self.assertRaises(oauth.ConsentimentoErro):self.fim('google_ads',n,s)
        _,n,s=self.inicio('tiktok_ads'); self.acl['tiktok_ads']['administrar_conta']=[];self.gravar()
        with self.assertRaises(PermissionError):self.fim('tiktok_ads',n,s)
    def test_sem_marca_e_sem_alcada(self):
        for sessao in (replace(self.s,marca_ids=()),replace(self.s,username='fora_do_escopo')):
            with self.assertRaises(PermissionError):oauth.iniciar(self.cfg,sessao,'tiktok_ads',self.conta,app_id='123456',app_secret='somente-fixture')
    def test_bootstrap_exclusivo_central_e_verificacao_simultanea_com_rotacao(self):
        from app.anuncios_canais import (CanalAdsAcessoNegadoErro, CanalAdsConflitoErro,
            salvar_credencial_canal, testar_credencial_canal, obter_configuracao_canal_publica)
        from app.auth import criar_usuario, autenticar_usuario
        criar_marca(self.cfg.db_path,slug="produto",nome="Produto de teste")
        u=criar_usuario(self.cfg.db_path,username="outro_admin",nome="Administrador de teste",senha="AmbienteDescartavel!888",papel="aprovador",marcas_slugs=["produto","minha-marca"])
        _,adm=autenticar_usuario(self.cfg,username="outro_admin",senha="AmbienteDescartavel!888",ip="127.0.0.1")
        self.acl["tiktok_ads"]["administrar_conta"].append(u["username"]);self.gravar()
        kw=dict(canal="tiktok_ads",conta_id=self.conta,credencial={"access_token":"valor-ficticio-para-teste-um"})
        self.assertFalse(obter_configuracao_canal_publica(self.cfg,adm,canal="tiktok_ads",marca_slug="produto")["eh_dona_conta_central"])
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            salvar_credencial_canal(self.cfg,adm,marca_dona_slug="produto",**kw)
        salvar_credencial_canal(self.cfg,adm,marca_dona_slug="minha-marca",**kw)
        def rotacionar():
            kw["credencial"]={"access_token":"valor-ficticio-para-teste-dois"}
            salvar_credencial_canal(self.cfg,adm,marca_dona_slug="minha-marca",**kw)
            return {"ok":True,"conta_id":self.conta,"moeda":"BRL","status":"ativa"}
        from types import SimpleNamespace
        with self.assertRaises(CanalAdsConflitoErro):
            testar_credencial_canal(self.cfg,adm,canal="tiktok_ads",marca_dona_slug="minha-marca",
                operacao_factory=lambda *_:SimpleNamespace(verificar_conta=rotacionar))
        with connect(self.cfg.db_path) as db:
            self.assertIsNone(db.execute("select ultimo_teste_ok from ads_canais_credenciais where ativo=1").fetchone()[0])
    def test_navegacao_consentimento_sem_afrouxar_cookie_e_com_confirmacao_local(self):
        from app.web import create_app
        from app.auth import autenticar_usuario
        from urllib.parse import urlencode
        from lxml import html
        origin=self.cfg.public_url
        app=create_app(self.cfg,clock=lambda:100)
        t,s=autenticar_usuario(self.cfg,username=self.s.username,senha="AmbienteDescartavel!998",ip="127.0.0.1",clock=lambda:100)
        for rede,prov in (("google","google_ads"),("tiktok","tiktok_ads")):
            with self.subTest(rede=rede):
                c=app.test_client();cookie_domain="social.example.test"
                cookie=lambda:c.set_cookie(self.cfg.cookie_name,t,domain=cookie_domain)
                cookie()
                url="/anuncios/"+rede+"/conectar"
                form=c.get(url,base_url=origin)
                self.assertEqual(form.status_code,200)
                self.assertEqual(form.headers["Referrer-Policy"],"same-origin")
                self.assertIn("no-store",form.headers["Cache-Control"])
                dados={"conta_id":self.conta,"csrf_token":s.csrf_token}
                if rede=="tiktok": dados.update(app_id="12345678",app_secret="somente-teste-do-app")
                self.assertEqual(c.post(url,base_url=origin,data=dados).status_code,403)
                for origem_invalida in ("null","https://fora.example.test"):
                    self.assertEqual(c.post(url,base_url=origin,headers={"Origin":origem_invalida},data=dados).status_code,403)
                ida=c.post(url,base_url=origin,headers={"Origin":origin},data=dados)
                self.assertEqual(ida.status_code,200);self.assertIn("no-store",ida.headers["Cache-Control"])
                self.assertEqual(ida.headers["Referrer-Policy"],"no-referrer")
                self.assertNotIn("somente-teste-do-app",ida.get_data(as_text=True))
                # Navegação local, compatível com form-action 'self'.
                consulta=parse_qs(urlsplit(ida.headers["Refresh"].split("url=",1)[1]).query)
                path=oauth.caminho(prov)
                self.assertEqual(consulta["redirect_uri"],[origin+path])
                c.delete_cookie(self.cfg.cookie_name,domain=cookie_domain) # ausência de Strict no GET cross-site
                chegada=c.get(path+"?"+urlencode({"state":consulta["state"][0],"error":"access_denied"}),base_url=origin)
                self.assertEqual(chegada.status_code,200)
                doc=html.fromstring(chegada.data);form=doc.xpath("//form[@method='post']")[0]
                retorno=form.get("action");fields={e.get("name"):e.get("value") for e in form.xpath(".//input")}
                self.assertEqual(retorno,oauth.confirmar_caminho(prov));cookie()
                alterado=dict(fields,csrf_token="inválido")
                self.assertEqual(c.post(retorno,base_url=origin,headers={"Origin":origin},data=alterado).status_code,403)
                self.assertEqual(c.post(retorno,base_url=origin,headers={"Origin":"https://fora.example.test"},data=fields).status_code,403)
                final=c.post(retorno,base_url=origin,headers={"Origin":origin},data=fields)
                self.assertEqual(final.status_code,400);self.assertIn("cancelada",final.get_data(as_text=True))
                # Código real ou token nunca foram necessários; não houve requisição externa.
                with connect(self.cfg.db_path) as banco:
                    self.assertFalse(banco.execute("select 1 from ads_canais_credenciais where ativo=1 limit 1").fetchone())
