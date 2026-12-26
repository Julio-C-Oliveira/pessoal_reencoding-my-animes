#!/usr/bin/env python3
"""CLI do Módulo 04: Limpeza local segura de pastas originais e .tar.gpg após envio ao Google Drive."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
REPO_ROOT = MODULE_DIR.parent
MOD_02_DIR = REPO_ROOT / "02_upload_google_drive"

for path_entry in (str(REPO_ROOT), str(MODULE_DIR), str(MOD_02_DIR)):
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)

from cleaner import CleanupCandidate, CleanupSummary, executar_limpeza, format_bytes  # noqa: E402
from gdrive import GoogleDriveClient, load_drive_config  # noqa: E402
from shared.env import EnvError  # noqa: E402
from shared.logging_utils import setup_logging  # noqa: E402
from shared.registry import DEFAULT_REGISTRY_REL_PATH, UploadRegistry  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="04_limpeza_local",
        description=(
            "Remove localmente os arquivos originais e os .tar.gpg já enviados ao Google Drive, "
            "mantendo um registro permanente (registro/historico_envios.json) para nunca tentar "
            "limpar novamente o que já foi limpo. Por padrão roda em MODO SIMULAÇÃO (sem apagar nada)."
        ),
    )
    parser.add_argument(
        "--executar",
        action="store_true",
        help="Executa a exclusão real (sem esta flag, apenas simula e verifica o Google Drive).",
    )
    parser.add_argument(
        "--sim",
        action="store_true",
        help="Pula a confirmação interativa 'SIM' quando usado junto com --executar.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Exibe o histórico do registro local (enviados pendentes de limpeza vs já limpos) e sai.",
    )
    parser.add_argument(
        "--sem-verificar-drive",
        action="store_true",
        help="Não consulta a API do Google Drive antes de apagar (confia apenas no registro/.meta.json local).",
    )
    parser.add_argument(
        "--apenas",
        action="append",
        default=None,
        help="Limpa apenas o(s) nome(s) de anime/.tar informado(s) (pode repetir a flag).",
    )
    parser.add_argument(
        "--registro",
        type=Path,
        default=REPO_ROOT / DEFAULT_REGISTRY_REL_PATH,
        help="Caminho do registro local permanente (padrão: registro/historico_envios.json).",
    )
    parser.add_argument(
        "--enviados",
        type=Path,
        default=MOD_02_DIR / "enviados",
        help="Pasta onde o Módulo 02 coloca os .tar.gpg/.meta.json enviados (padrão: 02_upload_google_drive/enviados).",
    )
    parser.add_argument(
        "--metas-arquivo",
        type=Path,
        default=REPO_ROOT / "registro" / "metas",
        help="Pasta onde os .meta.json leves são preservados após limpar os .tar.gpg (padrão: registro/metas).",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=REPO_ROOT / ".env",
        help="Arquivo .env com credenciais OAuth do Google Drive (padrão: .env).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=MOD_02_DIR / "state",
        help="Pasta com o token.json do Módulo 02 (padrão: 02_upload_google_drive/state).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Exibe logs detalhados (DEBUG).",
    )
    return parser


def _setup_clean_logger(verbose: bool) -> logging.Logger:
    if verbose:
        return setup_logging(verbose=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        stream=sys.stdout,
        force=True,
    )
    return logging.getLogger("reencoding_animes.limpeza")


def _short_path(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def _confirmacao_interativa(candidatos: list[CleanupCandidate]) -> bool:
    total = sum(c.total_a_liberar_bytes for c in candidatos)
    print(f"ATENÇÃO: exclusão PERMANENTE de {len(candidatos)} anime(s) ({format_bytes(total)}):")
    for c in candidatos:
        print(f"  - {c.nome_pasta} ({format_bytes(c.total_a_liberar_bytes)})")
        if c.tar_existe and c.caminho_tar_local:
            print(f"      .tar    : {_short_path(c.caminho_tar_local)} ({format_bytes(c.tar_bytes_local)})")
        if c.origem_existe and c.caminho_origem:
            print(f"      original: {_short_path(c.caminho_origem)} ({format_bytes(c.origem_bytes_local)})")
    print()
    try:
        resposta = input("Digite 'SIM' para confirmar a exclusão permanente: ").strip()
    except EOFError:
        return False
    return resposta == "SIM"


def _imprimir_status_registro(registry_path: Path, pasta_enviados: Path, logger) -> int:
    registry = UploadRegistry(registry_path)
    registry.sincronizar_pasta_enviados(pasta_enviados)

    enviados = [it for it in registry.itens.values() if it.get("status") != "limpo"]
    limpos = [it for it in registry.itens.values() if it.get("status") == "limpo"]
    total_liberado = sum(int(it.get("espaco_liberado_bytes", 0)) for it in limpos)

    logger.info(
        "Registro: %d total | %d pendente(s) | %d limpo(s) (%s liberados)\n",
        len(registry.itens),
        len(enviados),
        len(limpos),
        format_bytes(total_liberado),
    )
    if enviados:
        logger.info("Pendentes de limpeza:")
        for it in sorted(enviados, key=lambda x: str(x.get("arquivo_tar", "")).lower()):
            nome = it.get("nome_pasta") or str(it.get("arquivo_tar", "")).removesuffix(".tar.gpg")
            tam_tar = format_bytes(int(it.get("tamanho_tar_bytes") or 0))
            logger.info("  - %s (.tar: %s)", nome, tam_tar)
        logger.info("")
    if limpos:
        logger.info("Já limpos:")
        for it in sorted(limpos, key=lambda x: str(x.get("arquivo_tar", "")).lower()):
            nome = it.get("nome_pasta") or str(it.get("arquivo_tar", "")).removesuffix(".tar.gpg")
            lib = format_bytes(int(it.get("espaco_liberado_bytes", 0)))
            logger.info("  - %s (liberado: %s | em %s)", nome, lib, it.get("limpo_em") or "?")
        logger.info("")
    return 0


def _imprimir_resumo(summary: CleanupSummary, executar: bool, logger) -> None:
    if executar:
        logger.info(
            "Resumo: %d limpo(s) (%s liberados) | %d já limpo(s) | %d bloqueado(s) | %d erro(s)",
            len(summary.limpos),
            format_bytes(summary.total_liberado_bytes),
            summary.ja_limpos_anteriormente,
            len(summary.bloqueados),
            len(summary.erros),
        )
    else:
        total_sim = sum(r.espaco_liberado_bytes for r in summary.simulados)
        logger.info(
            "Resumo (SIMULAÇÃO): %d apto(s) (%s) | %d já limpo(s) | %d bloqueado(s) | %d erro(s)",
            len(summary.simulados),
            format_bytes(total_sim),
            summary.ja_limpos_anteriormente,
            len(summary.bloqueados),
            len(summary.erros),
        )
        if summary.simulados:
            logger.info("Nenhum arquivo foi apagado. Para limpar de verdade, rode com: --executar")


def run_cli(
    argv: list[str] | None = None,
    *,
    client_factory=None,
    confirmar_fn=None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logger = _setup_clean_logger(verbose=args.verbose)

    if args.status:
        return _imprimir_status_registro(args.registro, args.enviados, logger)

    verificar_drive = not args.sem_verificar_drive
    client = None
    if verificar_drive:
        try:
            drive_config = load_drive_config(env_file=args.env, state_dir=args.state_dir)
            client = client_factory(drive_config) if client_factory else GoogleDriveClient(drive_config)
        except (EnvError, Exception) as exc:
            logger.error("Não foi possível inicializar o cliente do Google Drive: %s", exc)
            return 1

    prompt_cb = None
    if args.executar and not args.sim:
        prompt_cb = confirmar_fn or _confirmacao_interativa

    try:
        summary = executar_limpeza(
            registry_path=args.registro,
            pasta_enviados=args.enviados,
            pasta_metas_arquivo=args.metas_arquivo,
            repo_root=REPO_ROOT,
            client=client,
            verificar_drive=verificar_drive,
            executar=args.executar,
            confirmar_fn=prompt_cb,
            apenas=args.apenas,
            logger=logger,
        )
    except Exception as exc:
        logger.error("Erro fatal na limpeza local: %s", exc)
        return 1

    _imprimir_resumo(summary, executar=args.executar, logger=logger)
    return 1 if summary.teve_falhas else 0


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
