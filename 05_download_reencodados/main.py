#!/usr/bin/env python3
"""CLI do Módulo 05: Lista animes reencodados no Google Drive e baixa em streaming (1 episódio ou todos)."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Callable

MODULE_DIR = Path(__file__).resolve().parent
REPO_ROOT = MODULE_DIR.parent
MOD_02_DIR = REPO_ROOT / "02_upload_google_drive"

for path_entry in (str(REPO_ROOT), str(MODULE_DIR), str(MOD_02_DIR)):
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)

from downloader import (  # noqa: E402
    AnimeDetails,
    DownloadResult,
    EpisodeInfo,
    RemoteAnime,
    baixar_e_extrair_streaming,
    carregar_detalhes_anime,
    format_bytes,
    listar_animes_reencodados,
)
from gdrive import GoogleDriveClient, load_drive_config  # noqa: E402
from shared.env import DEFAULT_PASSPHRASE_ENV_VAR, EnvError, get_passphrase  # noqa: E402
from shared.logging_utils import setup_logging  # noqa: E402

DEFAULT_DOWNLOAD_DIR = MODULE_DIR / "animes_baixados"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="05_download_reencodados",
        description=(
            "Consulta os animes reencodados em Animes/reencodados no Google Drive, "
            "permite escolher qual anime baixar e se deseja baixar somente um episódio "
            "ou todos, descriptografando em streaming direto para 05_download_reencodados/animes_baixados/."
        ),
    )
    parser.add_argument(
        "--listar",
        action="store_true",
        help="Apenas exibe a lista de animes reencodados disponíveis no Google Drive e sai.",
    )
    parser.add_argument(
        "--anime",
        default=None,
        help="Seleciona diretamente o anime pelo nome (ou número na lista) sem perguntar.",
    )
    modo_group = parser.add_mutually_exclusive_group()
    modo_group.add_argument(
        "--todos",
        action="store_true",
        help="Baixa todos os episódios (e arquivos auxiliares) do anime escolhido.",
    )
    modo_group.add_argument(
        "--episodio",
        default=None,
        help="Baixa somente o episódio informado (número da lista, caminho relativo ou nome do arquivo).",
    )
    parser.add_argument(
        "--destino",
        type=Path,
        default=DEFAULT_DOWNLOAD_DIR,
        help=f"Pasta local de destino dos animes baixados (padrão: {DEFAULT_DOWNLOAD_DIR.relative_to(REPO_ROOT)}).",
    )
    parser.add_argument(
        "--pasta-remota",
        default=None,
        help="Caminho da pasta no Google Drive separado por '/' (padrão: <GDRIVE_ROOT_FOLDER_NAME>/reencodados).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Sobrescreve arquivos que já existam na pasta de destino.",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=REPO_ROOT / ".env",
        help="Arquivo .env com credenciais OAuth e ANIME_CRYPTO_PASSPHRASE (padrão: .env).",
    )
    parser.add_argument(
        "--env-var",
        default=DEFAULT_PASSPHRASE_ENV_VAR,
        help=f"Nome da variável de ambiente da senha GPG (padrão: {DEFAULT_PASSPHRASE_ENV_VAR}).",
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
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(line_buffering=True)
        except Exception:
            pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        stream=sys.stdout,
        force=True,
    )
    return logging.getLogger("reencoding_animes.download")


def _prompt_escolha_numero(
    mensagem: str,
    max_valor: int,
    input_fn: Callable[[str], str],
    logger: logging.Logger,
) -> int | None:
    """Lê um inteiro entre 0 (cancelar) e max_valor."""
    while True:
        try:
            raw = input_fn(mensagem).strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if raw == "":
            continue
        if raw == "0":
            return None
        if raw.isdigit():
            num = int(raw)
            if 1 <= num <= max_valor:
                return num
        logger.warning("Opção inválida '%s'. Digite um número entre 1 e %d (ou 0 para cancelar).", raw, max_valor)


def _formatar_linha_episodio(ep: EpisodeInfo) -> str:
    detalhes_extra: list[str] = []
    if ep.tamanho_bytes is not None:
        detalhes_extra.append(format_bytes(ep.tamanho_bytes))
    if ep.codec_video:
        detalhes_extra.append(ep.codec_video)
    if ep.crf is not None:
        detalhes_extra.append(f"CRF {ep.crf:g}")
    if ep.vmaf is not None:
        detalhes_extra.append(f"VMAF {ep.vmaf:.1f}")
    if ep.ganho_percent is not None:
        detalhes_extra.append(f"-{ep.ganho_percent:.1f}%")
    sufixo = f" ({' | '.join(detalhes_extra)})" if detalhes_extra else ""
    return f"  [{ep.indice}] {ep.caminho_relativo}{sufixo}"


def _selecionar_anime(
    animes: list[RemoteAnime],
    pasta_remota_label: str,
    filtro_anime: str | None,
    input_fn: Callable[[str], str],
    logger: logging.Logger,
) -> RemoteAnime | None:
    if filtro_anime is not None:
        alvo = filtro_anime.strip()
        if alvo.isdigit():
            idx = int(alvo)
            if 1 <= idx <= len(animes):
                return animes[idx - 1]
        alvo_norm = alvo.removesuffix(".tar.gpg").lower()
        for anime in animes:
            if anime.nome_base.lower() == alvo_norm:
                return anime
        # Tenta correspondência parcial única caso não haja exata.
        parciais = [a for a in animes if alvo_norm in a.nome_base.lower()]
        if len(parciais) == 1:
            return parciais[0]
        if len(parciais) > 1:
            nomes = ", ".join(a.nome_base for a in parciais)
            raise ValueError(f"Mais de um anime corresponde a '{filtro_anime}': {nomes}")
        raise ValueError(f"Anime '{filtro_anime}' não encontrado em '{pasta_remota_label}'.")

    logger.info("Animes reencodados disponíveis em '%s' (%d):", pasta_remota_label, len(animes))
    for idx, anime in enumerate(animes, start=1):
        meta_tag = "" if anime.meta_file_id else " [sem .meta.json]"
        logger.info("  [%d] %s (%s)%s", idx, anime.nome_base, format_bytes(anime.size_bytes), meta_tag)
    logger.info("  [0] Cancelar / sair\n")

    escolha = _prompt_escolha_numero(
        "Escolha o número do anime que deseja baixar: ",
        len(animes),
        input_fn,
        logger,
    )
    if escolha is None:
        return None
    return animes[escolha - 1]


def _resolver_episodio_por_argumento(
    arg_ep: str,
    detalhes: AnimeDetails,
) -> tuple[str, int | None, bool]:
    """Resolve --episodio para (caminho_alvo, tamanho_esperado, match_substring)."""
    valor = arg_ep.strip()
    if detalhes.episodios:
        if valor.isdigit():
            idx = int(valor)
            if 1 <= idx <= len(detalhes.episodios):
                ep = detalhes.episodios[idx - 1]
                return ep.caminho_relativo, ep.tamanho_bytes, False
            raise ValueError(
                f"Número de episódio inválido ({idx}). Disponíveis: 1 a {len(detalhes.episodios)}."
            )

        val_low = valor.replace("\\", "/").lstrip("./").lower()
        for ep in detalhes.episodios:
            if ep.caminho_relativo.lower() == val_low or Path(ep.caminho_relativo).name.lower() == val_low:
                return ep.caminho_relativo, ep.tamanho_bytes, False

        parciais = [ep for ep in detalhes.episodios if val_low in ep.caminho_relativo.lower()]
        if len(parciais) == 1:
            ep = parciais[0]
            return ep.caminho_relativo, ep.tamanho_bytes, False
        if len(parciais) > 1:
            nomes = ", ".join(ep.caminho_relativo for ep in parciais[:5])
            raise ValueError(f"Mais de um episódio corresponde a '{arg_ep}': {nomes}")
        raise ValueError(f"Episódio '{arg_ep}' não encontrado em '{detalhes.anime.nome_base}'.")

    # Sem .meta.json: permite busca por nome ou trecho diretamente no stream tar.
    return valor, None, True


def _selecionar_modo_e_episodio(
    detalhes: AnimeDetails,
    *,
    flag_todos: bool,
    flag_episodio: str | None,
    input_fn: Callable[[str], str],
    logger: logging.Logger,
) -> tuple[str, str | None, int | None, bool] | None:
    """Retorna (modo, episodio_alvo, tamanho_esperado, match_substring) ou None se cancelado."""
    if flag_todos:
        return "todos", None, None, False

    if flag_episodio is not None:
        ep_alvo, ep_tam, use_sub = _resolver_episodio_por_argumento(flag_episodio, detalhes)
        return "episodio", ep_alvo, ep_tam, use_sub

    info_parts = [format_bytes(detalhes.anime.size_bytes)]
    if detalhes.episodios:
        info_parts.append(f"{len(detalhes.episodios)} episódio(s)")
    if detalhes.ganho_tar_percent is not None:
        info_parts.append(f"economia: {detalhes.ganho_tar_percent:.1f}%")

    logger.info("\nAnime selecionado: %s (%s)", detalhes.anime.nome_base, " | ".join(info_parts))
    logger.info("  [1] Baixar TODOS os episódios (e arquivos auxiliares)")
    logger.info("  [2] Baixar SOMENTE UM episódio")
    logger.info("  [0] Cancelar / sair\n")

    escolha_modo = _prompt_escolha_numero("Escolha uma opção: ", 2, input_fn, logger)
    if escolha_modo is None:
        return None
    if escolha_modo == 1:
        return "todos", None, None, False

    if detalhes.episodios:
        logger.info("\nEpisódios disponíveis em '%s':", detalhes.anime.nome_base)
        for ep in detalhes.episodios:
            logger.info(_formatar_linha_episodio(ep))
        logger.info("  [0] Cancelar / sair\n")

        escolha_ep = _prompt_escolha_numero(
            "Escolha o número do episódio que deseja baixar: ",
            len(detalhes.episodios),
            input_fn,
            logger,
        )
        if escolha_ep is None:
            return None
        ep = detalhes.episodios[escolha_ep - 1]
        return "episodio", ep.caminho_relativo, ep.tamanho_bytes, False

    logger.warning(
        "\nArquivo '%s.meta.json' não encontrado no Drive (lista prévia de episódios indisponível).",
        detalhes.anime.nome_base,
    )
    try:
        termo = input_fn("Digite o nome ou trecho do episódio desejado (vazio para cancelar): ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not termo:
        return None
    return "episodio", termo, None, True


def _imprimir_resumo(result: DownloadResult, logger: logging.Logger) -> None:
    logger.info("\n" + "=" * 60)
    logger.info("RESUMO DO DOWNLOAD")
    logger.info("  Anime             : %s", result.anime.nome_base)
    logger.info(
        "  Modo              : %s",
        f"Somente 1 episódio ({result.episodio_alvo})" if result.modo == "episodio" else "Todos os episódios",
    )
    logger.info("  Pasta de destino  : %s", result.pasta_destino)
    logger.info("  Arquivos extraídos: %d", len(result.arquivos_extraidos))
    if result.arquivos_pulados:
        logger.info("  Arquivos pulados  : %d (já existiam localmente)", len(result.arquivos_pulados))
    if result.bytes_totais_tar > 0:
        pct = (result.bytes_baixados / result.bytes_totais_tar) * 100.0
        logger.info(
            "  Tráfego baixado   : %s / %s (%.1f%%)",
            format_bytes(result.bytes_baixados),
            format_bytes(result.bytes_totais_tar),
            pct,
        )
    else:
        logger.info("  Tráfego baixado   : %s", format_bytes(result.bytes_baixados))
    if result.bytes_baixados == 0 and result.arquivos_pulados:
        integridade_txt = "OK (arquivo local já existente com tamanho esperado)"
    elif result.interrompido_antecipadamente:
        integridade_txt = "OK (tamanho do episódio validado; parada antecipada)"
    else:
        integridade_txt = "OK (GPG + tamanho + checksum validados)"
    logger.info("  Integridade       : %s", integridade_txt)
    logger.info("=" * 60)


def run_cli(
    argv: list[str] | None = None,
    *,
    client_factory=None,
    input_fn: Callable[[str], str] = input,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logger = _setup_clean_logger(verbose=args.verbose)

    try:
        drive_config = load_drive_config(env_file=args.env, state_dir=args.state_dir)
        client = client_factory(drive_config) if client_factory else GoogleDriveClient(drive_config)
    except (EnvError, Exception) as exc:
        logger.error("Não foi possível conectar ao Google Drive: %s", exc)
        return 1

    if args.pasta_remota:
        pasta_remota = [p.strip() for p in args.pasta_remota.split("/") if p.strip()]
    else:
        pasta_remota = [drive_config.root_folder_name, drive_config.reencoded_subfolder_name]
    pasta_remota_label = "/".join(pasta_remota)

    try:
        folder_id, animes = listar_animes_reencodados(client, pasta_remota)
    except Exception as exc:
        logger.error("Erro ao consultar '%s' no Google Drive: %s", pasta_remota_label, exc)
        return 1

    if folder_id is None:
        logger.warning("Pasta '%s' não encontrada no Google Drive.", pasta_remota_label)
        return 0

    if not animes:
        logger.info("Nenhum anime reencodado (.tar.gpg) encontrado em '%s'.", pasta_remota_label)
        return 0

    if args.listar:
        logger.info("Animes reencodados em '%s' (%d):", pasta_remota_label, len(animes))
        for idx, anime in enumerate(animes, start=1):
            logger.info("  [%d] %s (%s)", idx, anime.nome_base, format_bytes(anime.size_bytes))
        return 0

    try:
        anime_escolhido = _selecionar_anime(
            animes,
            pasta_remota_label,
            args.anime,
            input_fn,
            logger,
        )
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    if anime_escolhido is None:
        logger.info("Operação cancelada pelo usuário.")
        return 0

    detalhes = carregar_detalhes_anime(client, anime_escolhido, logger=logger)

    try:
        selecao = _selecionar_modo_e_episodio(
            detalhes,
            flag_todos=args.todos,
            flag_episodio=args.episodio,
            input_fn=input_fn,
            logger=logger,
        )
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    if selecao is None:
        logger.info("Operação cancelada pelo usuário.")
        return 0

    modo, episodio_alvo, ep_tamanho_esperado, match_substring = selecao

    try:
        passphrase = get_passphrase(env_var=args.env_var, env_file=args.env)
    except EnvError as exc:
        logger.error("Erro de credencial GPG: %s", exc)
        return 1

    logger.info(
        "\nIniciando download em streaming de '%s' para '%s'...",
        anime_escolhido.nome_base,
        args.destino / anime_escolhido.nome_base,
    )

    try:
        resultado = baixar_e_extrair_streaming(
            client=client,
            detalhes=detalhes,
            dir_destino=args.destino,
            passphrase=passphrase,
            episodio_alvo=episodio_alvo if modo == "episodio" else None,
            episodio_tamanho_esperado=ep_tamanho_esperado,
            match_substring=match_substring,
            force=args.force,
            logger=logger,
        )
    except Exception as exc:
        logger.error("Falha durante o download/extração: %s", exc)
        return 1

    _imprimir_resumo(resultado, logger)
    return 0


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
