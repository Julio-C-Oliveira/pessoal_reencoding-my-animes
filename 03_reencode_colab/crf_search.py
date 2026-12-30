"""Motor nativo de busca binária de CRF por piso harmônico de VMAF (ffmpeg + libsvtav1 + libvmaf)."""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from media_probe import MediaInfo, estimate_stream_bytes, probe_media

DEFAULT_SAMPLE_PERCENT = 15.0
DEFAULT_SAMPLE_DURATION_SEC = 12.0
DEFAULT_MIN_SAMPLES = 4
DEFAULT_MAX_SAMPLES = 36
DEFAULT_FULL_VIDEO_MAX_SEC = 60.0
DEFAULT_MIN_CRF = 14
DEFAULT_MAX_CRF = 35
DEFAULT_MIN_VMAF_P5 = 92.0
DEFAULT_VMAF_MODEL_HD = "vmaf_v0.6.1"
DEFAULT_VMAF_MODEL_4K = "vmaf_4k_v0.6.1"


class CrfSearchConfig(Protocol):
    preset: int
    pix_fmt: str
    min_vmaf: float
    min_vmaf_p5: float
    max_encoded_percent: float
    min_crf: int
    max_crf: int
    svt_params: str | None
    sample_percent: float
    sample_duration_sec: float
    min_samples: int
    max_samples: int
    vmaf_model: str | None


@dataclass(frozen=True)
class SampleWindow:
    index: int
    start_sec: float
    duration_sec: float | None  # None = vídeo inteiro


@dataclass(frozen=True)
class SampleReference:
    index: int
    start_sec: float
    duration_sec: float | None
    path: Path
    ref_bytes: int
    usou_fallback_lossless: bool = False


@dataclass(frozen=True)
class SampleEvalResult:
    index: int
    ref_bytes: int
    enc_bytes: int
    harmonic_mean: float
    mean: float
    min_score: float
    frame_scores: list[float]
    p5: float | None = None


@dataclass(frozen=True)
class CrfSearchResult:
    sucesso: bool
    crf: int | None = None
    vmaf: float | None = None  # Piso harmônico (pior amostra), compatível com vmaf_estimado
    vmaf_pior_amostra_harmonico: float | None = None
    vmaf_pior_amostra_p5: float | None = None
    vmaf_medio: float | None = None
    vmaf_p5: float | None = None
    amostras_avaliadas: int | None = None
    predicted_percent: float | None = None
    motivo_falha: str | None = None
    raw_output: str = ""


def selecionar_modelo_vmaf(height: int | None, model_override: str | None = None) -> str:
    """Escolhe vmaf_v0.6.1 (<=1440p) ou vmaf_4k_v0.6.1 (>1440p), salvo override explícito."""
    if model_override is not None and model_override.strip():
        return model_override.strip()
    if height is not None and height > 1440:
        return DEFAULT_VMAF_MODEL_4K
    return DEFAULT_VMAF_MODEL_HD


