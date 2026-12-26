"""Consentimento *de gestão* de anúncios. Não promove credenciais de relatórios.

Os únicos destinos de troca de código são portas oficiais constantes. O state curto,
descartável e cifrado, distingue provedor, aplicação, conta, marca, operador e navegador.
O retorno não publica campanha. Cabe ao chamador persistir via serviço de credencial de
gestão (que repete a validação de alçada antes de salvar).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit
import requests

from app.ads_canais_alcada import exigir_alcada_canal, normalizar_conta_canal
from app.conectores import GOOGLE_AUTH_URI, GOOGLE_TOKEN_URI, GOOGLE_OAUTH_CALLBACK_PATH, GADS_SCOPE, _aad_oauth_app
from app.cripto import cifrar_segredo, decifrar_segredo
from app.db import connect

TTL = 600
REDE = {"google_ads": "g", "tiktok_ads": "t"}
TIKTOK_CALLBACK = "/integrations/social/tiktok-business/"
TIKTOK_AUTH = "https://business-api.tiktok.com/portal/auth"
TIKTOK_TOKEN = "https://business-api.tiktok.com/open_api/v1.3/oauth2/access_token/"
COOKIE = "social_gestao_ads_v1"

class ConsentimentoErro(ValueError):
    pass

def caminho(prov):
    if prov == "google_ads":
        # Mesma URL já cadastrada no console. O prefixo de state distingue a autorização.
        return GOOGLE_OAUTH_CALLBACK_PATH
    if prov == "tiktok_ads":
        return TIKTOK_CALLBACK
    raise ConsentimentoErro("Rede desconhecida.")

def _callback(cfg, prov):
    url = cfg.public_url.rstrip("/")
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment or p.path:
        raise ConsentimentoErro("O retorno de autorização exige o endereço público HTTPS do Social.")
    return url + caminho(prov)

def _central(cfg, sessao, prov, conta, *, conta_marca=None):
    if prov not in REDE:
        raise ConsentimentoErro("Rede desconhecida.")
    if not sessao or not sessao.pode_decidir:
        raise PermissionError("A conexão exige administração da conta central.")
    with connect(cfg.db_path) as db:
        row = db.execute("SELECT id FROM marcas WHERE slug=? AND ativa=1", (cfg.marca_central,)).fetchone()
    if not row or not sessao.tem_marca(row["id"]) or (conta_marca is not None and row["id"] != conta_marca):
        raise PermissionError("A conexão exige acesso à marca dona da conta.")
    exigir_alcada_canal(cfg.config_dir, prov, sessao, "administrar_conta", conta_id=conta)
    return row["id"]

def _hash(state, nonce, sessao):
    return hashlib.sha256(f"{state}:{nonce}:{sessao.usuario_id}:{sessao.csrf_token}".encode()).hexdigest()

def _aad(state, uid, marca, prov, conta):
    return f"social:ads:consentimento:v1:{state}:{uid}:{marca}:{prov}:{conta}".encode()

def confirmar_caminho(prov):
    return caminho(prov).rstrip("/")+"/concluir-anuncios"

def confirmar_csrf(prov, nonce, state):
    if prov not in REDE or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}",nonce or "") or not re.fullmatch("adc1"+REDE[prov]+r"_[A-Za-z0-9_-]{20,128}",state or ""): return ""
    return hmac.new(nonce.encode(),("concluir-gestao:"+prov+":"+state).encode(),hashlib.sha256).hexdigest()

def _segredo(v, nome, limite=4096):
    if not isinstance(v, str) or not 3 <= len(v) <= limite or re.search(r"[\s\x00-\x1f\x7f]", v):
        raise ConsentimentoErro(f"Informe {nome} emitido pelo provedor.")
    return v

def iniciar(cfg, sessao, prov, conta, *, login_customer_id="", app_id="", app_secret="", clock=time.time):
    conta = normalizar_conta_canal(prov, conta)
    marca = _central(cfg, sessao, prov, conta)
    redirect = _callback(cfg, prov)
    state = "adc1" + REDE[prov] + "_" + secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    now = int(clock())
    with connect(cfg.db_path) as db:
        if prov == "google_ads":
            row = db.execute("SELECT client_id FROM conectores_oauth_apps WHERE provedor='google'").fetchone()
            if not row:
                raise ConsentimentoErro("Cadastre primeiro o aplicativo OAuth do Google no Social.")
            mcc = str(login_customer_id or "").strip().replace("-", "")
            if mcc and not re.fullmatch(r"[0-9]{10}", mcc):
                raise ConsentimentoErro("O ID da conta administradora Google deve ter 10 dígitos.")
            verifier = secrets.token_urlsafe(48)
            app = str(row["client_id"])
            dados = {"client_id": app, "verifier": verifier, "login_customer_id": mcc}
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            qs = {"client_id": app, "redirect_uri": redirect, "response_type": "code","scope": GADS_SCOPE, "access_type": "offline","prompt": "select_account consent", "state": state,"code_challenge": challenge, "code_challenge_method":"S256"}
            alvo = GOOGLE_AUTH_URI
        else:
            if not re.fullmatch(r"[0-9]{5,32}", app_id or ""):
                raise ConsentimentoErro("Informe o App ID do aplicativo Marketing API do TikTok.")
            dados = {"app_id": app_id, "secret": _segredo(app_secret, "o app secret")}
            qs = {"app_id": app_id, "redirect_uri": redirect, "state": state}
            alvo = TIKTOK_AUTH
        envelope = cifrar_segredo(json.dumps(dados), cfg.resolve_token_enc_key(), aad=_aad(state,sessao.usuario_id,marca,prov,conta))
        db.execute("DELETE FROM conectores_oauth_states WHERE provedor IN ('gestao_google_ads','gestao_tiktok_ads') AND expira_em<=?",(now,))
        db.execute("""INSERT INTO conectores_oauth_states
             (state,usuario_id,marca_id,provedor,identificador_externo,code_verifier_cifrado,binding_hash,expira_em)
             VALUES(?,?,?,?,?,?,?,?)""",(state,sessao.usuario_id,marca,"gestao_"+prov,conta,envelope,_hash(state,nonce,sessao),now+TTL))
    return alvo+"?"+urlencode(qs), nonce

def _trocar(url, *, dados, json_body):
    try:
        kwargs = {"json" if json_body else "data": dados, "timeout": (5,15), "allow_redirects": False,
                  "headers": {"Accept": "application/json"}}
        with requests.post(url, stream=True, **kwargs) as r:
            if not 200 <= r.status_code < 300:
                raise ConsentimentoErro(f"O provedor recusou a autorização (HTTP {r.status_code}).")
            chunks = bytearray()
            for chunk in r.iter_content(8192):
                chunks.extend(chunk)
                if len(chunks)>131072:
                    raise ConsentimentoErro("Resposta de autorização excede o limite.")
            obj = json.loads(chunks)
    except (requests.RequestException, ValueError, UnicodeError) as exc:
        if isinstance(exc,ConsentimentoErro): raise
        raise ConsentimentoErro("Não foi possível confirmar a troca de código com o provedor.") from None
    if not isinstance(obj, dict):
        raise ConsentimentoErro("Resposta de autorização inválida.")
    return obj

def concluir(cfg, sessao, prov, *, state, nonce, code, cancelado=False, troca=_trocar, clock=time.time):
    """Consome a intenção uma única vez. Retorna (conta, segredo) APENAS ao serviço interno."""
    if not sessao or prov not in REDE or not re.fullmatch("adc1"+REDE[prov]+r"_[A-Za-z0-9_-]{43}",state or "") or not re.fullmatch(r"[A-Za-z0-9_-]{43}",nonce or ""):
        raise ConsentimentoErro("Autorização ausente ou não pertence a este navegador.")
    redirect=_callback(cfg,prov)
    now=int(clock())
    with connect(cfg.db_path) as db:
        row=db.execute("SELECT * FROM conectores_oauth_states WHERE state=? AND provedor=?", (state,"gestao_"+prov)).fetchone()
        if not row or row['usado_em'] is not None or row['expira_em']<=now:
            raise ConsentimentoErro("Autorização expirada ou já utilizada.")
        if sessao.usuario_id!=row['usuario_id'] or not hmac.compare_digest(row['binding_hash'],_hash(state,nonce,sessao)):
            raise PermissionError("Autorização pertence a outra sessão.")
        conta=row['identificador_externo']; marca=row['marca_id']
        _central(cfg,sessao,prov,conta,conta_marca=marca)
        n=db.execute("UPDATE conectores_oauth_states SET usado_em=?,code_verifier_cifrado='' WHERE state=? AND usado_em IS NULL AND expira_em>?",(now,state,now))
        if n.rowcount!=1:
            raise ConsentimentoErro("Autorização já consumida.")
        row_google = db.execute("SELECT client_id,client_secret_cifrado FROM conectores_oauth_apps WHERE provedor='google'").fetchone() if prov=="google_ads" else None
    if cancelado: raise ConsentimentoErro("Autorização cancelada. Nenhuma conexão foi alterada.")
    code=_segredo(code,"o código de autorização")
    key=cfg.resolve_token_enc_key()
    dados=json.loads(decifrar_segredo(row['code_verifier_cifrado'],key,aad=_aad(state,sessao.usuario_id,marca,prov,conta)))
    if prov=="google_ads":
        if not row_google or row_google['client_id']!=dados['client_id']:
            raise ConsentimentoErro("O aplicativo Google mudou. Reinicie a conexão.")
        secret=decifrar_segredo(row_google['client_secret_cifrado'],key,aad=_aad_oauth_app("google"))
        obj=troca(GOOGLE_TOKEN_URI,dados={"code":code,"client_id":dados["client_id"],"client_secret":secret,"redirect_uri":redirect,"grant_type":"authorization_code","code_verifier":dados["verifier"]},json_body=False)
        if GADS_SCOPE not in str(obj.get("scope","")).split():
            raise ConsentimentoErro("O Google não confirmou a permissão Google Ads solicitada.")
        cred={"client_id":dados["client_id"],"client_secret":secret,"refresh_token":_segredo(obj.get("refresh_token"),"um vínculo Google offline")}
        if dados["login_customer_id"]: cred["login_customer_id"]=dados["login_customer_id"]
    else:
        obj=troca(TIKTOK_TOKEN,dados={"auth_code":code,"app_id":dados["app_id"],"secret":dados["secret"]},json_body=True)
        data=obj.get("data") or {}; ids=data.get("advertiser_ids") if isinstance(data,dict) else None
        if type(obj.get("code")) is not int or obj["code"]!=0 or not isinstance(ids,list) or {str(i) for i in ids} != {conta}:
            raise ConsentimentoErro("O TikTok não confirmou acesso exclusivo ao anunciante escolhido. Marque somente a conta central e autorize novamente.")
        cred={"access_token":_segredo(data.get("access_token"),"o token de gestão TikTok")}
    _central(cfg,sessao,prov,conta,conta_marca=marca)
    return conta,cred
