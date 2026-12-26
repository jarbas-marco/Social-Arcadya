"""Marcas, lotes, revisão, aprovação, acesso individual, Range 206 e webhooks da Meta."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from app.auth import (
    alterar_senha,
    autenticar_usuario,
    criar_usuario,
    gerar_hash_senha,
    listar_auditoria_auth,
    validar_sessao,
    verificar_hash_senha,
)
from app.config import ConfigErro, gerar_segredos, load_config
from app.db import init_db
from app.lotes import (
    LoteValidacaoErro,
    importar_lote,
)
from app.marcas import MarcaErro, criar_marca, listar_marcas
from app.web import create_app


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_sample_video(dest: Path) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=#262645:s=360x640:d=0.6",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(dest),
        ],
        check=True,
    )


def _create_batch_dir(
    base: Path,
    *,
    codigo: str,
    marca: str,
    nome: str,
    caption_ig: str = "Legenda Instagram teste",
    caption_tt: str = "Legenda TikTok teste",
    with_video: bool = True,
    img_color: str = "navy",
) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    img_rel = Path("arquivos/P01/capa.png")
    img_path = base / img_rel
    img_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1080, 1350), img_color).save(img_path, format="PNG")

    pecas = [
        {
            "codigo": "P01",
            "ordem": 1,
            "titulo": "Capa principal",
            "formato": "imagem",
            "redes": ["Instagram"],
            "legendas": {"Instagram": caption_ig},
            "texto_alternativo": "Capa institucional de teste",
            "srt": None,
            "direitos": "Material próprio da marca.",
            "acao_desejada": "Abrir link da bio",
            "agendado_para": "2026-12-01T12:00:00-03:00",
            "arquivos": [
                {
                    "arquivo": img_rel.as_posix(),
                    "sha256": _sha256(img_path),
                    "mime_type": "image/png",
                    "width": 1080,
                    "height": 1350,
                }
            ],
        }
    ]

    if with_video:
        vid_rel = Path("arquivos/P02/clipe.mp4")
        vid_path = base / vid_rel
        vid_path.parent.mkdir(parents=True, exist_ok=True)
        _make_sample_video(vid_path)
        pecas.append(
            {
                "codigo": "P02",
                "ordem": 2,
                "titulo": "Vídeo demonstração",
                "formato": "video",
                "redes": ["TikTok", "Instagram"],
                "legendas": {"TikTok": caption_tt, "Instagram": caption_ig + " (Reels)"},
                "texto_alternativo": "Vídeo curto de demonstração",
                "srt": "1\n00:00:00,000 --> 00:00:00,600\nTeste de legenda.\n",
                "direitos": "Direitos conferidos em teste.",
                "acao_desejada": "Baixar o app",
                "agendado_para": "2026-12-02T18:00:00-03:00",
                "arquivos": [
                    {
                        "arquivo": vid_rel.as_posix(),
                        "sha256": _sha256(vid_path),
                        "mime_type": "video/mp4",
                        "width": 360,
                        "height": 640,
                        "duration_seconds": 0.6,
                    }
                ],
            }
        )

    manifest = {
        "marca": marca,
        "codigo": codigo,
        "semana": "2026-12-01",
        "nome": nome,
        "resumo": f"Resumo de {nome}",
        "pecas": pecas,
    }
    (base / "manifesto-tecnico.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return base


def _make_signed_request(payload: dict, secret: str) -> str:
    encoded_payload = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).rstrip(b"=").decode("ascii")
    sig = hmac.digest(secret.encode("utf-8"), encoded_payload.encode("ascii"), "sha256")
    encoded_sig = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{encoded_sig}.{encoded_payload}"


def _extract_csrf(html_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert m, "csrf_token não encontrado no HTML"
    return m.group(1)


@pytest.fixture
def env_ctx(tmp_path: Path):
    cfg_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    gerar_segredos(cfg_dir)
    now_box = [1_700_000_000.0]

    env = {
        "SOCIAL_CONFIG_DIR": str(cfg_dir),
        "SOCIAL_STATE_DIR": str(state_dir),
        "SOCIAL_PUBLIC_URL": "https://social.exemplo.com.br",
        "SOCIAL_META_APP_SECRET": "meta-test-secret-phase-b-only",
        "SOCIAL_PROXIES_CONFIAVEIS": "127.0.0.1/32",
    }
    cfg = load_config(env)
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    m_aurora = criar_marca(cfg.db_path, slug="cafe-aurora", nome="Café Aurora", fuso_horario="America/Sao_Paulo")
    m_beta = criar_marca(cfg.db_path, slug="marca-beta", nome="Marca Beta", fuso_horario="America/Recife")

    criar_usuario(cfg.db_path, username="helena", senha="SenhaForteHelena!2026", papel="aprovador", marcas_slugs=["cafe-aurora"], nome="Helena")
    criar_usuario(cfg.db_path, username="editor_a", senha="SenhaForteEditor!2026", papel="editor", marcas_slugs=["cafe-aurora"], nome="Editor A")
    criar_usuario(cfg.db_path, username="leitor_a", senha="SenhaForteLeitor!2026", papel="leitura", marcas_slugs=["cafe-aurora"], nome="Leitor A")
    criar_usuario(cfg.db_path, username="aprov_beta", senha="SenhaForteBeta!2026", papel="aprovador", marcas_slugs=["marca-beta"], nome="Aprovador Beta")

    app = create_app(cfg, clock=lambda: now_box[0])
    client = app.test_client()
    return {
        "tmp": tmp_path,
        "cfg": cfg,
        "env": env,
        "now": now_box,
        "app": app,
        "client": client,
        "marcas": {"aurora": m_aurora, "beta": m_beta},
    }


def _login(client, username: str, senha: str, *, origin: str = "https://social.exemplo.com.br", ip: str = "203.0.113.10"):
    return client.post(
        "/entrar",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": origin, "X-Forwarded-For": ip},
        data={"usuario": username, "senha": senha},
    )


def test_b1_marcas_e_validacao_fuso(env_ctx):
    cfg = env_ctx["cfg"]
    marcas = listar_marcas(cfg.db_path)
    assert [m["slug"] for m in marcas] == ["cafe-aurora", "marca-beta"]
    with pytest.raises(MarcaErro):
        criar_marca(cfg.db_path, slug="cafe-aurora", nome="Duplicada")
    with pytest.raises(MarcaErro):
        criar_marca(cfg.db_path, slug="fuso-ruim", nome="Fuso Ruim", fuso_horario="Mars/Olympus")
    with pytest.raises(MarcaErro):
        criar_marca(cfg.db_path, slug="SLUG_INVALIDO", nome="Slug Invalido")


def test_b4_scrypt_cookie_flags_renovacao_logout_e_lockout(env_ctx):
    cfg = env_ctx["cfg"]
    client = env_ctx["client"]
    now = env_ctx["now"]

    # scrypt forte com salt único
    h1 = gerar_hash_senha("SenhaSuperSegura!2026")
    h2 = gerar_hash_senha("SenhaSuperSegura!2026")
    assert h1.startswith("scrypt$32768$8$1$") and h1 != h2
    assert verificar_hash_senha(h1, "SenhaSuperSegura!2026")
    assert not verificar_hash_senha(h1, "OutraSenhaQualquer!2026")

    # Domínio sem HTTPS é recusado; variável de ambiente nenhuma afrouxa o cookie
    with pytest.raises(ConfigErro):
        load_config({**env_ctx["env"], "SOCIAL_PUBLIC_URL": "http://social.exemplo.com.br"})
    for antiga in ("SOCIAL_INSECURE_TEST_COOKIES", "SOCIAL_ALLOW_HTTP_LOOPBACK"):
        firme = load_config({**env_ctx["env"], antiga: "1"})
        assert firme.cookie_secure and firme.require_https and firme.cookie_name == "__Host-social_arcadya"

    # Sem sessão -> redireciona para /entrar e /api retorna 401
    r0 = client.get("/", base_url="https://social.exemplo.com.br")
    assert r0.status_code == 303 and r0.headers["Location"] == "/entrar"
    assert client.get("/api/lotes", base_url="https://social.exemplo.com.br").status_code == 401

    # Login bem-sucedido -> cookie __Host-social_arcadya com Secure; HttpOnly; SameSite=Strict; Path=/
    r_ok = _login(client, "helena", "SenhaForteHelena!2026", ip="203.0.113.1")
    assert r_ok.status_code == 303
    set_cookie = r_ok.headers.get("Set-Cookie", "")
    assert "__Host-social_arcadya=" in set_cookie
    assert "Secure" in set_cookie and "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie
    assert "Domain=" not in set_cookie

    # Renovação segura após metade do TTL rotaciona cookie
    token_inicial = set_cookie.split("__Host-social_arcadya=", 1)[1].split(";", 1)[0]
    now[0] += cfg.session_renew_after_seconds + 10
    r_renew = client.get("/", base_url="https://social.exemplo.com.br", headers={"X-Forwarded-For": "203.0.113.1"})
    assert r_renew.status_code == 200
    renewed_cookie = r_renew.headers.get("Set-Cookie", "")
    assert "__Host-social_arcadya=" in renewed_cookie
    token_novo = renewed_cookie.split("__Host-social_arcadya=", 1)[1].split(";", 1)[0]
    assert token_novo != token_inicial
    # Token antigo permanece válido na janela curta de graça (15s) para requisições paralelas sem re-rotacionar
    s_graca = validar_sessao(cfg, token_inicial, clock=lambda: now[0] + 5)
    assert s_graca is not None and s_graca.novo_cookie_token is None
    # Após a janela de graça (15s), token antigo é rejeitado definitivamente
    now[0] += cfg.session_rotation_grace_seconds + 1
    assert validar_sessao(cfg, token_inicial, clock=lambda: now[0]) is None
    assert validar_sessao(cfg, token_novo, clock=lambda: now[0]) is not None

    # Logout invalida sessão no banco
    csrf = _extract_csrf(r_renew.get_data(as_text=True))
    r_out = client.post(
        "/sair",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br", "X-Forwarded-For": "203.0.113.1"},
        data={"csrf_token": csrf},
    )
    assert r_out.status_code == 303
    assert validar_sessao(cfg, token_novo, clock=lambda: now[0]) is None

    # Cinco erros do mesmo endereço travam o endereço, até com a senha certa
    estranho = env_ctx["app"].test_client()
    codigos = [_login(estranho, "helena", "SenhaErrada!2026", ip="203.0.113.26").status_code for _ in range(5)]
    assert codigos == [401] * 4 + [429]
    assert _login(estranho, "helena", "SenhaForteHelena!2026", ip="203.0.113.26").status_code == 429

    # Após cooldown (15 min + 1s), login volta a funcionar
    now[0] += cfg.lockout_window_seconds + 1
    r_after = _login(estranho, "helena", "SenhaForteHelena!2026", ip="203.0.113.26")
    assert r_after.status_code == 303

    # Troca de senha revoga sessões ativas
    tok_pre, _ = autenticar_usuario(cfg, username="editor_a", senha="SenhaForteEditor!2026", ip="203.0.113.30", clock=lambda: now[0])
    assert validar_sessao(cfg, tok_pre, clock=lambda: now[0]) is not None
    alterar_senha(cfg.db_path, username="editor_a", nova_senha="NovaSenhaEditor!2026", clock=lambda: now[0])
    assert validar_sessao(cfg, tok_pre, clock=lambda: now[0]) is None

    # Auditoria completa sem vazar senhas nem tokens
    eventos = listar_auditoria_auth(cfg.db_path, limite=200)
    nomes_eventos = {e["evento"] for e in eventos}
    assert {"usuario_criado", "login_sucesso", "sessao_renovada", "logout", "login_falha", "login_bloqueado", "senha_alterada"} <= nomes_eventos
    serializado = json.dumps(eventos)
    assert "SenhaForteHelena!2026" not in serializado
    assert token_inicial not in serializado and token_novo not in serializado


def test_b2_b3_dois_lotes_duas_marcas_revisoes_409_isolamento_e_range_206(env_ctx):
    cfg = env_ctx["cfg"]
    tmp = env_ctx["tmp"]
    app = env_ctx["app"]

    # Cria e importa 2 lotes fictícios de 2 marcas diferentes
    dir_a = _create_batch_dir(tmp / "lote_a_r1", codigo="semana-01", marca="cafe-aurora", nome="Lote Aurora S01")
    dir_b = _create_batch_dir(tmp / "lote_b_r1", codigo="semana-01", marca="marca-beta", nome="Lote Beta S01", with_video=False, img_color="green")

    res_a1 = importar_lote(cfg, dir_a, marca_slug="cafe-aurora")
    res_b1 = importar_lote(cfg, dir_b, marca_slug="marca-beta")
    assert res_a1["rotulo"] == "r1" and res_a1["status"] == "aguardando_decisao" and not res_a1["idempotente"]
    assert res_b1["rotulo"] == "r1" and res_b1["status"] == "aguardando_decisao" and not res_b1["idempotente"]

    # Reimportação idêntica é idempotente
    res_a1_dup = importar_lote(cfg, dir_a, marca_slug="cafe-aurora")
    assert res_a1_dup["idempotente"] is True and res_a1_dup["revisao_id"] == res_a1["revisao_id"]

    # Rejeita SHA-256 adulterado e path traversal sem gravar nada
    bad_dir = _create_batch_dir(tmp / "lote_bad", codigo="semana-bad", marca="cafe-aurora", nome="Bad", with_video=False)
    (bad_dir / "arquivos/P01/capa.png").write_bytes(b"adulterado")
    with pytest.raises(LoteValidacaoErro):
        importar_lote(cfg, bad_dir, marca_slug="cafe-aurora")

    trav_dir = _create_batch_dir(tmp / "lote_trav", codigo="semana-trav", marca="cafe-aurora", nome="Trav", with_video=False)
    m_trav = json.loads((trav_dir / "manifesto-tecnico.json").read_text())
    m_trav["pecas"][0]["arquivos"][0]["arquivo"] = "../../etc/passwd"
    (trav_dir / "manifesto-tecnico.json").write_text(json.dumps(m_trav))
    with pytest.raises(LoteValidacaoErro):
        importar_lote(cfg, trav_dir, marca_slug="cafe-aurora")

    # Sessão de Helena (aprovador cafe-aurora)
    c_helena = app.test_client()
    assert _login(c_helena, "helena", "SenhaForteHelena!2026", ip="198.51.100.1").status_code == 303

    # Vê somente lote de cafe-aurora; NUNCA vê nem acessa marca-beta (404)
    api_lotes = c_helena.get("/api/lotes", base_url="https://social.exemplo.com.br").get_json()["lotes"]
    assert [l["id"] for l in api_lotes] == [res_a1["lote_id"]]
    assert c_helena.get(f"/lotes/{res_b1['lote_id']}", base_url="https://social.exemplo.com.br").status_code == 404
    assert c_helena.get(f"/api/lotes/{res_b1['lote_id']}", base_url="https://social.exemplo.com.br").status_code == 404
    assert c_helena.get("/marcas/marca-beta", base_url="https://social.exemplo.com.br").status_code == 404
    assert (
        c_helena.get(
            f"/lotes/{res_b1['lote_id']}/revisoes/{res_b1['revisao_id']}/pecas/P01/arquivos/0",
            base_url="https://social.exemplo.com.br",
        ).status_code
        == 404
    )

    # HTTP Range 206 Partial Content no vídeo + download original + SRT
    video_url = f"/lotes/{res_a1['lote_id']}/revisoes/{res_a1['revisao_id']}/pecas/P02/arquivos/0"
    r_range = c_helena.get(video_url, base_url="https://social.exemplo.com.br", headers={"Range": "bytes=0-1023"})
    assert r_range.status_code == 206
    assert r_range.headers["Accept-Ranges"] == "bytes"
    assert r_range.headers["Content-Range"].startswith("bytes 0-1023/")
    assert len(r_range.data) == 1024
    r_oob = c_helena.get(video_url, base_url="https://social.exemplo.com.br", headers={"Range": "bytes=99999999-100000000"})
    assert r_oob.status_code == 416

    r_dl = c_helena.get(video_url + "?download=1", base_url="https://social.exemplo.com.br")
    assert r_dl.status_code == 200 and "attachment" in r_dl.headers.get("Content-Disposition", "")
    assert hashlib.sha256(r_dl.data).hexdigest() == _sha256(dir_a / "arquivos/P02/clipe.mp4")

    r_srt = c_helena.get(
        f"/lotes/{res_a1['lote_id']}/revisoes/{res_a1['revisao_id']}/pecas/P02/legendas.srt",
        base_url="https://social.exemplo.com.br",
    )
    assert r_srt.status_code == 200 and "Teste de legenda." in r_srt.get_data(as_text=True)

    # Abre detalhe do lote e testa pedir_ajuste sem comentário -> 400
    r_det = c_helena.get(f"/lotes/{res_a1['lote_id']}", base_url="https://social.exemplo.com.br")
    assert r_det.status_code == 200
    csrf_helena = _extract_csrf(r_det.get_data(as_text=True))

    r_400 = c_helena.post(
        f"/lotes/{res_a1['lote_id']}/decisao",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br"},
        data={"csrf_token": csrf_helena, "revisao_id": str(res_a1["revisao_id"]), "acao": "pedir_ajuste", "comentario": "  "},
    )
    assert r_400.status_code == 400

    # Pedir ajuste com comentário válido -> registra e atualiza status
    r_adj = c_helena.post(
        f"/lotes/{res_a1['lote_id']}/decisao",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br"},
        data={
            "csrf_token": csrf_helena,
            "revisao_id": str(res_a1["revisao_id"]),
            "acao": "pedir_ajuste",
            "comentario": "Ajustar CTA da legenda no Instagram.",
        },
    )
    assert r_adj.status_code == 303

    # Nova revisão (r2) importada para o mesmo lote
    dir_a2 = _create_batch_dir(
        tmp / "lote_a_r2",
        codigo="semana-01",
        marca="cafe-aurora",
        nome="Lote Aurora S01",
        caption_ig="Legenda Instagram revisada com CTA claro",
    )
    res_a2 = importar_lote(cfg, dir_a2, marca_slug="cafe-aurora")
    assert res_a2["rotulo"] == "r2" and res_a2["lote_id"] == res_a1["lote_id"] and res_a2["status"] == "aguardando_decisao"

    # Tentar aprovar usando revisao_id desatualizado (r1) -> 409 Conflict!
    r_409 = c_helena.post(
        f"/lotes/{res_a1['lote_id']}/decisao",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br"},
        data={"csrf_token": csrf_helena, "revisao_id": str(res_a1["revisao_id"]), "acao": "aprovar_sem_publicar"},
    )
    assert r_409.status_code == 409

    # Aprovar r2 sem publicar -> status aprovado e zero intenção de publicação
    r_ap = c_helena.post(
        f"/lotes/{res_a1['lote_id']}/decisao",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br"},
        data={"csrf_token": csrf_helena, "revisao_id": str(res_a2["revisao_id"]), "acao": "aprovar_sem_publicar"},
    )
    assert r_ap.status_code == 303

    # Aprovar e publicar r2 -> registra intenção pendente_envio (sem disparar rede real!)
    r_pub = c_helena.post(
        f"/lotes/{res_a1['lote_id']}/decisao",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br"},
        data={"csrf_token": csrf_helena, "revisao_id": str(res_a2["revisao_id"]), "acao": "aprovar_e_publicar"},
    )
    assert r_pub.status_code == 303
    det_json = c_helena.get(f"/api/lotes/{res_a1['lote_id']}", base_url="https://social.exemplo.com.br").get_json()
    assert det_json["revisao"]["status"] == "aprovado_para_publicar"
    assert len(det_json["decisoes"]) == 3
    assert len(det_json["intencoes"]) == 1 and det_json["intencoes"][0]["status"] == "pendente_envio"

    # Leitor e Editor não podem decidir nem acessar /redes (403)
    c_leitor = app.test_client()
    assert _login(c_leitor, "leitor_a", "SenhaForteLeitor!2026", ip="198.51.100.2").status_code == 303
    csrf_l = _extract_csrf(c_leitor.get("/", base_url="https://social.exemplo.com.br").get_data(as_text=True))
    assert (
        c_leitor.post(
            f"/lotes/{res_a1['lote_id']}/decisao",
            base_url="https://social.exemplo.com.br",
            headers={"Origin": "https://social.exemplo.com.br"},
            data={"csrf_token": csrf_l, "revisao_id": str(res_a2["revisao_id"]), "acao": "aprovar_sem_publicar"},
        ).status_code
        == 403
    )
    assert c_leitor.get("/redes", base_url="https://social.exemplo.com.br").status_code == 403
    assert c_leitor.get("/publicacao", base_url="https://social.exemplo.com.br").status_code == 403

    # Editor pode importar lote via ZIP na UI; zip-slip é rejeitado com 400
    c_editor = app.test_client()
    assert _login(c_editor, "editor_a", "SenhaForteEditor!2026", ip="198.51.100.3").status_code == 303
    csrf_e = _extract_csrf(c_editor.get("/marcas/cafe-aurora", base_url="https://social.exemplo.com.br").get_data(as_text=True))

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("../escape.txt", "nao permitido")
    zip_buf.seek(0)
    r_zip_bad = c_editor.post(
        "/marcas/cafe-aurora/importar",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br"},
        data={"csrf_token": csrf_e, "pacote": (zip_buf, "malicioso.zip")},
        content_type="multipart/form-data",
    )
    assert r_zip_bad.status_code == 400


def test_rotas_publicas_saude_legal_e_meta_webhooks(env_ctx):
    client = env_ctx["client"]

    # /saude responde 200 JSON tanto no host público quanto em loopback HTTP sem auth
    r_pub = client.get("/saude", base_url="https://social.exemplo.com.br")
    assert r_pub.status_code == 200
    body = r_pub.get_json()
    assert body["ok"] is True and body["service"] == "social-arcadya" and body["db_ok"] is True and "time" in body

    r_loop = client.get("/saude", base_url="http://127.0.0.1:3147")
    assert r_loop.status_code == 200 and r_loop.get_json()["ok"] is True

    # /privacidade e /termos públicos
    assert client.get("/privacidade", base_url="https://social.exemplo.com.br").status_code == 200
    assert client.get("/termos", base_url="https://social.exemplo.com.br").status_code == 200

    # Meta webhooks validam signed_request HMAC-SHA256
    sr_ok = _make_signed_request({"user_id": "123456789", "algorithm": "HMAC-SHA256"}, "meta-test-secret-phase-b-only")
    sr_bad = _make_signed_request({"user_id": "123456789", "algorithm": "HMAC-SHA256"}, "segredo-errado")

    r_bad = client.post(
        "/meta/exclusao-dados",
        base_url="https://social.exemplo.com.br",
        data={"signed_request": sr_bad},
    )
    assert r_bad.status_code == 403

    r_malf = client.post(
        "/meta/desautorizar",
        base_url="https://social.exemplo.com.br",
        data={"signed_request": "invalido"},
    )
    assert r_malf.status_code == 400

    r_ok = client.post(
        "/meta/exclusao-dados",
        base_url="https://social.exemplo.com.br",
        data={"signed_request": sr_ok},
    )
    assert r_ok.status_code == 200
    meta_res = r_ok.get_json()
    assert meta_res["confirmation_code"] and meta_res["url"].endswith(meta_res["confirmation_code"])
    r_status = client.get(
        f"/meta/exclusao-dados/{meta_res['confirmation_code']}",
        base_url="https://social.exemplo.com.br",
    )
    assert r_status.status_code == 200 and r_status.get_json()["status"] == "registrado"


def test_cli_gerar_segredos_criar_usuario_e_importar_lote(tmp_path: Path):
    env = dict(
        os.environ,
        SOCIAL_CONFIG_DIR=str(tmp_path / "cfg"),
        SOCIAL_STATE_DIR=str(tmp_path / "state"),
        SOCIAL_PUBLIC_URL="https://social.exemplo.com.br",
    )
    r_sec = subprocess.run([sys.executable, "-m", "app.cli", "gerar-segredos"], env=env, capture_output=True, text=True, check=True)
    sec_out = json.loads(r_sec.stdout)
    assert set(sec_out["keys"]) == {"session_hmac", "ip_hmac", "media_sign_key"}
    sec_file = Path(sec_out["path"])
    assert (sec_file.stat().st_mode & 0o777) == 0o600
    # Nunca imprime valores reais no stdout
    raw_sec = json.loads(sec_file.read_text())
    assert raw_sec["session_hmac"] not in r_sec.stdout

    # Sem --force recusa sobrescrever; com --force rotaciona
    assert subprocess.run([sys.executable, "-m", "app.cli", "gerar-segredos"], env=env, capture_output=True).returncode == 1
    subprocess.run([sys.executable, "-m", "app.cli", "gerar-segredos", "--force"], env=env, check=True, capture_output=True)
    assert json.loads(sec_file.read_text())["session_hmac"] != raw_sec["session_hmac"]

    # Criar marca + usuário via stdin (nunca em argv)
    subprocess.run(
        [sys.executable, "-m", "app.cli", "criar-marca", "--slug", "cafe-aurora", "--nome", "Café Aurora"],
        env=env,
        check=True,
        capture_output=True,
    )
    r_u = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli",
            "criar-usuario",
            "--usuario",
            "helena",
            "--papel",
            "aprovador",
            "--marcas",
            "cafe-aurora",
            "--password-stdin",
        ],
        input="SenhaCliForte!2026\n",
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(r_u.stdout)["username"] == "helena"

    # Importar lote sintético pela CLI
    lote_dir = _create_batch_dir(tmp_path / "lote_cli", codigo="cli-2026-12-01", marca="cafe-aurora", nome="Lote CLI", with_video=False)
    r_imp = subprocess.run(
        [sys.executable, "-m", "app.cli", "importar-lote", str(lote_dir), "--marca", "cafe-aurora"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    imp = json.loads(r_imp.stdout)
    assert imp["status"] == "aguardando_decisao" and imp["rotulo"] == "r1"


def test_b4_lockout_por_ip_e_protecao_csrf_origin(env_ctx):
    client = env_ctx["client"]
    # 5 falhas do mesmo IP com usuários distintos -> lockout por IP HMAC
    for i in range(4):
        assert _login(client, f"inexistente_{i}", "SenhaErrada!2026", ip="198.51.100.77").status_code == 401
    assert _login(client, "inexistente_4", "SenhaErrada!2026", ip="198.51.100.77").status_code == 429
    # Mesmo um usuário válido do mesmo IP bloqueado recebe 429
    assert _login(client, "helena", "SenhaForteHelena!2026", ip="198.51.100.77").status_code == 429

    # Origin divergente bloqueado com 403
    assert _login(client, "helena", "SenhaForteHelena!2026", origin="https://evil.example", ip="198.51.100.88").status_code == 403

    # POST autenticado sem csrf_token bloqueado com 403
    c2 = env_ctx["app"].test_client()
    assert _login(c2, "helena", "SenhaForteHelena!2026", ip="198.51.100.88").status_code == 303
    r_no_csrf = c2.post(
        "/sair",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br"},
        data={},
    )
    assert r_no_csrf.status_code == 403


def test_achado_1_bloqueio_html_mime_injection_na_importacao_e_entrega(env_ctx):
    cfg = env_ctx["cfg"]
    tmp = env_ctx["tmp"]

    # 1a. Importação recusa mime_type divergente da extensão (ex.: .png declarando text/html)
    bad_mime_dir = _create_batch_dir(tmp / "lote_mime_bad", codigo="mime-bad", marca="cafe-aurora", nome="Mime Bad", with_video=False)
    m_path = bad_mime_dir / "manifesto-tecnico.json"
    m = json.loads(m_path.read_text(encoding="utf-8"))
    m["pecas"][0]["arquivos"][0]["mime_type"] = "text/html"
    m_path.write_text(json.dumps(m), encoding="utf-8")
    with pytest.raises(LoteValidacaoErro):
        importar_lote(cfg, bad_mime_dir, marca_slug="cafe-aurora")

    # 1b. Mesmo se registro no SQLite fosse adulterado para text/html, entrega força octet-stream + attachment
    ok_dir = _create_batch_dir(tmp / "lote_mime_ok", codigo="mime-ok", marca="cafe-aurora", nome="Mime Ok", with_video=False)
    res = importar_lote(cfg, ok_dir, marca_slug="cafe-aurora")
    from app.db import connect

    with connect(cfg.db_path) as conn:
        row = conn.execute("SELECT id, arquivos_json FROM lote_pecas WHERE revisao_id = ?", (res["revisao_id"],)).fetchone()
        arqs = json.loads(row["arquivos_json"])
        arqs[0]["mime_type"] = "text/html"
        conn.execute("UPDATE lote_pecas SET arquivos_json = ? WHERE id = ?", (json.dumps(arqs), row["id"]))

    c = env_ctx["app"].test_client()
    assert _login(c, "helena", "SenhaForteHelena!2026", ip="198.51.100.41").status_code == 303
    r = c.get(
        f"/lotes/{res['lote_id']}/revisoes/{res['revisao_id']}/pecas/P01/arquivos/0",
        base_url="https://social.exemplo.com.br",
    )
    assert r.status_code == 200
    assert r.headers["Content-Type"].startswith("application/octet-stream")
    assert "attachment" in r.headers.get("Content-Disposition", "")


def test_achado_2_meta_webhook_fail_closed_sem_segredo(tmp_path: Path):
    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    gerar_segredos(cfg_dir)
    cfg = load_config(
        {
            "SOCIAL_CONFIG_DIR": str(cfg_dir),
            "SOCIAL_STATE_DIR": str(state_dir),
            "SOCIAL_PUBLIC_URL": "https://social.exemplo.com.br",
        }
    )
    app = create_app(cfg)
    client = app.test_client()
    sr = _make_signed_request({"user_id": "999", "algorithm": "HMAC-SHA256"}, "qualquer")

    r1 = client.post("/meta/desautorizar", base_url="https://social.exemplo.com.br", data={"signed_request": sr})
    r2 = client.post("/meta/exclusao-dados", base_url="https://social.exemplo.com.br", data={"signed_request": sr})
    assert r1.status_code == 503 and r1.get_json()["error"] == "meta_webhook_nao_configurado"
    assert r2.status_code == 503 and r2.get_json()["error"] == "meta_webhook_nao_configurado"

    from app.db import connect

    with connect(cfg.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM meta_callbacks").fetchone()[0] == 0


def test_achado_3b_sucesso_de_login_nao_zera_contador_ip(env_ctx):
    client = env_ctx["client"]
    ip = "198.51.100.91"
    # 4 falhas tentando outra conta
    for _ in range(4):
        assert _login(client, "helena", "SenhaErrada!2026", ip=ip).status_code == 401
    # Login bem-sucedido de outro usuário (leitor_a) no mesmo IP NÃO deve zerar o contador de falhas do IP
    c_leitor = env_ctx["app"].test_client()
    assert _login(c_leitor, "leitor_a", "SenhaForteLeitor!2026", ip=ip).status_code == 303
    # 5ª falha do mesmo IP ainda dispara lockout 429
    assert _login(client, "aprov_beta", "SenhaErrada!2026", ip=ip).status_code == 429


def test_achado_4_zip_bomb_bloqueada_por_bytes_reais_descomprimidos(env_ctx, monkeypatch):
    from app import lotes as lotes_mod

    monkeypatch.setattr(lotes_mod, "MAX_ZIP_BYTES", 32 * 1024)

    # 4a. ZIP real altamente compressível com 2 arquivos de 24 KiB cada (cada um < 32 KiB, soma 48 KiB > 32 KiB)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.bin", b"\x00" * (24 * 1024))
        zf.writestr("b.bin", b"\x00" * (24 * 1024))
    raw_zip = buf.getvalue()
    assert len(raw_zip) < 4096
    with pytest.raises(LoteValidacaoErro, match="excede o limite"):
        lotes_mod.importar_lote_zip(env_ctx["cfg"], raw_zip, marca_slug="cafe-aurora")

    # 4b. Cabeçalho info.file_size falsificado (10 bytes), mas stream real descomprime 64 KiB
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomba.bin", b"A" * 10)
    raw_zip2 = buf2.getvalue()

    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, info, mode="r": io.BytesIO(b"A" * (64 * 1024)))
    with pytest.raises(LoteValidacaoErro, match="excede o limite"):
        lotes_mod.importar_lote_zip(env_ctx["cfg"], raw_zip2, marca_slug="cafe-aurora")

def test_achado_5_cabecalho_de_quem_nao_e_proxy_declarado_e_urlencode_proximo(env_ctx):
    client = env_ctx["client"]

    # X-Forwarded-Proto de quem não é proxy declarado é ignorado -> redireciona 308 para HTTPS
    r_http = client.get(
        "/entrar",
        base_url="http://social.exemplo.com.br",
        headers={"X-Forwarded-Proto": "https"},
        environ_base={"REMOTE_ADDR": "198.51.100.200"},
    )
    assert r_http.status_code == 308

    # X-Forwarded-For de quem não é proxy declarado é ignorado -> conta o endereço da conexão
    for i in range(4):
        r = client.post(
            "/entrar",
            base_url="https://social.exemplo.com.br",
            headers={"Origin": "https://social.exemplo.com.br", "X-Forwarded-For": f"203.0.113.{100 + i}"},
            environ_base={"REMOTE_ADDR": "198.51.100.201"},
            data={"usuario": f"naoexiste_{i}", "senha": "SenhaErrada!2026"},
        )
        assert r.status_code == 401
    r5 = client.post(
        "/entrar",
        base_url="https://social.exemplo.com.br",
        headers={"Origin": "https://social.exemplo.com.br", "X-Forwarded-For": "203.0.113.199"},
        environ_base={"REMOTE_ADDR": "198.51.100.201"},
        data={"usuario": "naoexiste_5", "senha": "SenhaErrada!2026"},
    )
    assert r5.status_code == 429

    # URL encoding de `proximo` preserva query strings com `&`
    r_redir = client.get("/lotes/1?revisao=2&aba=pecas", base_url="https://social.exemplo.com.br")
    assert r_redir.status_code == 303
    assert r_redir.headers["Location"] == "/entrar?proximo=%2Flotes%2F1%3Frevisao%3D2%26aba%3Dpecas"