def planejar_amostras(
    duration_sec: float | None,
    *,
    sample_percent: float = DEFAULT_SAMPLE_PERCENT,
    sample_duration_sec: float = DEFAULT_SAMPLE_DURATION_SEC,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    max_samples: int = DEFAULT_MAX_SAMPLES,
    full_video_max_sec: float = DEFAULT_FULL_VIDEO_MAX_SEC,
) -> list[SampleWindow]:
    """Calcula janelas proporcionais (ex.: 15%, 12s, min 4 / max 36) sem sobreposição."""
    if duration_sec is None or duration_sec <= 0:
        return [SampleWindow(index=0, start_sec=0.0, duration_sec=None)]

    if duration_sec <= full_video_max_sec or duration_sec <= sample_duration_sec * 1.5:
        return [SampleWindow(index=0, start_sec=0.0, duration_sec=None)]

    alvo_seg = duration_sec * (max(1.0, sample_percent) / 100.0)
    n = int(round(alvo_seg / sample_duration_sec))
    n = max(min_samples, min(max_samples, n))

    # Garante que as amostras nunca se sobreponham dentro da duração real do vídeo.
    max_sem_sobreposicao = max(1, int(duration_sec // sample_duration_sec))
    n = min(n, max_sem_sobreposicao)

    if n <= 1:
        start = max(0.0, (duration_sec - sample_duration_sec) / 2.0)
        return [SampleWindow(index=0, start_sec=round(start, 3), duration_sec=sample_duration_sec)]

    # Distribui uniformemente com margem nas pontas (evita 0s exato e créditos finais pretos).
    gap = max(0.0, (duration_sec - n * sample_duration_sec) / (n + 1))
    windows: list[SampleWindow] = []
    for i in range(n):
        start = gap * (i + 1) + i * sample_duration_sec
        windows.append(
            SampleWindow(
                index=i,
                start_sec=round(start, 3),
                duration_sec=sample_duration_sec,
            )
        )
    return windows


def calcular_percentil(valores: list[float], percentil: float) -> float:
    """Calcula percentil com interpolação linear (ex.: percentil=5.0 -> P5)."""
    if not valores:
        raise ValueError("Lista de valores vazia para cálculo de percentil.")
    ordenados = sorted(valores)
    if len(ordenados) == 1:
        return ordenados[0]
    p = max(0.0, min(100.0, percentil)) / 100.0
    k = (len(ordenados) - 1) * p
    low = math.floor(k)
    high = math.ceil(k)
    if low == high:
        return ordenados[low]
    frac = k - low
    return ordenados[low] + (ordenados[high] - ordenados[low]) * frac


def _calcular_media_harmonica(valores: list[float]) -> float:
    if not valores:
        raise ValueError("Lista de valores vazia para cálculo de média harmônica.")
    # Segue o padrão seguro para valores próximos ou iguais a zero.
    soma_inv = sum(1.0 / max(v, 1e-6) for v in valores)
    return len(valores) / soma_inv


def parse_libvmaf_json(json_path: Path) -> tuple[float, float, float, list[float]]:
    """Lê JSON do libvmaf e retorna (harmonic_mean, mean, min_score, frame_scores)."""
    raw_text = json_path.read_text(encoding="utf-8")
    data = json.loads(raw_text)

    frame_scores: list[float] = []
    for frame in data.get("frames") or []:
        metrics = frame.get("metrics") if isinstance(frame, dict) else None
        if isinstance(metrics, dict) and metrics.get("vmaf") is not None:
            frame_scores.append(float(metrics["vmaf"]))

    pooled_vmaf = (data.get("pooled_metrics") or {}).get("vmaf") or {}
    if not isinstance(pooled_vmaf, dict):
        pooled_vmaf = {}

    if not frame_scores and "harmonic_mean" not in pooled_vmaf and "mean" not in pooled_vmaf:
        raise RuntimeError(f"JSON do libvmaf sem métricas válidas em '{json_path}'.")

    mean_val = (
        float(pooled_vmaf["mean"])
        if isinstance(pooled_vmaf.get("mean"), (int, float))
        else (sum(frame_scores) / len(frame_scores))
    )
    harmonic_val = (
        float(pooled_vmaf["harmonic_mean"])
        if isinstance(pooled_vmaf.get("harmonic_mean"), (int, float))
        else (_calcular_media_harmonica(frame_scores) if frame_scores else mean_val)
    )
    min_val = (
        float(pooled_vmaf["min"])
        if isinstance(pooled_vmaf.get("min"), (int, float))
        else (min(frame_scores) if frame_scores else harmonic_val)
    )

    if not frame_scores:
        frame_scores = [mean_val]

    return harmonic_val, mean_val, min_val, frame_scores


def _escape_ffmpeg_filter_path(path: Path | str) -> str:
    """Escapa caracteres especiais de caminho para uso no filtergraph -lavfi do ffmpeg."""
    text = path.as_posix() if isinstance(path, Path) else str(path)
    text = text.replace("\\", "\\\\")
    text = text.replace(":", "\\:")
    text = text.replace("'", "\\'")
    text = text.replace(",", "\\,")
    text = text.replace(";", "\\;")
    text = text.replace("[", "\\[")
    text = text.replace("]", "\\]")
    return text


def _estimar_bytes_video_amostra(
    orig_info: MediaInfo,
    window: SampleWindow,
) -> int:
    """Estima o tamanho original em bytes do trecho de vídeo (usado só em fallback lossless)."""
    dur_total = orig_info.duration_sec or 0.0
    dur_amostra = window.duration_sec if window.duration_sec is not None else dur_total

    pv = orig_info.primary_video
    if pv is not None and pv.bit_rate and dur_amostra > 0:
        est = estimate_stream_bytes(pv.bit_rate, dur_amostra)
        if est and est > 0:
            return est

    # Desconta o tamanho estimado do áudio para aproximar o stream de vídeo original.
    audio_bytes = 0
    for audio in orig_info.audio_streams:
        est_a = estimate_stream_bytes(audio.bit_rate, dur_total)
        if est_a:
            audio_bytes += est_a
    video_total_est = max(int(orig_info.file_size_bytes * 0.2), orig_info.file_size_bytes - audio_bytes)

    if dur_total > 0 and dur_amostra > 0:
        proporcao = min(1.0, dur_amostra / dur_total)
        return max(1, int(video_total_est * proporcao))
    return max(1, video_total_est)


def extrair_amostras_referencia(
    input_path: Path,
    windows: list[SampleWindow],
    ref_dir: Path,
    orig_info: MediaInfo,
    *,
    logger: logging.Logger | None = None,
) -> list[SampleReference]:
    """Extrai os trechos de vídeo original uma única vez via stream copy (com fallback lossless)."""
    log = logger or logging.getLogger("reencoding_animes.crf_search")
    ref_dir.mkdir(parents=True, exist_ok=True)
    refs: list[SampleReference] = []

    for win in windows:
        ref_path = ref_dir / f"ref_{win.index:02d}.mkv"
        cmd_copy = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if win.duration_sec is not None:
            cmd_copy.extend(["-ss", f"{win.start_sec:.3f}"])
        cmd_copy.extend(["-i", str(input_path)])
        if win.duration_sec is not None:
            cmd_copy.extend(["-t", f"{win.duration_sec:.3f}"])
        cmd_copy.extend(
            [
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-c:v",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                str(ref_path),
            ]
        )

        proc = subprocess.run(cmd_copy, capture_output=True, text=True, check=False)
        if proc.returncode == 0 and ref_path.is_file() and ref_path.stat().st_size >= 1024:
            refs.append(
                SampleReference(
                    index=win.index,
                    start_sec=win.start_sec,
                    duration_sec=win.duration_sec,
                    path=ref_path,
                    ref_bytes=ref_path.stat().st_size,
                    usou_fallback_lossless=False,
                )
            )
            continue

        # Fallback lossless para contêineres/codecs exóticos onde stream copy não produz recorte válido.
        log.debug(
            "Stream copy falhou ou ficou vazio na amostra #%d; usando fallback lossless ffv1.",
            win.index + 1,
        )
        ref_path.unlink(missing_ok=True)
        cmd_ffv1 = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if win.duration_sec is not None:
            cmd_ffv1.extend(["-ss", f"{win.start_sec:.3f}"])
        cmd_ffv1.extend(["-i", str(input_path)])
        if win.duration_sec is not None:
            cmd_ffv1.extend(["-t", f"{win.duration_sec:.3f}"])
        cmd_ffv1.extend(
            [
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-c:v",
                "ffv1",
                "-level",
                "3",
                "-g",
                "1",
                str(ref_path),
            ]
        )
        proc_fb = subprocess.run(cmd_ffv1, capture_output=True, text=True, check=False)
        if proc_fb.returncode != 0 or not ref_path.is_file() or ref_path.stat().st_size == 0:
            err = (proc_fb.stderr or proc.stderr or "").strip() or "sem detalhes"
            raise RuntimeError(f"Falha ao extrair amostra de referência #{win.index + 1}: {err}")

        refs.append(
            SampleReference(
                index=win.index,
                start_sec=win.start_sec,
                duration_sec=win.duration_sec,
                path=ref_path,
                ref_bytes=_estimar_bytes_video_amostra(orig_info, win),
                usou_fallback_lossless=True,
            )
        )

    return refs


def build_sample_encode_command(
    ref_path: Path,
    enc_path: Path,
    crf: int,
    config: CrfSearchConfig,
) -> list[str]:
    """Monta comando ffmpeg de teste para uma amostra com paridade exata ao encode final."""
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(ref_path),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-fps_mode",
        "passthrough",
        "-c:v",
        "libsvtav1",
        "-preset",
        str(config.preset),
        "-crf",
        str(crf),
        "-pix_fmt",
        config.pix_fmt,
    ]
    if config.svt_params:
        cmd.extend(["-svtav1-params", config.svt_params])
    cmd.append(str(enc_path))
    return cmd


def build_libvmaf_command(
    enc_path: Path,
    ref_path: Path,
    json_path: Path | str,
    *,
    model_version: str,
    n_threads: int,
) -> list[str]:
    """Monta comando ffmpeg + libvmaf sincronizando estritamente por índice de frame N.

    Evita que diferenças de 1ms no arredondamento de PTS do Matroska (ou VFR/Open-GOP)
    façam o framesync do libvmaf comparar o frame N com o frame N-1.
    """
    escaped_json = _escape_ffmpeg_filter_path(json_path)
    filtergraph = (
        "[0:v]settb=1/1000,setpts=N*40[dist];"
        "[1:v]settb=1/1000,setpts=N*40[ref];"
        f"[dist][ref]libvmaf=model=version={model_version}:pool=harmonic_mean:"
        f"n_threads={max(1, n_threads)}:shortest=1:log_fmt=json:log_path={escaped_json}"
    )
    return [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(enc_path),
        "-i",
        str(ref_path),
        "-lavfi",
        filtergraph,
        "-f",
        "null",
        "-",
    ]


def avaliar_amostra_ffmpeg(
    ref: SampleReference,
    crf: int,
    config: CrfSearchConfig,
    iter_dir: Path,
    *,
    model_version: str,
    n_threads: int,
) -> SampleEvalResult:
    """Encoda uma amostra com libsvtav1 no CRF dado e mede VMAF harmônico via libvmaf JSON."""
    iter_dir.mkdir(parents=True, exist_ok=True)
    enc_path = (iter_dir / f"enc_{ref.index:02d}_crf{crf}.mkv").resolve()
    ref_abs = ref.path.resolve()
    json_name = f"vmaf_{ref.index:02d}_crf{crf}.json"
    json_path = iter_dir / json_name

    env = os.environ.copy()
    env.setdefault("SVT_LOG", "1")

    try:
        enc_cmd = build_sample_encode_command(ref_abs, enc_path, crf, config)
        proc_enc = subprocess.run(enc_cmd, capture_output=True, text=True, check=False, env=env)
        if proc_enc.returncode != 0 or not enc_path.is_file() or enc_path.stat().st_size == 0:
            err = (proc_enc.stderr or "").strip() or "sem detalhes"
            raise RuntimeError(f"ffmpeg (libsvtav1) falhou na amostra #{ref.index + 1} (CRF {crf}): {err}")

        enc_bytes = enc_path.stat().st_size

        # Passa apenas o nome simples do JSON com cwd=iter_dir para evitar qualquer conflito
        # de parser do AVFilterGraph com colchetes/espaços/aspas no caminho do anime.
        vmaf_cmd = build_libvmaf_command(
            enc_path,
            ref_abs,
            json_name,
            model_version=model_version,
            n_threads=n_threads,
        )
        proc_vmaf = subprocess.run(
            vmaf_cmd,
            capture_output=True,
            text=True,
            check=False,
            cwd=str(iter_dir),
        )
        if proc_vmaf.returncode != 0 or not json_path.is_file():
            err = (proc_vmaf.stderr or "").strip() or "sem detalhes"
            raise RuntimeError(f"ffmpeg (libvmaf) falhou na amostra #{ref.index + 1} (CRF {crf}): {err}")

        harmonic_mean, mean_score, min_score, frame_scores = parse_libvmaf_json(json_path)
        sample_p5 = calcular_percentil(frame_scores, 5.0)
        return SampleEvalResult(
            index=ref.index,
            ref_bytes=ref.ref_bytes,
            enc_bytes=enc_bytes,
            harmonic_mean=harmonic_mean,
            mean=mean_score,
            min_score=min_score,
            frame_scores=frame_scores,
            p5=sample_p5,
        )
    finally:
        enc_path.unlink(missing_ok=True)
        json_path.unlink(missing_ok=True)


def _obter_p5_amostra(eval_res: SampleEvalResult) -> float:
    if eval_res.p5 is not None:
        return eval_res.p5
    return calcular_percentil(eval_res.frame_scores, 5.0)


def run_native_crf_search(
    input_path: Path,
    config: CrfSearchConfig,
    temp_dir: Path,
    *,
    orig_info: MediaInfo | None = None,
    logger: logging.Logger | None = None,
    sample_extractor: Callable[..., list[SampleReference]] = extrair_amostras_referencia,
    sample_evaluator: Callable[..., SampleEvalResult] = avaliar_amostra_ffmpeg,
) -> CrfSearchResult:
    """Executa busca binária de CRF exigindo piso harmônico e piso P5 em TODAS as amostras."""
    log = logger or logging.getLogger("reencoding_animes.crf_search")
    info = orig_info if orig_info is not None else probe_media(input_path)
    pv = info.primary_video
    height = pv.height if pv is not None else None
    model_version = selecionar_modelo_vmaf(height, config.vmaf_model)
    n_threads = os.cpu_count() or 1
    min_vmaf_p5 = float(getattr(config, "min_vmaf_p5", 0.0) or 0.0)

    min_crf = int(config.min_crf)
    max_crf = int(config.max_crf)
    if min_crf > max_crf:
        return CrfSearchResult(
            sucesso=False,
            motivo_falha=f"Faixa de CRF inválida: min_crf ({min_crf}) > max_crf ({max_crf}).",
        )

    windows = planejar_amostras(
        info.duration_sec,
        sample_percent=config.sample_percent,
        sample_duration_sec=config.sample_duration_sec,
        min_samples=config.min_samples,
        max_samples=config.max_samples,
    )

    if len(windows) == 1 and windows[0].duration_sec is None:
        cobertura_txt = "vídeo inteiro (100%)"
    elif info.duration_sec and info.duration_sec > 0:
        total_amostrado = sum(w.duration_sec or 0.0 for w in windows)
        pct_real = (total_amostrado / info.duration_sec) * 100.0
        cobertura_txt = (
            f"{len(windows)} amostra(s) x {config.sample_duration_sec:g}s "
            f"= {total_amostrado:.0f}s ({pct_real:.1f}% do vídeo)"
        )
    else:
        cobertura_txt = f"{len(windows)} amostra(s)"

    p5_plan_txt = f" | piso P5 >= {min_vmaf_p5:g}" if min_vmaf_p5 > 0 else ""
    log.info(
        "    [crf-search] Plano: %s | CRF %d..%d | piso harmônico >= %g%s (%s)",
        cobertura_txt,
        min_crf,
        max_crf,
        config.min_vmaf,
        p5_plan_txt,
        model_version,
    )

    search_dir = temp_dir / "native_crf_search"
    ref_dir = search_dir / "refs"
    iter_dir = search_dir / "iter"
    search_dir.mkdir(parents=True, exist_ok=True)

    try:
        refs = sample_extractor(input_path, windows, ref_dir, info, logger=log)
        if not refs:
            return CrfSearchResult(
                sucesso=False,
                motivo_falha="Nenhuma amostra de referência pôde ser extraída para análise VMAF.",
            )

        total_ref_bytes = sum(r.ref_bytes for r in refs)
        if total_ref_bytes <= 0:
            return CrfSearchResult(
                sucesso=False,
                motivo_falha="Tamanho de referência das amostras é inválido (0 bytes).",
            )

        # Histórico da menor margem por amostra (menor margem contra harmônico ou P5 -> testada primeiro).
        sample_margin: dict[int, float] = {r.index: float("inf") for r in refs}
        refs_by_idx = {r.index: r for r in refs}

        lo = min_crf
        hi = max_crf
        best_ok: CrfSearchResult | None = None
        melhor_falha_tamanho: tuple[int, float, float, float] | None = None  # (crf, pct, pior_harm, pior_p5)
        melhor_falha_vmaf: tuple[int, float, float, float] | None = None  # (crf, margem, harm, p5)
        historico_logs: list[str] = []

        while lo <= hi:
            mid = (lo + hi) // 2
            ordem = sorted(refs_by_idx.keys(), key=lambda idx: (sample_margin[idx], idx))

            resultados_mid: list[SampleEvalResult] = []
            falhou_qualidade: tuple[SampleEvalResult, float, float] | None = None

            for pos, sample_idx in enumerate(ordem, start=1):
                ref_sample = refs_by_idx[sample_idx]
                eval_res = sample_evaluator(
                    ref_sample,
                    mid,
                    config,
                    iter_dir,
                    model_version=model_version,
                    n_threads=n_threads,
                )
                sample_p5 = _obter_p5_amostra(eval_res)
                margem_harm = eval_res.harmonic_mean - config.min_vmaf
                margem = min(margem_harm, sample_p5 - min_vmaf_p5) if min_vmaf_p5 > 0 else margem_harm
                sample_margin[sample_idx] = min(sample_margin[sample_idx], margem)
                resultados_mid.append(eval_res)

                falhou_harm = eval_res.harmonic_mean < config.min_vmaf
                falhou_p5 = min_vmaf_p5 > 0 and sample_p5 < min_vmaf_p5
                if falhou_harm or falhou_p5:
                    falhou_qualidade = (eval_res, sample_p5, margem)
                    detalhes_falha: list[str] = []
                    if falhou_harm:
                        detalhes_falha.append(f"VMAF harmônico {eval_res.harmonic_mean:.2f} < {config.min_vmaf:g}")
                    else:
                        detalhes_falha.append(f"VMAF harmônico {eval_res.harmonic_mean:.2f}")
                    if falhou_p5:
                        detalhes_falha.append(f"P5 {sample_p5:.2f} < {min_vmaf_p5:g}")
                    elif min_vmaf_p5 > 0:
                        detalhes_falha.append(f"P5 {sample_p5:.2f}")
                    detalhes_falha.append(f"média {eval_res.mean:.2f}")
                    msg = (
                        f"CRF {mid}: amostra #{sample_idx + 1} falhou "
                        f"({' | '.join(detalhes_falha)}) "
                        f"— abortando restante ({pos}/{len(refs)})"
                    )
                    log.info("    [crf-search] %s", msg)
                    historico_logs.append(msg)
                    break

            if falhou_qualidade is not None:
                res_f, p5_f, margem_f = falhou_qualidade
                if melhor_falha_vmaf is None or margem_f > melhor_falha_vmaf[1]:
                    melhor_falha_vmaf = (mid, margem_f, res_f.harmonic_mean, p5_f)
                hi = mid - 1
                continue

            # Todas as amostras atingiram os pisos de qualidade!
            total_enc_bytes = sum(r.enc_bytes for r in resultados_mid)
            predicted_pct = round((total_enc_bytes / total_ref_bytes) * 100.0, 2)
            pior_harmonico = round(min(r.harmonic_mean for r in resultados_mid), 2)
            pior_p5 = round(min(_obter_p5_amostra(r) for r in resultados_mid), 2)
            todos_frames = [score for r in resultados_mid for score in r.frame_scores]
            vmaf_medio = round(sum(todos_frames) / len(todos_frames), 2)
            vmaf_p5 = round(calcular_percentil(todos_frames, 5.0), 2)

            if predicted_pct <= config.max_encoded_percent:
                msg = (
                    f"CRF {mid}: APROVADO | piso harmônico {pior_harmonico:.2f} | "
                    f"pior P5 {pior_p5:.2f} | média {vmaf_medio:.2f} | "
                    f"P5 global {vmaf_p5:.2f} | tamanho estimado {predicted_pct:.1f}%"
                )
                log.info("    [crf-search] %s", msg)
                historico_logs.append(msg)
                best_ok = CrfSearchResult(
                    sucesso=True,
                    crf=mid,
                    vmaf=pior_harmonico,
                    vmaf_pior_amostra_harmonico=pior_harmonico,
                    vmaf_pior_amostra_p5=pior_p5,
                    vmaf_medio=vmaf_medio,
                    vmaf_p5=vmaf_p5,
                    amostras_avaliadas=len(refs),
                    predicted_percent=predicted_pct,
                    raw_output="\n".join(historico_logs),
                )
                # Tenta CRF mais alto (arquivo menor) mantendo os pisos de qualidade.
                lo = mid + 1
            else:
                msg = (
                    f"CRF {mid}: pisos OK (harmônico {pior_harmonico:.2f} | pior P5 {pior_p5:.2f}), "
                    f"mas tamanho estimado {predicted_pct:.1f}% > {config.max_encoded_percent:g}% — tentando comprimir mais"
                )
                log.info("    [crf-search] %s", msg)
                historico_logs.append(msg)
                if melhor_falha_tamanho is None or predicted_pct < melhor_falha_tamanho[1]:
                    melhor_falha_tamanho = (mid, predicted_pct, pior_harmonico, pior_p5)
                # CRF menor geraria arquivo ainda maior; só pode compensar em CRF maior.
                lo = mid + 1

        if best_ok is not None:
            return CrfSearchResult(
                sucesso=True,
                crf=best_ok.crf,
                vmaf=best_ok.vmaf,
                vmaf_pior_amostra_harmonico=best_ok.vmaf_pior_amostra_harmonico,
                vmaf_pior_amostra_p5=best_ok.vmaf_pior_amostra_p5,
                vmaf_medio=best_ok.vmaf_medio,
                vmaf_p5=best_ok.vmaf_p5,
                amostras_avaliadas=best_ok.amostras_avaliadas,
                predicted_percent=best_ok.predicted_percent,
                raw_output="\n".join(historico_logs),
            )

        p5_meta_txt = f" e P5 >= {min_vmaf_p5:g}" if min_vmaf_p5 > 0 else ""
        if melhor_falha_tamanho is not None:
            crf_t, pct_t, vmaf_t, p5_t = melhor_falha_tamanho
            motivo = (
                f"Piso VMAF harmônico >= {config.min_vmaf:g}{p5_meta_txt} excedeu o limite de tamanho "
                f"({config.max_encoded_percent:g}%): melhor caso CRF {crf_t} "
                f"(piso {vmaf_t:.2f}, pior P5 {p5_t:.2f}, estimado {pct_t:.1f}%)."
            )
            return CrfSearchResult(
                sucesso=False,
                vmaf=vmaf_t,
                vmaf_pior_amostra_harmonico=vmaf_t,
                vmaf_pior_amostra_p5=p5_t,
                amostras_avaliadas=len(refs),
                predicted_percent=pct_t,
                motivo_falha=motivo,
                raw_output="\n".join(historico_logs),
            )

        if melhor_falha_vmaf is not None:
            crf_v, _margem_v, vmaf_v, p5_v = melhor_falha_vmaf
            motivo = (
                f"Nenhum CRF em [{min_crf}..{max_crf}] atingiu piso VMAF harmônico >= {config.min_vmaf:g}{p5_meta_txt} "
                f"(melhor tentativa CRF {crf_v}: harmônico {vmaf_v:.2f}, P5 {p5_v:.2f})."
            )
            return CrfSearchResult(
                sucesso=False,
                vmaf=vmaf_v,
                vmaf_pior_amostra_harmonico=vmaf_v,
                vmaf_pior_amostra_p5=p5_v,
                amostras_avaliadas=len(refs),
                motivo_falha=motivo,
                raw_output="\n".join(historico_logs),
            )

        return CrfSearchResult(
            sucesso=False,
            amostras_avaliadas=len(refs),
            motivo_falha=f"Nenhum CRF adequado encontrado na faixa [{min_crf}..{max_crf}].",
            raw_output="\n".join(historico_logs),
        )
    finally:
        shutil.rmtree(search_dir, ignore_errors=True)
