#!/usr/bin/env python3
"""CLI do Módulo 03: Reencode AV1 (ab-av1 + SVT-AV1 10-bit) + Opus para Google Colab / Linux."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
REPO_ROOT = MODULE_DIR.parent

for path_entry in (str(REPO_ROOT), str(MODULE_DIR)):
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)

from encoder import EncodeConfig  # noqa: E402
from reencoder import (  # noqa: E402
    ReencodeBatchSummary,
    coletar_info_sistema,
    executar_reencode_lote,
    format_bytes,
)
from shared.env import DEFAULT_PASSPHRASE_ENV_VAR, EnvError, get_passphrase  # noqa: E402
from shared.logging_utils import setup_logging  # noqa: E402

COLAB_DRIVE_ANIMES = Path("/content/drive/MyDrive/Animes")
COLAB_WORK_DIR = Path("/content/work_reencode")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="03_reencode_colab",
        description=(
            "Lê arquivos .tar.gpg de Animes/original um a um, descriptografa em disco rápido, "
            "decide CRF por episódio via ab-av1 (SVT-AV1 10-bit), converte áudio para Opus "
            "(160k stereo / 256k 5.1+), mantém checkpoint criptografado por episódio e salva "
            "o resultado reempacotado e criptografado em Animes/reencodados."
        ),
    )
    parser.add_argument(
        "--dir-entrada",
        type=Path,
        default=COLAB_DRIVE_ANIMES / "original",
        help="Pasta com os .tar.gpg originais (padrão Colab: /content/drive/MyDrive/Animes/original).",
    )
    parser.add_argument(
        "--dir-saida",
        type=Path,
        default=COLAB_DRIVE_ANIMES / "reencodados",
        help="Pasta de destino dos reencodados (padrão Colab: /content/drive/MyDrive/Animes/reencodados).",
    )
    parser.add_argument(
        "--dir-checkpoint",
        type=Path,
        default=COLAB_DRIVE_ANIMES / ".checkpoint_reencode",
        help="Pasta no Drive para checkpoint criptografado por episódio.",
    )
    parser.add_argument(
        "--dir-trabalho",
        type=Path,
        default=COLAB_WORK_DIR,
        help="Disco local rápido para extração e encode temporário (padrão Colab: /content/work_reencode).",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=COLAB_DRIVE_ANIMES / ".env",
        help="Caminho do arquivo .env com ANIME_CRYPTO_PASSPHRASE (padrão: /content/drive/MyDrive/Animes/.env).",
    )
    parser.add_argument(
        "--env-var",
        default=DEFAULT_PASSPHRASE_ENV_VAR,
        help=f"Nome da variável de ambiente da senha (padrão: {DEFAULT_PASSPHRASE_ENV_VAR}).",
    )
    parser.add_argument(
        "--preset",
        type=int,
        default=4,
        help="Preset do SVT-AV1 (0=mais lento a 13=mais rápido; padrão: 4 ≈ slow).",
    )
    parser.add_argument(
        "--min-vmaf",
        type=float,
        default=95.0,
        help="VMAF mínimo exigido pelo ab-av1 (padrão: 95.0).",
    )
    parser.add_argument(
        "--max-encoded-percent",
        type=float,
        default=95.0,
        help="Tamanho máximo estimado do vídeo em %% do original no ab-av1 (padrão: 95.0).",
    )
    parser.add_argument(
        "--min-crf",
        type=float,
        default=None,
        help="CRF mínimo opcional para o ab-av1.",
    )
    parser.add_argument(
        "--max-crf",
        type=float,
        default=None,
        help="CRF máximo opcional para o ab-av1.",
    )
    parser.add_argument(
        "--svt-params",
        default=None,
        help="Parâmetros extras do SVT-AV1 separados por ':' (ex.: tune=0:film-grain=8).",
    )
    parser.add_argument(
        "--audio-bitrate-stereo",
        type=int,
        default=160,
        help="Bitrate Opus em kbps para faixas mono/stereo <= 2 canais (padrão: 160).",
    )
    parser.add_argument(
        "--audio-bitrate-surround",
        type=int,
        default=256,
        help="Bitrate Opus em kbps para faixas 5.1+ > 2 canais (padrão: 256).",
    )
    parser.add_argument(
        "--min-ganho-percent",
        type=float,
        default=1.0,
        help="Ganho mínimo percentual do .tar inteiro para gravar em reencodados (padrão: 1.0%%).",
    )
    parser.add_argument(
        "--apenas",
        action="append",
        default=None,
        help="Filtra para processar apenas o(s) nome(s) de .tar informado(s) (pode repetir a flag).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Reprocessa animes que já estejam em reencodados ou marcados como nao_compensou.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simula a fila sem descriptografar, reencodar ou gravar arquivos.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Exibe logs detalhados (DEBUG).",
    )
    return parser


def _imprimir_resumo(summary: ReencodeBatchSummary, dry_run: bool, logger) -> None:
    logger.info("=" * 60)
    logger.info("RESUMO DO REENCODE%s", " (DRY-RUN)" if dry_run else "")
    logger.info("  Tars encontrados : %d", len(summary.resultados))
    if dry_run:
        logger.info("  Simulados        : %d", len(summary.simulados))
    else:
        logger.info("  Reencodados OK   : %d", len(summary.reencodados))
        logger.info("  Não compensaram  : %d", len(summary.nao_compensaram))
    logger.info("  Pulados          : %d", len(summary.pulados))
    logger.info("  Falhas           : %d", len(summary.erros))

    if summary.reencodados:
        orig = sum(r.tar_original_bytes for r in summary.reencodados)
        final = sum(r.tar_reencodado_bytes or 0 for r in summary.reencodados)
        ganho = orig - final
        pct = (ganho / orig * 100.0) if orig > 0 else 0.0
        logger.info(
            "  Economia na execução: %s (%.2f%%) [%s -> %s]",
            format_bytes(ganho),
            pct,
            format_bytes(orig),
            format_bytes(final),
        )

    if summary.nao_compensaram:
        logger.warning("  --- AVISOS DE .tar QUE NÃO COMPENSARAM ---")
        for item in summary.nao_compensaram:
            logger.warning("  * %s: %s", item.nome_base, item.motivo)

    if summary.relatorio_md is not None:
        logger.info("  Relatório MD     : %s", summary.relatorio_md)
    if summary.relatorio_json is not None:
        logger.info("  Relatório JSON   : %s", summary.relatorio_json)
    logger.info("=" * 60)


def run_cli(
    argv: list[str] | None = None,
    *,
    ab_av1_runner=None,
    ffmpeg_runner=None,
    probe_fn=None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logger = setup_logging(verbose=args.verbose)

    if not (0 <= args.preset <= 13):
        logger.error("Preset SVT-AV1 inválido (%d). Use um inteiro entre 0 e 13.", args.preset)
        return 1

    passphrase: str | None = None
    try:
        passphrase = get_passphrase(env_var=args.env_var, env_file=args.env)
    except EnvError as exc:
        if args.dry_run:
            logger.warning("Aviso (dry-run): %s", exc)
        else:
            logger.error("Erro de credencial: %s", exc)
            return 1

    config = EncodeConfig(
        preset=args.preset,
        min_vmaf=args.min_vmaf,
        max_encoded_percent=args.max_encoded_percent,
        min_crf=args.min_crf,
        max_crf=args.max_crf,
        svt_params=args.svt_params,
        audio_bitrate_stereo_kbps=args.audio_bitrate_stereo,
        audio_bitrate_surround_kbps=args.audio_bitrate_surround,
        min_tar_saving_percent=args.min_ganho_percent,
    )

    sys_info = coletar_info_sistema(args.dir_trabalho, args.dir_saida)
    ram_txt = (
        f"{format_bytes(sys_info['ram_avail_bytes'])} livre / {format_bytes(sys_info['ram_total_bytes'])} total"
        if sys_info["ram_total_bytes"] and sys_info["ram_avail_bytes"]
        else "desconhecida"
    )
    free_work_txt = format_bytes(sys_info["free_work_bytes"]) if sys_info["free_work_bytes"] is not None else "?"
    free_out_txt = format_bytes(sys_info["free_output_bytes"]) if sys_info["free_output_bytes"] is not None else "?"

    logger.info("=" * 60)
    logger.info("AMBIENTE E CONFIGURAÇÃO DO REENCODE")
    logger.info("  CPU              : %s (%d núcleo(s)/vCPU)", sys_info["cpu_model"], sys_info["cpu_count"])
    logger.info("  RAM              : %s", ram_txt)
    if sys_info["gpu"]:
        logger.info("  GPU detectada    : %s (obs.: libsvtav1 usa CPU)", sys_info["gpu"])
    else:
        logger.info("  GPU detectada    : nenhuma (encode via CPU com libsvtav1)")
    logger.info("  Disco trabalho   : %s (livre: %s)", args.dir_trabalho, free_work_txt)
    logger.info("  Saída (Drive)    : %s (livre: %s)", args.dir_saida, free_out_txt)
    logger.info("  Entrada (.tar)   : %s", args.dir_entrada)
    logger.info("  Checkpoint       : %s", args.dir_checkpoint)
    logger.info(
        "  Vídeo            : libsvtav1 10-bit (%s) | preset=%d | VMAF>=%g | max=%g%%",
        config.pix_fmt,
        config.preset,
        config.min_vmaf,
        config.max_encoded_percent,
    )
    logger.info(
        "  Áudio / Container: Opus %dk (<=2ch) / %dk (5.1+) | MKV (legendas/fontes preservadas)",
        config.audio_bitrate_stereo_kbps,
        config.audio_bitrate_surround_kbps,
    )
    logger.info("  Ganho mínimo .tar: %g%%", config.min_tar_saving_percent)
    logger.info("=" * 60)

    kwargs = {}
    if ab_av1_runner is not None:
        kwargs["ab_av1_runner"] = ab_av1_runner
    if ffmpeg_runner is not None:
        kwargs["ffmpeg_runner"] = ffmpeg_runner
    if probe_fn is not None:
        kwargs["probe_fn"] = probe_fn

    try:
        summary = executar_reencode_lote(
            dir_entrada=args.dir_entrada,
            dir_saida=args.dir_saida,
            dir_checkpoint=args.dir_checkpoint,
            dir_trabalho=args.dir_trabalho,
            passphrase=passphrase,
            config=config,
            apenas=args.apenas,
            force=args.force,
            dry_run=args.dry_run,
            logger=logger,
            **kwargs,
        )
    except Exception as exc:
        logger.error("Erro fatal ao iniciar o reencode: %s", exc)
        return 1

    _imprimir_resumo(summary, dry_run=args.dry_run, logger=logger)
    return 1 if summary.teve_erros else 0


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
