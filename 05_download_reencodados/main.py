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
    ComparisonResult,
    DownloadResult,
    EpisodeInfo,
    RemoteAnime,
    baixar_comparacao_episodio,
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
    modo_group.add_argument(
        "--comparar",
        default=None,
        help=(
            "Modo comparação: baixa o episódio ORIGINAL (Animes/original) e o REENCODADO "
            "(Animes/reencodados) lado a lado em <destino>/<Anime>/comparacao/."
        ),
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
        help="Caminho da pasta de reencodados no Google Drive separado por '/' (padrão: <GDRIVE_ROOT_FOLDER_NAME>/reencodados).",
    )
    parser.add_argument(
        "--pasta-original",
        default=None,
        help="Caminho da pasta de originais no Google Drive para comparação (padrão: <GDRIVE_ROOT_FOLDER_NAME>/original).",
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
    if ep.vmaf_pior_amostra is not None and ep.vmaf_medio is not None:
        detalhes_extra.append(f"VMAF min {ep.vmaf_pior_amostra:.1f} / méd {ep.vmaf_medio:.1f}")
    elif ep.vmaf is not None:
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
) -> tuple[str, int | None, EpisodeInfo | None, bool]:
    """Resolve --episodio / --comparar para (caminho_reenc, tamanho_reenc, EpisodeInfo | None, match_substring)."""
    valor = arg_ep.strip()
    if detalhes.episodios:
        if valor.isdigit():
            idx = int(valor)
            if 1 <= idx <= len(detalhes.episodios):
                ep = detalhes.episodios[idx - 1]
                return ep.caminho_relativo, ep.tamanho_bytes, ep, False
            raise ValueError(
                f"Número de episódio inválido ({idx}). Disponíveis: 1 a {len(detalhes.episodios)}."
            )

        val_low = valor.replace("\\", "/").lstrip("./").lower()
        for ep in detalhes.episodios:
            orig_rel = (ep.caminho_relativo_origem or "").lower()
            if (
                ep.caminho_relativo.lower() == val_low
                or Path(ep.caminho_relativo).name.lower() == val_low
                or orig_rel == val_low
                or (orig_rel and Path(orig_rel).name.lower() == val_low)
            ):
                return ep.caminho_relativo, ep.tamanho_bytes, ep, False

        parciais = [
            ep
            for ep in detalhes.episodios
            if val_low in ep.caminho_relativo.lower()
            or val_low in (ep.caminho_relativo_origem or "").lower()
        ]
        if len(parciais) == 1:
            ep = parciais[0]
            return ep.caminho_relativo, ep.tamanho_bytes, ep, False
        if len(parciais) > 1:
            nomes = ", ".join(ep.caminho_relativo for ep in parciais[:5])
            raise ValueError(f"Mais de um episódio corresponde a '{arg_ep}': {nomes}")
        raise ValueError(f"Episódio '{arg_ep}' não encontrado em '{detalhes.anime.nome_base}'.")

    # Sem .meta.json: permite busca por nome ou trecho diretamente no stream tar.
    return valor, None, None, True


