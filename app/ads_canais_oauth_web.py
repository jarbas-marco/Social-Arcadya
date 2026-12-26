"""Conexão assistida. Nunca entrega segredos no pedido GET, na sessão do navegador ou no recibo."""
from flask import abort, g, make_response, redirect, render_template, request
from app import ads_canais_oauth as consent
from app.ads_canais_alcada import alcada_canal_ativa, listar_contas_canal_habilitadas
from app.anuncios_canais import (CanalAdsErro, CanalAdsConflitoErro, salvar_credencial_canal,
                                 testar_credencial_canal, _instanciar_operacao)
from app.marcas import obter_marca_por_slug

SLUGS={"google":"google_ads","tiktok":"tiktok_ads"}

def _recusa_conta(prov, obj):
    # Apenas categorias documentadas; não devolver o envelope nativo, IDs, mensagens de terceiros ou tokens.
    padrao = "O provedor não confirmou esta conta de anúncios em BRL."
    if not isinstance(obj, dict):
        return padrao
    cod = obj.get("codigo") or obj.get("codigo_erro")
    motivo = obj.get("motivo_conta","")
    if prov == "google_ads":
        if motivo == "CUSTOMER_NOT_ENABLED":
            return "O Google informa que a conta anunciante ainda não está habilitada. Conclua o cadastro da conta anunciante, não da conta administradora, e reconecte."
        if motivo in ("USER_PERMISSION_DENIED","CUSTOMER_NOT_FOUND"):
            return "O usuário Google não tem acesso confirmado à conta anunciante selecionada. Confira a conta escolhida e se o acesso é direto ou por uma administradora."
        if motivo in ("PERMISSION_DENIED","ACCESS_TOKEN_SCOPE_INSUFFICIENT","SERVICE_DISABLED"):
            return "O Google recusou o acesso à API. Confira a permissão Google Ads do usuário e o nível do projeto Google Cloud."
        if cod == "conta_inapta":
            return "O Google não confirmou uma conta anunciante ativa, de produção, em BRL. Contas de teste ou administradoras não podem veicular."
    if prov == "tiktok_ads" and cod == "conta_inativa":
        return "O TikTok informou que o anunciante não está habilitado. Consulte o status da conta no TikTok for Business."
    return padrao

def registrar(app, cfg, clock):
    def privado(resposta):
        r=make_response(resposta);r.headers["Cache-Control"]="no-store, private";r.headers["Referrer-Policy"]="no-referrer";return r
    def negar(texto,status=400):
        return privado((render_template("erro.html",message=texto,back_url="/anuncios?marca="+cfg.marca_central,back_label="Voltar aos anúncios"),status))
    def m_central():
        return obter_marca_por_slug(cfg.db_path,cfg.marca_central)
    def autorizado(prov):
        s=getattr(g,"sessao",None)
        m=m_central()
        if not s or not m or not m.get("ativa") or not s.tem_marca(m["id"]) or not alcada_canal_ativa(cfg.config_dir,prov,s,"administrar_conta"):
            abort(403)
    @app.route("/anuncios/<rede>/conectar",methods=["GET","POST"])
    def ads_consentir_canal(rede):
        if rede not in SLUGS:abort(404)
        prov=SLUGS[rede];autorizado(prov)
        if request.method=="GET":
            formulario = privado(render_template("ads_canal_consentir.html",sessao=g.sessao,rede=rede,provedor=prov,marca_central=m_central(),contas=listar_contas_canal_habilitadas(cfg.config_dir,prov),retorno=cfg.public_url.rstrip("/")+consent.caminho(prov)))
            # Este documento não contém o retorno OAuth: o POST do formulário é local.
            # no-referrer torna Origin opaca no Chrome; a proteção do servidor deve continuar estrita.
            formulario.headers["Referrer-Policy"] = "same-origin"
            return formulario
        try:
            app_id,app_secret=request.form.get("app_id",""),request.form.get("app_secret","")
            url,nonce=consent.iniciar(cfg,g.sessao,prov,request.form.get("conta_id",""),login_customer_id=request.form.get("login_customer_id",""),app_id=app_id,app_secret=app_secret,clock=clock)
        except PermissionError:abort(403)
        except consent.ConsentimentoErro as exc:return negar(str(exc))
        r=privado(render_template("ads_ir_provedor.html",url=url));r.headers["Refresh"]="0; url="+url;r.set_cookie(consent.COOKIE+"_"+rede,nonce,max_age=consent.TTL,httponly=True,secure=cfg.cookie_secure,samesite="Lax",path=consent.caminho(prov))
        return r
    def retorno(rede):
        prov=SLUGS[rede];autorizado(prov);cname=consent.COOKIE+"_"+rede;path=consent.caminho(prov)
        def fim(r):
            r=privado(r);r.delete_cookie(cname,path=path,secure=cfg.cookie_secure,httponly=True,samesite="Lax");return r
        dados=request.form if request.method=="POST" else request.args
        if len(dados.getlist("state"))!=1:return fim(negar("Retorno ambíguo do provedor."))
        chave="code" if rede=="google" else "auth_code"
        if len(dados.getlist(chave))>1:return fim(negar("Código de retorno ambíguo."))
        try:
            conta,cred=consent.concluir(cfg,g.sessao,prov,state=dados.get("state",""),nonce=request.cookies.get(cname,""),code=dados.get(chave,""),cancelado=bool(dados.get("error")),clock=clock)
            # Não aceita um consentimento de gestão com acesso somente a uma conta diferente,
            # de teste (Google), de gerência, desativada ou em outra moeda.
            obj=_instanciar_operacao(prov,cred,conta).verificar_conta()
            if not isinstance(obj,dict) or obj.get("ok") is not True or str(obj.get("conta_id",""))!=conta or str(obj.get("moeda") or obj.get("currency") or obj.get("currency_code") or "").upper()!="BRL":
                raise consent.ConsentimentoErro(_recusa_conta(prov,obj) + " Nenhuma credencial foi substituída.")
            salvar_credencial_canal(cfg,g.sessao,canal=prov,marca_dona_slug=cfg.marca_central,conta_id=conta,credencial=cred,nome="Conexão de gestão do Social",apenas_nova=True,clock=clock)
            del cred
            # Releitura via o armazenamento permanente, não via objeto recém-retornado.
            testar_credencial_canal(cfg,g.sessao,canal=prov,marca_dona_slug=cfg.marca_central,clock=clock)
        except PermissionError:return fim(negar("Esta sessão perdeu a alçada de conectar anúncios.",403))
        except (consent.ConsentimentoErro,CanalAdsConflitoErro) as exc:return fim(negar(str(exc)))
        except (CanalAdsErro,ValueError,RuntimeError):
            return fim(negar("O provedor não confirmou a conexão. Confira o estado pelo painel; não houve criação ou ativação de anúncios."))
        return fim(redirect("/anuncios/"+rede+"?marca="+cfg.marca_central,303))
    app.add_url_rule(consent.confirmar_caminho("google_ads"),"confirmar_ads_google_samesite",lambda:retorno("google"),methods=["POST"])
    app.add_url_rule(consent.confirmar_caminho("tiktok_ads"),"confirmar_ads_tiktok_samesite",lambda:retorno("tiktok"),methods=["POST"])
    return retorno
