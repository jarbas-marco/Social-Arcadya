"""CLI administrativo do social-arcadya (`python -m app.cli ...`).

Nunca aceita senha em argv; senhas são lidas exclusivamente via getpass (sem eco)
ou stdin explícito (`--password-stdin`).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys

from app import demonstracao, idioma
from app.auth import AuthErro, ROLES, alterar_senha, criar_usuario, liberar_entrada
from app.config import ConfigErro, gerar_segredos, load_config
from app.contas import ContaErro, garantir_conta_manual_marca, vincular_conta_marca
from app.db import connect, init_db
from app.lotes import LoteErro, importar_lote
from app.marcas import MarcaErro, criar_marca, listar_marcas
from app.metricas import MetricaErro, coletar_metricas_posts, registrar_metrica_conta_diaria
from app.idioma import tr, traduzir
from app.ordens import OrdemErro
from app.primeira_subida import iniciar, texto_da_senha_inicial
from app.publicador import PublicadorErro
from app.redes_catalogo import listar_redes, resolver_modo_efetivo
from app.relatorios import RelatorioAcessoNegadoErro, RelatorioErro
from app.conectores import (
    CATALOGO_CONECTORES,
    ConectorAcessoNegadoErro,
    ConectorErro,
    registrar_conector,
    sincronizar_conector,
    sincronizar_conectores_pendentes,
)
from app.trabalhador import executar_ciclo, montar_publicador, rodar
from app.trafego import (
    PLATAFORMAS_MIDIA,
    TrafegoAcessoNegadoErro,
    TrafegoErro,
    criar_link_utm,
    importar_trafego,
)


def _ler_senha(from_stdin: bool) -> str:
    if from_stdin:
        line = sys.stdin.readline()
        if not line:
            raise AuthErro("Nenhuma senha fornecida na entrada padrão.")
        return line.rstrip("\r\n")
    s1 = getpass.getpass(tr("Senha (mínimo 10 caracteres): "))
    s2 = getpass.getpass(tr("Confirme a senha: "))
    if s1 != s2:
        raise AuthErro("As senhas informadas não conferem.")
    return s1


def _copia(cfg, comando: str) -> int:
    from app.copia_seguranca import CopiaErro, criar_copia, restaurar_copia

    entrada = sys.stdin.buffer
    try:
        senha = entrada.readline(1024).rstrip(b"\r\n").decode("utf-8")
        if comando == "copia-criar":
            if sys.stdout.isatty():
                raise CopiaErro("Mande a saída para um arquivo ou use ops/copia-criar.sh.")
            res = criar_copia(cfg, sys.stdout.buffer, senha=senha)
            texto = tr("Cópia pronta: {arquivos} arquivos, {mb} MB.", arquivos=res["arquivos"], mb=f"{res['bytes'] / 1048576:.1f}")
            if res["midias_ausentes"]:
                texto += " " + tr("Atenção: {n} mídias citadas no banco não existem mais neste volume.", n=len(res["midias_ausentes"]))
        else:
            res = restaurar_copia(cfg, entrada, senha=senha)
            texto = tr(
                "Restaurado: {arquivos} arquivos, da cópia de {quando}.\n"
                "Posts que esperam a sua decisão na Agenda: {posts}. "
                "Oks de anúncio a dar de novo: {oks}. Entre de novo com a mesma senha.",
                arquivos=res["arquivos"], quando=res["feita_em"], posts=res["posts_para_decidir"], oks=res["oks_de_anuncio_a_refazer"],
            )
    except (CopiaErro, UnicodeDecodeError, OSError) as exc:
        motivo = traduzir(str(exc)) if isinstance(exc, CopiaErro) else tr("não foi possível ler ou gravar ({erro})", erro=type(exc).__name__)
        print(tr("ERRO: {motivo}", motivo=motivo), file=sys.stderr)
        return 1
    print(texto, file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Administração local do social-arcadya")
    sub = parser.add_subparsers(dest="comando", required=True)

    p_sec = sub.add_parser("gerar-segredos", help="Gera novos segredos em segredos.json (0600)")
    p_sec.add_argument("--force", action="store_true", help="Rotaciona segredos existentes")

    sub.add_parser(
        "garantir-chave-tokens",
        help="Garante token_enc_key (AES-256-GCM) em segredos.json sem rotacionar chaves de sessão",
    )

    sub.add_parser(
        "iniciar",
        help="Primeira subida: cria segredos, banco, marca e usuário inicial. Repetir não muda nada",
    )
    p_tr = sub.add_parser("trabalhador", help="Processa a fila de publicação sem parar")
    p_tr.add_argument("--intervalo", type=int, default=45, help="Segundos entre um ciclo e outro (padrão: 45)")

    p_demo = sub.add_parser("demonstracao", help="Marca inventada com posts e um anúncio, para mexer antes de ligar contas")
    p_demo.add_argument("acao", choices=("criar", "apagar"), help="Repetir 'criar' só completa o que falta")

    sub.add_parser("init-db", help="Inicializa esquema SQLite WAL")

    p_m = sub.add_parser("criar-marca", help="Cadastra uma nova marca")
    p_m.add_argument("--slug", required=True, help="Identificador único (ex.: cafe-aurora)")
    p_m.add_argument("--nome", required=True, help="Nome exibido da marca")
    p_m.add_argument("--fuso", default="America/Sao_Paulo", help="Fuso horário IANA (padrão: America/Sao_Paulo)")

    sub.add_parser("listar-marcas", help="Lista marcas cadastradas")
    sub.add_parser("listar-redes", help="Lista catálogo declarativo das 9 redes suportadas")

    p_u = sub.add_parser("criar-usuario", help="Cria usuário individual com senha scrypt e escopo por marca")
    p_u.add_argument("--usuario", required=True, help="Username nominal (sem espaços)")
    p_u.add_argument("--nome", default=None, help="Nome completo ou de exibição")
    p_u.add_argument("--papel", required=True, choices=ROLES, help="Papel do usuário")
    p_u.add_argument("--marcas", required=True, help="Slugs de marcas separados por vírgula")
    p_u.add_argument("--administrador", action="store_true", help="Cuida de marcas, usuários e aplicativos das redes")
    p_u.add_argument("--password-stdin", action="store_true", help="Lê senha da entrada padrão (nunca em argv)")

    p_pw = sub.add_parser("alterar-senha", help="Altera senha de um usuário e revoga sessões ativas")
    p_pw.add_argument("--usuario", required=True)
    p_pw.add_argument("--password-stdin", action="store_true")

    sub.add_parser("liberar-entrada", help="Zera as tentativas erradas de senha, quando a entrada ficou travada")

    p_imp = sub.add_parser("importar-lote", help="Importa pasta com manifesto-tecnico.json e valida todos os SHA-256")
    p_imp.add_argument("pasta", help="Caminho da pasta contendo manifesto-tecnico.json e mídias")
    p_imp.add_argument("--marca", default=None, help="Slug da marca proprietária do lote")
    p_imp.add_argument("--codigo", default=None, help="Sobrescreve código do lote (opcional)")
    p_imp.add_argument("--semana", default=None, help="Semana de referência YYYY-MM-DD (opcional)")

    p_vc = sub.add_parser("vincular-conta", help="Vincula conta social (automática ou manual) a uma marca")
    p_vc.add_argument("--marca", required=True, help="Slug da marca")
    p_vc.add_argument("--rede", required=True, help="Slug ou provedor da rede (ex.: instagram, tiktok-business, kwai)")
    p_vc.add_argument("--postiz-id", default="", help="ID da integração no Postiz (obrigatório sem --manual)")
    p_vc.add_argument("--nome", default="", help="Nome exibido da conta")
    p_vc.add_argument("--identificador", default="", help="Identificador nativo (@handle ou ID da página)")
    p_vc.add_argument("--manual", action="store_true", help="Cria conta virtual em modo manual assistido")

    sub.add_parser("processar-ordens", help="Executa fila idempotente, aplica regra de atraso >2h e reconcilia recibos")

    p_cm = sub.add_parser("coletar-metricas", help="Coleta métricas nativas 24h e 72h dos posts publicados")
    p_cm.add_argument("--marca", default="", help="Slug opcional da marca")

    p_rs = sub.add_parser("relatorio-semanal", help="Emite relatório semanal JSON da marca")
    p_rs.add_argument("--marca", required=True, help="Slug da marca")
    p_rs.add_argument("--inicio", default="", help="Data inicial YYYY-MM-DD")
    p_rs.add_argument("--fim", default="", help="Data final YYYY-MM-DD")

    p_utm = sub.add_parser("criar-utm", help="Cria link rastreável UTM padronizado no catálogo da marca")
    p_utm.add_argument("--marca", required=True, help="Slug da marca")
    p_utm.add_argument("--nome", required=True, help="Identificação interna do link")
    p_utm.add_argument("--url", required=True, help="URL de destino")
    p_utm.add_argument("--source", required=True, help="utm_source")
    p_utm.add_argument("--medium", required=True, help="utm_medium")
    p_utm.add_argument("--campaign", required=True, help="utm_campaign")
    p_utm.add_argument("--content", default="", help="utm_content opcional")
    p_utm.add_argument("--term", default="", help="utm_term opcional")

    p_itr = sub.add_parser("importar-trafego", help="Importa relatório CSV/JSON de Mídia Paga ou Web Analytics")
    p_itr.add_argument("--marca", required=True, help="Slug da marca")
    p_itr.add_argument("--tipo", required=True, choices=("midia_paga", "web_analytics"), help="Tipo de relatório")
    p_itr.add_argument(
        "--plataforma",
        default="web_geral",
        choices=(*PLATAFORMAS_MIDIA.keys(), "web_geral"),
        help="Plataforma (meta_ads, google_ads, tiktok_ads, linkedin_ads ou web_geral)",
    )
    p_itr.add_argument("--arquivo", required=True, help="Caminho do arquivo CSV ou JSON")

    p_rcn = sub.add_parser(
        "registrar-conector",
        help="Cadastra conector cifrado lendo segredo JSON via --arquivo-credencial ou stdin (nunca em argv)",
    )
    p_rcn.add_argument("--marca", required=True, help="Slug da marca")
    p_rcn.add_argument("--provedor", required=True, choices=tuple(CATALOGO_CONECTORES.keys()), help="Provedor externo")
    p_rcn.add_argument("--identificador", required=True, help="ID da conta/propriedade externa")
    p_rcn.add_argument("--modo-auth", required=True, choices=("service_account", "oauth2", "token_sistema", "api_key", "chave_p8"))
    p_rcn.add_argument("--config-json", default="{}", help="JSON público opcional (bucket_id, product_ids, moeda)")
    p_rcn.add_argument("--nome", default="", help="Nome amigável")
    p_rcn.add_argument("--arquivo-credencial", default="", help="Arquivo JSON local (0600) com os campos secretos")
    p_rcn.add_argument("--credencial-stdin", action="store_true", help="Lê JSON de credencial da entrada padrão")
    p_rcn.add_argument("--auto-sync", action="store_true", help="Ativa sincronização periódica a cada 24h")

    p_scn = sub.add_parser("sincronizar-conectores", help="Sincroniza conectores de leitura sob demanda")
    p_scn.add_argument("--marca", default="", help="Slug opcional da marca")
    p_scn.add_argument("--conector-id", type=int, default=0, help="Sincroniza apenas um conector específico")
    p_scn.add_argument("--dias", type=int, default=28, help="Janela em dias (padrão: 28)")

    p_cresc = sub.add_parser("registrar-crescimento-conta", help="Registra snapshot diário de perfil social (seguidores, alcance, visitas, bio)")
    p_cresc.add_argument("--conta-id", required=True, type=int, help="ID da conta social")
    p_cresc.add_argument("--data", default="", help="Data YYYY-MM-DD (padrão: hoje UTC)")
    p_cresc.add_argument("--seguidores", default="", help="Total de seguidores")
    p_cresc.add_argument("--alcance", default="", help="Alcance do perfil no dia")
    p_cresc.add_argument("--visitas", default="", help="Visitas ao perfil no dia")
    p_cresc.add_argument("--cliques-bio", default="", help="Cliques no link da bio no dia")

    for nome, ajuda in (
        ("copia-criar", "Escreve na saída uma cópia de tudo: banco, configuração e mídia"),
        ("copia-restaurar", "Lê uma cópia da entrada e restaura num volume vazio"),
    ):
        p_cp = sub.add_parser(nome, help=f"{ajuda}. A 1ª linha da entrada é a senha; em branco, sem senha")
        p_cp.set_defaults(copia=True)
    _traduzir_ajuda(parser)
    return parser


def _traduzir_ajuda(parser: argparse.ArgumentParser) -> None:
    parser.description = traduzir(parser.description)
    for acao in parser._actions:
        if isinstance(acao, argparse._SubParsersAction):
            for item in acao._choices_actions:
                item.help = traduzir(item.help)
            for comando in acao.choices.values():
                _traduzir_ajuda(comando)
        elif acao.dest != "help":
            acao.help = traduzir(acao.help)


def main(argv: list[str] | None = None) -> int:
    # Aqui não há navegador nem pessoa: vale o padrão da casa. O trabalhador só escreve registro, sempre em português.
    with idioma.em((os.environ.get("SOCIAL_IDIOMA") or "").strip().lower()):
        return _executar(argv)


def _executar(argv: list[str] | None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    os.umask(0o077)  # banco, segredos e mídia nascem privados, sem depender de quem iniciou o processo
    try:
        cfg = load_config()
        if args.comando == "gerar-segredos":
            res = gerar_segredos(cfg.config_dir, force=args.force)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "garantir-chave-tokens":
            cfg.resolve_token_enc_key()
            print(
                json.dumps(
                    {"ok": True, "key": "token_enc_key", "path": str(cfg.config_dir / "segredos.json")},
                    ensure_ascii=False,
                )
            )
            return 0

        if args.comando == "iniciar":
            senha = iniciar(cfg)
            if senha is not None:
                print(texto_da_senha_inicial(cfg, senha), flush=True)
            else:
                print(tr("Social Arcadya pronto em {endereco}", endereco=cfg.public_url), flush=True)
            return 0

        if getattr(args, "copia", False):
            return _copia(cfg, args.comando)

        cfg.ensure_dirs()
        init_db(cfg.db_path)

        if args.comando == "trabalhador":
            return rodar(cfg, intervalo=args.intervalo)

        if args.comando == "init-db":
            print(json.dumps({"ok": True, "db_path": str(cfg.db_path)}, ensure_ascii=False))
            return 0

        if args.comando == "demonstracao":
            if args.acao == "apagar":
                apagou = demonstracao.apagar(cfg)
                print(tr("Demonstração apagada.") if apagou else tr("Não há demonstração para apagar."))
                return 0
            res = demonstracao.criar(cfg)
            if res["posts"] or res["anuncios"]:
                print(tr("Demonstração pronta: {marca}.", marca=res["marca"]["nome"]))
                endereco = f"{cfg.public_url}/agenda?marca={res['marca']['slug']}&dia={res['primeiro_dia']}"
                print(tr("Comece por aqui: {endereco}", endereco=endereco))
            else:
                print(tr("A demonstração já existe e ficou como está. Para recomeçar, apague e crie de novo."))
            print(tr("Para tirar depois: python -m app.cli demonstracao apagar"))
            return 0

        if args.comando == "criar-marca":
            marca = criar_marca(cfg.db_path, slug=args.slug, nome=args.nome, fuso_horario=args.fuso)
            print(json.dumps(marca, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "listar-marcas":
            print(json.dumps(listar_marcas(cfg.db_path), ensure_ascii=False, indent=2))
            return 0

        if args.comando == "listar-redes":
            redes = []
            for r in listar_redes():
                redes.append(
                    {
                        "slug": r["slug"],
                        "nome": r["nome"],
                        "onda": r["onda"],
                        "provedor": r.get("provedor"),
                        "modo_efetivo": resolver_modo_efetivo(r, autorizar_gasto_x=cfg.autorizar_gasto_x),
                        "callback_path": r.get("callback_path"),
                        "env_keys": r.get("env_keys", []),
                    }
                )
            print(json.dumps(redes, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "criar-usuario":
            senha = _ler_senha(args.password_stdin)
            marcas_list = [m.strip() for m in args.marcas.split(",") if m.strip()]
            res = criar_usuario(
                cfg.db_path,
                username=args.usuario,
                nome=args.nome or args.usuario,
                senha=senha,
                papel=args.papel,
                marcas_slugs=marcas_list,
                administrador=args.administrador,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "alterar-senha":
            senha = _ler_senha(args.password_stdin)
            alterar_senha(cfg.db_path, username=args.usuario, nova_senha=senha)
            print(json.dumps({"ok": True, "usuario": args.usuario}, ensure_ascii=False))
            return 0

        if args.comando == "liberar-entrada":
            with connect(cfg.db_path) as conn:
                liberar_entrada(conn)
            print(tr("Entrada liberada."))
            return 0

        if args.comando == "importar-lote":
            res = importar_lote(
                cfg,
                args.pasta,
                marca_slug=args.marca,
                codigo_override=args.codigo,
                semana_override=args.semana,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "vincular-conta":
            if args.manual:
                conta = garantir_conta_manual_marca(
                    cfg,
                    None,
                    marca_slug=args.marca,
                    rede_slug=args.rede,
                    nome=args.nome or None,
                )
            else:
                if not args.postiz_id.strip():
                    raise ContaErro("Informe --postiz-id ou use --manual.")
                conta = vincular_conta_marca(
                    cfg,
                    None,
                    marca_slug=args.marca,
                    rede_ou_provedor=args.rede,
                    postiz_id=args.postiz_id,
                    nome=args.nome,
                    identificador_rede=args.identificador,
                )
            print(json.dumps(conta, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "processar-ordens":
            res = executar_ciclo(cfg)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "coletar-metricas":
            pub = montar_publicador(cfg)
            res = coletar_metricas_posts(cfg, pub, marca_slug=args.marca or None)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "relatorio-semanal":
            from app.marcas import obter_marca_por_slug
            from app.relatorios import gerar_relatorio_semanal_marca

            marca = obter_marca_por_slug(cfg.db_path, args.marca)
            if not marca or not marca["ativa"]:
                raise MarcaErro(f"Marca não encontrada ou inativa: {args.marca}")
            res = gerar_relatorio_semanal_marca(
                cfg,
                marca,
                inicio=args.inicio or None,
                fim=args.fim or None,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "criar-utm":
            from app.marcas import obter_marca_por_slug

            marca = obter_marca_por_slug(cfg.db_path, args.marca)
            if not marca or not marca["ativa"]:
                raise MarcaErro(f"Marca não encontrada ou inativa: {args.marca}")
            res = criar_link_utm(
                cfg.db_path,
                marca_id=int(marca["id"]),
                nome=args.nome,
                url_destino=args.url,
                utm_source=args.source,
                utm_medium=args.medium,
                utm_campaign=args.campaign,
                utm_content=args.content,
                utm_term=args.term,
                username="cli",
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "importar-trafego":
            from pathlib import Path

            res = importar_trafego(
                cfg,
                marca_slug=args.marca,
                tipo=args.tipo,
                plataforma=args.plataforma,
                arquivo_bytes=Path(args.arquivo).read_bytes(),
                username="cli",
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "registrar-conector":
            from pathlib import Path
            from app.marcas import obter_marca_por_slug

            marca = obter_marca_por_slug(cfg.db_path, args.marca)
            if not marca or not marca["ativa"]:
                raise MarcaErro(f"Marca não encontrada ou inativa: {args.marca}")
            if args.credencial_stdin:
                bruto_cred = sys.stdin.read()
            elif args.arquivo_credencial:
                bruto_cred = Path(args.arquivo_credencial).read_text(encoding="utf-8")
            else:
                raise ConectorErro("Informe --arquivo-credencial ou --credencial-stdin (segredos nunca vão em argv).")
            try:
                seg_obj = json.loads(bruto_cred)
            except ValueError as exc:
                raise ConectorErro("Credencial deve ser um objeto JSON válido.") from exc
            if not isinstance(seg_obj, dict):
                raise ConectorErro("Credencial deve ser um objeto JSON.")
            res = registrar_conector(
                cfg,
                marca_id=int(marca["id"]),
                provedor=args.provedor,
                nome=args.nome,
                identificador_externo=args.identificador,
                modo_auth=args.modo_auth,
                segredo_payload=seg_obj,
                config_publica=json.loads(getattr(args, "config_json", "{}") or "{}"),
                auto_sync=args.auto_sync,
                username="cli",
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "sincronizar-conectores":
            if args.conector_id:
                if not args.marca:
                    raise ConectorErro("Informe --marca ao sincronizar um --conector-id específico.")
                res = sincronizar_conector(
                    cfg,
                    marca_slug=args.marca,
                    conector_id=args.conector_id,
                    dias=args.dias,
                    username="cli",
                )
            else:
                res = sincronizar_conectores_pendentes(
                    cfg,
                    marca_slug=args.marca or None,
                    apenas_auto=False,
                )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.comando == "registrar-crescimento-conta":
            res = registrar_metrica_conta_diaria(
                cfg,
                None,
                conta_id=args.conta_id,
                data=args.data or None,
                seguidores=args.seguidores if args.seguidores != "" else None,
                alcance_perfil=args.alcance if args.alcance != "" else None,
                visitas_perfil=args.visitas if args.visitas != "" else None,
                cliques_bio=args.cliques_bio if args.cliques_bio != "" else None,
                origem="cli",
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        parser.error(tr("Comando desconhecido"))
        return 2
    except (
        ConfigErro,
        AuthErro,
        MarcaErro,
        demonstracao.DemonstracaoErro,
        LoteErro,
        ContaErro,
        OrdemErro,
        PublicadorErro,
        MetricaErro,
        RelatorioErro,
        RelatorioAcessoNegadoErro,
        TrafegoErro,
        TrafegoAcessoNegadoErro,
        ConectorErro,
        ConectorAcessoNegadoErro,
    ) as err:
        print(tr("ERRO: {motivo}", motivo=traduzir(str(err))), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