def _selecionar_modo_e_episodio(
    detalhes: AnimeDetails,
    *,
    flag_todos: bool,
    flag_episodio: str | None,
    flag_comparar: str | None,
    input_fn: Callable[[str], str],
    logger: logging.Logger,
) -> tuple[str, str | None, int | None, EpisodeInfo | None, bool] | None:
    """Retorna (modo, episodio_alvo, tamanho_esperado, EpisodeInfo | None, match_substring) ou None."""
    if flag_todos:
        return "todos", None, None, None, False

    if flag_episodio is not None:
        ep_alvo, ep_tam, ep_info, use_sub = _resolver_episodio_por_argumento(flag_episodio, detalhes)
        return "episodio", ep_alvo, ep_tam, ep_info, use_sub

    if flag_comparar is not None:
        ep_alvo, ep_tam, ep_info, use_sub = _resolver_episodio_por_argumento(flag_comparar, detalhes)
        return "comparar", ep_alvo, ep_tam, ep_info, use_sub

    info_parts = [format_bytes(detalhes.anime.size_bytes)]
    if detalhes.episodios:
        info_parts.append(f"{len(detalhes.episodios)} episódio(s)")
    if detalhes.ganho_tar_percent is not None:
        info_parts.append(f"economia: {detalhes.ganho_tar_percent:.1f}%")

    logger.info("\nAnime selecionado: %s (%s)", detalhes.anime.nome_base, " | ".join(info_parts))
    logger.info("  [1] Baixar TODOS os episódios (e arquivos auxiliares)")
    logger.info("  [2] Baixar SOMENTE UM episódio (reencodado)")
    logger.info("  [3] Comparar UM episódio (baixar ORIGINAL + REENCODADO)")
    logger.info("  [0] Cancelar / sair\n")

    escolha_modo = _prompt_escolha_numero("Escolha uma opção: ", 3, input_fn, logger)
    if escolha_modo is None:
        return None
    if escolha_modo == 1:
        return "todos", None, None, None, False

    modo_escolhido = "comparar" if escolha_modo == 3 else "episodio"
    acao_txt = "comparar" if modo_escolhido == "comparar" else "baixar"

    if detalhes.episodios:
        logger.info("\nEpisódios disponíveis em '%s':", detalhes.anime.nome_base)
        for ep in detalhes.episodios:
            logger.info(_formatar_linha_episodio(ep))
        logger.info("  [0] Cancelar / sair\n")

        escolha_ep = _prompt_escolha_numero(
            f"Escolha o número do episódio que deseja {acao_txt}: ",
            len(detalhes.episodios),
            input_fn,
            logger,
        )
        if escolha_ep is None:
            return None
        ep = detalhes.episodios[escolha_ep - 1]
        return modo_escolhido, ep.caminho_relativo, ep.tamanho_bytes, ep, False

    logger.warning(
        "\nArquivo '%s.meta.json' não encontrado no Drive (lista prévia de episódios indisponível).",
        detalhes.anime.nome_base,
    )
    try:
        termo = input_fn(f"Digite o nome ou trecho do episódio para {acao_txt} (vazio para cancelar): ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not termo:
        return None
    return modo_escolhido, termo, None, None, True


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


def _imprimir_resumo_comparacao(comp: ComparisonResult, logger: logging.Logger) -> None:
    arq_orig = comp.arquivo_original
    arq_reenc = comp.arquivo_reencodado
    tam_orig = arq_orig.stat().st_size if (arq_orig and arq_orig.is_file()) else 0
    tam_reenc = arq_reenc.stat().st_size if (arq_reenc and arq_reenc.is_file()) else 0
    ganho = tam_orig - tam_reenc
    ganho_pct = (ganho / tam_orig * 100.0) if tam_orig > 0 else 0.0

    logger.info("\n" + "=" * 60)
    logger.info("RESUMO DA COMPARAÇÃO (ORIGINAL vs REENCODADO)")
    logger.info("  Anime             : %s", comp.anime_reencodado.nome_base)
    logger.info("  Pasta             : %s", comp.pasta_comparacao)
    if arq_orig:
        logger.info("  Original          : %s (%s)", arq_orig.name, format_bytes(tam_orig))
    if arq_reenc:
        logger.info("  Reencodado        : %s (%s)", arq_reenc.name, format_bytes(tam_reenc))
    if tam_orig > 0 and tam_reenc > 0:
        logger.info("  Diferença         : %s (%.2f%%)", format_bytes(abs(ganho)), ganho_pct)
    ep = comp.episodio_info
    if ep is not None:
        detalhes_v: list[str] = []
        if ep.codec_video_antes and ep.codec_video:
            detalhes_v.append(f"{ep.codec_video_antes} -> {ep.codec_video}")
        if ep.crf is not None:
            detalhes_v.append(f"CRF {ep.crf:g}")
        if ep.vmaf_pior_amostra is not None and ep.vmaf_medio is not None:
            vmaf_txt = f"VMAF min {ep.vmaf_pior_amostra:.2f} / méd {ep.vmaf_medio:.2f}"
            if ep.vmaf_p5 is not None:
                vmaf_txt += f" / P5 {ep.vmaf_p5:.2f}"
            detalhes_v.append(vmaf_txt)
        elif ep.vmaf is not None:
            detalhes_v.append(f"VMAF {ep.vmaf:.2f}")
        if detalhes_v:
            logger.info("  Vídeo (meta)      : %s", " | ".join(detalhes_v))
    trafego_total = comp.resultado_original.bytes_baixados + comp.resultado_reencodado.bytes_baixados
    logger.info("  Tráfego total     : %s", format_bytes(trafego_total))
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

    if args.pasta_original:
        pasta_original = [p.strip() for p in args.pasta_original.split("/") if p.strip()]
    else:
        pasta_original = [drive_config.root_folder_name, drive_config.subfolder_name]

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
            flag_comparar=args.comparar,
            input_fn=input_fn,
            logger=logger,
        )
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    if selecao is None:
        logger.info("Operação cancelada pelo usuário.")
        return 0

    modo, episodio_alvo, ep_tamanho_esperado, ep_info, match_substring = selecao

    try:
        passphrase = get_passphrase(env_var=args.env_var, env_file=args.env)
    except EnvError as exc:
        logger.error("Erro de credencial GPG: %s", exc)
        return 1

    if modo == "comparar":
        assert episodio_alvo is not None
        ep_orig_alvo = (
            ep_info.caminho_relativo_origem
            if (ep_info is not None and ep_info.caminho_relativo_origem)
            else episodio_alvo
        )
        ep_orig_tam = ep_info.tamanho_original_bytes if ep_info is not None else None
        logger.info(
            "\nIniciando comparação em streaming de '%s' para '%s'...",
            anime_escolhido.nome_base,
            args.destino / anime_escolhido.nome_base / "comparacao",
        )
        try:
            comp = baixar_comparacao_episodio(
                client=client,
                detalhes=detalhes,
                pasta_original=pasta_original,
                dir_destino=args.destino,
                passphrase=passphrase,
                episodio_reencodado=episodio_alvo,
                episodio_original=ep_orig_alvo,
                tamanho_reencodado_esperado=ep_tamanho_esperado,
                tamanho_original_esperado=ep_orig_tam,
                episodio_info=ep_info,
                match_substring=match_substring,
                force=args.force,
                logger=logger,
            )
        except Exception as exc:
            logger.error("Falha durante o download de comparação: %s", exc)
            return 1

        _imprimir_resumo_comparacao(comp, logger)
        return 0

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
