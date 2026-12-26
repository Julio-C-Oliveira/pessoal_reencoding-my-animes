#!/usr/bin/env python3
"""CLI do Módulo 02: Autenticação e upload resumível para Google Drive (Animes/original)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
REPO_ROOT = MODULE_DIR.parent

for path_entry in (str(REPO_ROOT), str(MODULE_DIR)):
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)

from gdrive import GoogleDriveClient, load_drive_config, run_interactive_auth  # noqa: E402
from uploader import (  # noqa: E402
    UploadBatchSummary,
    executar_upload_lote,
    format_bytes,
    listar_pacotes_pendentes,
)
from shared.env import EnvError  # noqa: E402
from shared.logging_utils import setup_logging  # noqa: E402
from shared.registry import DEFAULT_REGISTRY_REL_PATH  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="02_upload_google_drive",
        description=(
            "Envia os pacotes criptografados (.tar.gpg e .meta.json) de "
            "02_upload_google_drive/entrada/ para Animes/original no Google Drive "
            "usando upload resumível com validação de MD5."
        ),
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=REPO_ROOT / ".env",
        help="Caminho do arquivo .env com GOOGLE_CLIENT_ID e GOOGLE_CLIENT_SECRET (padrão: .env).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=MODULE_DIR / "state",
        help="Pasta de estado para token.json e sessões resumíveis (padrão: 02_upload_google_drive/state).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Exibe logs detalhados de depuração.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcomando: auth
    p_auth = subparsers.add_parser(
        "auth",
        help="Autoriza o acesso ao Google Drive via OAuth 2.0 (executar uma única vez).",
    )
    p_auth.add_argument(
        "--no-browser",
        action="store_true",
        help="Não abre o navegador automaticamente; apenas imprime a URL de autorização.",
    )

    # Subcomando: status
    p_status = subparsers.add_parser(
        "status",
        help="Mostra pacotes pendentes na pasta entrada/ e consulta cota do Google Drive.",
    )
    p_status.add_argument(
        "--entrada",
        type=Path,
        default=MODULE_DIR / "entrada",
        help="Pasta de entrada com os .tar.gpg prontos (padrão: 02_upload_google_drive/entrada).",
    )

    # Subcomando: upload
    p_upload = subparsers.add_parser(
        "upload",
        help="Envia todos os .tar.gpg pendentes para Animes/original e move os confirmados para enviados/.",
    )
    p_upload.add_argument(
        "--entrada",
        type=Path,
        default=MODULE_DIR / "entrada",
        help="Pasta de entrada com os .tar.gpg prontos (padrão: 02_upload_google_drive/entrada).",
    )
    p_upload.add_argument(
        "--enviados",
        type=Path,
        default=MODULE_DIR / "enviados",
        help="Pasta local para mover arquivos após upload confirmado (padrão: 02_upload_google_drive/enviados).",
    )
    p_upload.add_argument(
        "--sem-meta",
        action="store_true",
        help="Não envia o arquivo .meta.json para o Google Drive (envia apenas o .tar.gpg).",
    )
    p_upload.add_argument(
        "--registro",
        type=Path,
        default=REPO_ROOT / DEFAULT_REGISTRY_REL_PATH,
        help="Caminho do registro permanente de envios (padrão: registro/historico_envios.json).",
    )
    p_upload.add_argument(
        "--dry-run",
        action="store_true",
        help="Simula o envio sem conectar ao Google Drive nem mover arquivos locais.",
    )

    return parser


def _imprimir_resumo(summary: UploadBatchSummary, dry_run: bool, logger) -> None:
    logger.info("=" * 60)
    logger.info("RESUMO DO UPLOAD%s", " (DRY-RUN)" if dry_run else "")
    logger.info("  Pasta remota     : %s", summary.pasta_remota)
    logger.info("  Total encontrado : %d", len(summary.resultados))
    if dry_run:
        logger.info("  Simulados        : %d", len(summary.simulados))
    else:
        logger.info("  Enviados novos   : %d", len(summary.enviados))
        logger.info("  Já no Drive      : %d", len(summary.ja_existiam))
    logger.info("  Falhas           : %d", len(summary.erros))
    logger.info("=" * 60)


def run_cli(
    argv: list[str] | None = None,
    *,
    client_factory=None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logger = setup_logging(verbose=args.verbose)

    try:
        drive_config = load_drive_config(env_file=args.env, state_dir=args.state_dir)
    except EnvError as exc:
        logger.error("Erro na configuração do ambiente: %s", exc)
        return 1

    pasta_remota_label = f"{drive_config.root_folder_name}/{drive_config.subfolder_name}"

    if args.command == "auth":
        try:
            run_interactive_auth(drive_config, open_browser=not args.no_browser)
            return 0
        except Exception as exc:
            logger.error("Falha na autenticação OAuth 2.0: %s", exc)
            return 1

    if args.command == "status":
        pacotes = listar_pacotes_pendentes(args.entrada)
        total_bytes = sum(p.tamanho_bytes for p in pacotes)
        logger.info("Pasta de entrada : %s", args.entrada)
        logger.info("Destino no Drive : %s", pasta_remota_label)
        logger.info("Pacotes pendentes: %d (%s)", len(pacotes), format_bytes(total_bytes))
        for pacote in pacotes:
            meta_tag = "+ .meta.json" if pacote.arquivo_meta else "(sem .meta.json)"
            logger.info("  - %s (%s) %s", pacote.arquivo_gpg.name, format_bytes(pacote.tamanho_bytes), meta_tag)

        if drive_config.token_path.is_file():
            try:
                client = client_factory(drive_config) if client_factory else GoogleDriveClient(drive_config)
                quota = client.get_quota()
                livre = format_bytes(quota.free_bytes) if quota.free_bytes is not None else "ilimitado"
                logger.info("Google Drive     : autenticado como %s (livre: %s)", quota.user_email, livre)
            except Exception as exc:
                logger.warning("Não foi possível consultar o Google Drive: %s", exc)
                return 1
        else:
            logger.warning(
                "Token OAuth ainda não configurado em '%s'. Rode: python3 02_upload_google_drive/main.py auth",
                drive_config.token_path,
            )
        return 0

    if args.command == "upload":
        client = None
        if not args.dry_run:
            try:
                client = client_factory(drive_config) if client_factory else GoogleDriveClient(drive_config)
            except Exception as exc:
                logger.error("Não foi possível inicializar o cliente do Google Drive: %s", exc)
                return 1

        summary = executar_upload_lote(
            pasta_entrada=args.entrada,
            pasta_enviados=args.enviados,
            state_dir=args.state_dir,
            client=client,
            registry_path=args.registro,
            pasta_remota_label=pasta_remota_label,
            enviar_meta=not args.sem_meta,
            dry_run=args.dry_run,
            logger=logger,
        )
        _imprimir_resumo(summary, dry_run=args.dry_run, logger=logger)
        return 1 if summary.teve_erros else 0

    return 1


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
