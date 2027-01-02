#!/usr/bin/env python3
"""CLI do Módulo 01: Empacotar em tar puro e criptografar com GPG (AES-256)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
REPO_ROOT = MODULE_DIR.parent

for path_entry in (str(REPO_ROOT), str(MODULE_DIR)):
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)

from packager import BatchSummary, executar_lote  # noqa: E402
from shared.config import ConfigError, arquivar_e_resetar_config, load_batch_config  # noqa: E402
from shared.env import DEFAULT_PASSPHRASE_ENV_VAR, EnvError, get_passphrase  # noqa: E402
from shared.logging_utils import setup_logging  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="01_empacotar_criptografar",
        description=(
            "Lê uma lista de pastas ou arquivos únicos de animes em um arquivo JSON, empacota cada item em "
            ".tar puro (sem compressão), criptografa com GPG (AES-256) em streaming e salva "
            "na pasta de entrada do Módulo 02 (02_upload_google_drive/entrada) com metadados, SHA-256 e MD5."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=REPO_ROOT / "config" / "pastas.json",
        help="Caminho do arquivo JSON de entrada (padrão: config/pastas.json).",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=REPO_ROOT / ".env",
        help="Caminho do arquivo .env com a passphrase (padrão: .env na raiz do repo).",
    )
    parser.add_argument(
        "--env-var",
        default=DEFAULT_PASSPHRASE_ENV_VAR,
        help=f"Nome da variável de ambiente da senha (padrão: {DEFAULT_PASSPHRASE_ENV_VAR}).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Reempacota e sobrescreve pastas ou arquivos que já estejam prontos na pasta de saída.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simula a execução sem gravar arquivos nem arquivar o JSON.",
    )
    parser.add_argument(
        "--manter-json",
        action="store_true",
        help="Não arquiva nem limpa o JSON de entrada ao concluir o lote com sucesso.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Exibe logs detalhados de depuração.",
    )
    return parser


def _imprimir_resumo(summary: BatchSummary, dry_run: bool, logger) -> None:
    logger.info("=" * 60)
    logger.info("RESUMO DA EXECUÇÃO%s", " (DRY-RUN)" if dry_run else "")
    logger.info("  Total processado : %d", len(summary.resultados))
    if dry_run:
        logger.info("  Simulados        : %d", len(summary.simulados))
    else:
        logger.info("  Sucessos         : %d", len(summary.sucessos))
    logger.info("  Pulados          : %d", len(summary.pulados))
    logger.info("  Falhas           : %d", len(summary.erros))
    if summary.arquivo_historico_json is not None:
        logger.info("  JSON arquivado   : %s", summary.arquivo_historico_json)
    logger.info("=" * 60)


def run_cli(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logger = setup_logging(verbose=args.verbose)

    try:
        batch_config = load_batch_config(args.config, repo_root=REPO_ROOT)
    except ConfigError as exc:
        logger.error("Erro na configuração: %s", exc)
        return 1

    if not batch_config.pastas:
        logger.info(
            "Nenhuma pasta ou arquivo listado em '%s'. Nada a fazer.",
            batch_config.config_path,
        )
        return 0

    passphrase: str | None = None
    try:
        passphrase = get_passphrase(env_var=args.env_var, env_file=args.env)
    except EnvError as exc:
        if args.dry_run:
            logger.warning("Aviso (dry-run): %s", exc)
        else:
            logger.error("Erro de credencial: %s", exc)
            return 1

    logger.info("Arquivo de entrada : %s", batch_config.config_path)
    logger.info("Pasta de saída     : %s", batch_config.pasta_saida)
    logger.info("Itens no lote      : %d", len(batch_config.pastas))

    try:
        summary = executar_lote(
            pastas=batch_config.pastas,
            pasta_saida=batch_config.pasta_saida,
            passphrase=passphrase,
            force=args.force,
            dry_run=args.dry_run,
            logger=logger,
        )
    except Exception as exc:
        logger.error("Erro fatal antes de iniciar o lote: %s", exc)
        return 1

    if not args.dry_run and not summary.teve_erros:
        if args.manter_json:
            logger.info("Flag --manter-json ativa: '%s' mantido sem alterações.", batch_config.config_path)
        else:
            arquivo_historico = arquivar_e_resetar_config(batch_config)
            summary.arquivo_historico_json = arquivo_historico
            logger.info(
                "Lote 100%% concluído! JSON arquivado em '%s' e '%s' resetado com lista vazia.",
                arquivo_historico,
                batch_config.config_path,
            )
    elif summary.teve_erros:
        logger.warning(
            "Houve %d falha(s) no lote: '%s' foi preservado para correção/reexecução.",
            len(summary.erros),
            batch_config.config_path,
        )

    _imprimir_resumo(summary, dry_run=args.dry_run, logger=logger)
    return 1 if summary.teve_erros else 0


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
