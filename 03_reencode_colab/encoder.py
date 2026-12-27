"""Motor de decisão e reencode por episódio (ab-av1 + SVT-AV1 10-bit + Opus + MKV)."""

from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from media_probe import (
    AudioStreamInfo,
    MediaInfo,
    estimate_stream_bytes,
    is_lossless_audio,
    probe_media,
)


@dataclass(frozen=True)
class EncodeConfig:
    preset: int = 4
    pix_fmt: str = "yuv420p10le"
    min_vmaf: float = 95.0
    max_encoded_percent: float = 95.0
    min_crf: float | None = None
    max_crf: float | None = None
    svt_params: str | None = None
    audio_bitrate_stereo_kbps: int = 160
    audio_bitrate_surround_kbps: int = 256
    min_tar_saving_percent: float = 1.0


@dataclass(frozen=True)
class AbAv1SearchResult:
    sucesso: bool
    crf: float | None = None
    vmaf: float | None = None
    predicted_percent: float | None = None
    motivo_falha: str | None = None
    raw_output: str = ""


@dataclass(frozen=True)
class AudioTrackPlan:
    stream_order: int
    codec_origem: str
    channels: int
    bitrate_origem_kbps: float | None
    acao: str  # "opus" ou "copy"
    bitrate_alvo_kbps: int
    motivo: str
    aviso: str | None = None


@dataclass
class AudioTrackEvaluation:
    faixa: int
    idioma: str | None
    titulo: str | None
    acao: str
    codec_antes: str
    codec_depois: str
    canais_antes: int
    canais_depois: int
    bitrate_antes_kbps: float | None
    bitrate_depois_kbps: float | None
    bytes_estimados_antes: int | None
    bytes_estimados_depois: int | None
    observacao: str
    aviso: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EpisodeReport:
    arquivo_relativo_origem: str
    arquivo_relativo_saida: str
    tamanho_original_bytes: int
    tamanho_final_bytes: int
    ganho_bytes: int
    ganho_percent: float
    reencodado: bool
    nao_compensou: bool
    motivo_nao_compensou: str | None
    acao_video: str  # "av1", "copy", "mantido_original"
    codec_video_antes: str
    codec_video_depois: str
    crf_escolhido: float | None
    vmaf_estimado: float | None
    percentual_estimado_ab_av1: float | None
    legendas_preservadas: int
    anexos_fontes_preservados: int
    avaliacao_audio: list[AudioTrackEvaluation] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["avaliacao_audio"] = [item.to_dict() for item in self.avaliacao_audio]
        return data


_AB_AV1_SUCCESS_RE = re.compile(
    r"crf\s+(?P<crf>\d+(?:\.\d+)?)\s+VMAF\s+(?P<vmaf>\d+(?:\.\d+)?)(?:[^\n]*?\((?P<pct>\d+(?:\.\d+)?)%\))?",
    re.IGNORECASE,
)


def parse_ab_av1_output(returncode: int, stdout: str, stderr: str) -> AbAv1SearchResult:
    """Interpreta a saída do comando 'ab-av1 crf-search'."""
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)

    if returncode == 0:
        matches = list(_AB_AV1_SUCCESS_RE.finditer(combined))
        if matches:
            last = matches[-1]
            crf = float(last.group("crf"))
            vmaf = float(last.group("vmaf"))
            pct = float(last.group("pct")) if last.group("pct") is not None else None
            return AbAv1SearchResult(
                sucesso=True,
                crf=crf,
                vmaf=vmaf,
                predicted_percent=pct,
                raw_output=combined,
            )
        return AbAv1SearchResult(
            sucesso=False,
            motivo_falha="ab-av1 retornou código 0, mas não foi possível extrair CRF/VMAF da saída.",
            raw_output=combined,
        )

    # Extrai o motivo mais informativo das linhas de erro do ab-av1.
    linhas = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    erros = [ln for ln in linhas if "error" in ln.lower() or "failed" in ln.lower()]
    resumo_erro = erros[-1] if erros else (linhas[-1] if linhas else f"código de saída {returncode}")
    return AbAv1SearchResult(
        sucesso=False,
        motivo_falha=f"ab-av1 não encontrou CRF dentro das metas ({resumo_erro})",
        raw_output=combined,
    )


def build_ab_av1_command(
    input_path: Path,
    config: EncodeConfig,
    temp_dir: Path,
) -> list[str]:
    """Monta o comando 'ab-av1 crf-search' com SVT-AV1 10-bit e metas configuradas."""
    cmd = [
        "ab-av1",
        "crf-search",
        "-i",
        str(input_path),
        "-e",
        "libsvtav1",
        "--preset",
        str(config.preset),
        "--pix-format",
        config.pix_fmt,
        "--min-vmaf",
        f"{config.min_vmaf:g}",
        "--max-encoded-percent",
        f"{config.max_encoded_percent:g}",
        "--temp-dir",
        str(temp_dir),
    ]
    if config.min_crf is not None:
        cmd.extend(["--min-crf", f"{config.min_crf:g}"])
    if config.max_crf is not None:
        cmd.extend(["--max-crf", f"{config.max_crf:g}"])
    if config.svt_params:
        for param in config.svt_params.split(":"):
            param = param.strip()
            if param:
                cmd.extend(["--svt", param])
    return cmd


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def run_ab_av1_crf_search(
    input_path: Path,
    config: EncodeConfig,
    temp_dir: Path,
    *,
    logger: logging.Logger | None = None,
) -> AbAv1SearchResult:
    """Executa ab-av1 crf-search exibindo cada tentativa de CRF/VMAF em tempo real."""
    log = logger or logging.getLogger("reencoding_animes.encoder")
    temp_dir.mkdir(parents=True, exist_ok=True)
    cmd = build_ab_av1_command(input_path, config, temp_dir)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    def _read_stream(stream, target: list[str], prefix: str) -> None:
        if stream is None:
            return
        try:
            for raw_line in stream:
                target.append(raw_line)
                clean = raw_line.strip()
                if not clean:
                    continue
                lower = clean.lower()
                if any(tok in lower for tok in ("crf ", "vmaf", "sample", "predicted", "error", "failed")):
                    log.info("    [ab-av1] %s", clean)
        finally:
            stream.close()

    t_out = threading.Thread(target=_read_stream, args=(proc.stdout, stdout_lines, "out"), daemon=True)
    t_err = threading.Thread(target=_read_stream, args=(proc.stderr, stderr_lines, "err"), daemon=True)
    t_out.start()
    t_err.start()

    returncode = proc.wait()
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    return parse_ab_av1_output(returncode, "".join(stdout_lines), "".join(stderr_lines))


def _run_ffmpeg_with_progress(
    ffmpeg_cmd: list[str],
    *,
    ep_name: str,
    duration_sec: float | None,
    logger: logging.Logger,
) -> subprocess.CompletedProcess[str]:
    """Executa ffmpeg exibindo progresso percentual e velocidade periodicamente."""
    # Insere -progress pipe:1 -nostats logo antes do arquivo de saída (último argumento).
    cmd_with_progress = [*ffmpeg_cmd[:-1], "-nostats", "-progress", "pipe:1", ffmpeg_cmd[-1]]

    proc = subprocess.Popen(
        cmd_with_progress,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    stderr_lines: list[str] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                stderr_lines.append(line)
        finally:
            proc.stderr.close()

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_err.start()

    last_milestone = -1
    last_log_time = time.monotonic()
    current_speed = "?"
    current_out_us = 0

    assert proc.stdout is not None
    try:
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key == "speed":
                current_speed = value.strip() or "?"
            elif key in ("out_time_us", "out_time_ms"):
                try:
                    raw_val = int(value.strip())
                    # Em ffmpeg, tanto out_time_us quanto out_time_ms são em microssegundos.
                    if raw_val >= 0:
                        current_out_us = raw_val
                except ValueError:
                    pass
            elif key == "progress":
                now = time.monotonic()
                elapsed_sec = current_out_us / 1_000_000.0
                if duration_sec and duration_sec > 0:
                    pct = min(100, int((elapsed_sec / duration_sec) * 100))
                    milestone = (pct // 5) * 5
                    should_log = (
                        value == "end"
                        or (milestone > last_milestone and milestone > 0)
                        or (now - last_log_time >= 30.0)
                    )
                    if should_log:
                        last_milestone = max(last_milestone, milestone)
                        last_log_time = now
                        eta_txt = ""
                        if value != "end":
                            try:
                                spd = float(current_speed.rstrip("x"))
                                if spd > 0:
                                    rem_video = max(0.0, duration_sec - elapsed_sec)
                                    eta_txt = f" | restante: ~{_format_duration(rem_video / spd)}"
                            except ValueError:
                                pass
                        logger.info(
                            "    [ffmpeg] %s: %d%% (%s / %s | vel: %s%s)",
                            ep_name,
                            100 if value == "end" else pct,
                            _format_duration(elapsed_sec),
                            _format_duration(duration_sec),
                            current_speed,
                            eta_txt,
                        )
                elif value == "end" or (now - last_log_time >= 30.0):
                    last_log_time = now
                    logger.info(
                        "    [ffmpeg] %s: tempo processado %s (vel: %s)",
                        ep_name,
                        _format_duration(elapsed_sec),
                        current_speed,
                    )
    finally:
        proc.stdout.close()

    rc = proc.wait()
    t_err.join(timeout=5)
    return subprocess.CompletedProcess(
        args=ffmpeg_cmd,
        returncode=rc,
        stdout="",
        stderr="".join(stderr_lines),
    )


def planejar_faixas_audio(
    audio_streams: list[AudioStreamInfo],
    config: EncodeConfig,
) -> list[AudioTrackPlan]:
    """Define conversão para Opus 160k (<=2ch) / 256k (>2ch) ou copy se já for Opus <= alvo."""
    planos: list[AudioTrackPlan] = []
    for stream in audio_streams:
        alvo_kbps = (
            config.audio_bitrate_stereo_kbps
            if stream.channels <= 2
            else config.audio_bitrate_surround_kbps
        )
        bitrate_orig = stream.bitrate_kbps

        if stream.codec_name == "opus" and bitrate_orig is not None and bitrate_orig <= alvo_kbps:
            planos.append(
                AudioTrackPlan(
                    stream_order=stream.stream_order,
                    codec_origem=stream.codec_name,
                    channels=stream.channels,
                    bitrate_origem_kbps=bitrate_orig,
                    acao="copy",
                    bitrate_alvo_kbps=alvo_kbps,
                    motivo=f"Já está em Opus ({bitrate_orig:.0f}k <= {alvo_kbps}k); copiado sem perda.",
                    aviso=f"Áudio #{stream.stream_order} já era Opus {bitrate_orig:.0f}k (<= {alvo_kbps}k); mantido por cópia.",
                )
            )
            continue

        aviso: str | None = None
        if is_lossless_audio(stream.codec_name):
            motivo = f"Áudio lossless ({stream.codec_name}) -> Opus {alvo_kbps}k (alta economia com transparência)."
        elif bitrate_orig is not None and bitrate_orig < alvo_kbps:
            motivo = f"Áudio lossy ({stream.codec_name} {bitrate_orig:.0f}k) -> Opus {alvo_kbps}k."
            aviso = (
                f"Áudio #{stream.stream_order} original ({stream.codec_name} {bitrate_orig:.0f}k) "
                f"tinha bitrate abaixo do alvo Opus {alvo_kbps}k (transcode lossy->lossy pode "
                f"não reduzir tamanho nem melhorar qualidade)."
            )
        else:
            br_txt = f" {bitrate_orig:.0f}k" if bitrate_orig is not None else ""
            motivo = f"Áudio ({stream.codec_name}{br_txt}, {stream.channels}ch) -> Opus {alvo_kbps}k."

        planos.append(
            AudioTrackPlan(
                stream_order=stream.stream_order,
                codec_origem=stream.codec_name,
                channels=stream.channels,
                bitrate_origem_kbps=bitrate_orig,
                acao="opus",
                bitrate_alvo_kbps=alvo_kbps,
                motivo=motivo,
                aviso=aviso,
            )
        )

    return planos


def build_ffmpeg_command(
    input_path: Path,
    output_path: Path,
    *,
    encode_video_av1: bool,
    crf: float | None,
    config: EncodeConfig,
    audio_plans: list[AudioTrackPlan],
) -> list[str]:
    """Monta comando ffmpeg preservando todas as faixas, legendas, fontes e capítulos em MKV."""
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-i",
        str(input_path),
        "-map",
        "0",
        "-map_metadata",
        "0",
        "-map_chapters",
        "0",
    ]

    if encode_video_av1:
        assert crf is not None
        cmd.extend(
            [
                "-c:v",
                "libsvtav1",
                "-preset",
                str(config.preset),
                "-crf",
                f"{crf:g}",
                "-pix_fmt",
                config.pix_fmt,
            ]
        )
        if config.svt_params:
            cmd.extend(["-svtav1-params", config.svt_params])
    else:
        cmd.extend(["-c:v", "copy"])

    # Copia anexos/fontes (attachments) e todas as legendas intactas no MKV.
    cmd.extend(["-c:s", "copy", "-c:t", "copy"])

    # Regras por faixa de áudio.
    if not audio_plans:
        cmd.extend(["-c:a", "copy"])
    else:
        for plan in audio_plans:
            idx = plan.stream_order
            if plan.acao == "copy":
                cmd.extend([f"-c:a:{idx}", "copy"])
            else:
                cmd.extend(
                    [
                        f"-c:a:{idx}",
                        "libopus",
                        f"-b:a:{idx}",
                        f"{plan.bitrate_alvo_kbps}k",
                        f"-vbr:a:{idx}",
                        "on",
                        f"-compression_level:a:{idx}",
                        "10",
                    ]
                )
                # Mapeamento correto de canais para 5.1/7.1 no libopus.
                if plan.channels > 2:
                    cmd.extend([f"-mapping_family:a:{idx}", "1"])

    cmd.append(str(output_path))
    return cmd


def _avaliar_audio(
    orig_info: MediaInfo,
    final_info: MediaInfo | None,
    audio_plans: list[AudioTrackPlan],
    usou_original: bool,
) -> list[AudioTrackEvaluation]:
    avaliacoes: list[AudioTrackEvaluation] = []
    final_streams = final_info.audio_streams if final_info is not None else []

    for idx, orig_stream in enumerate(orig_info.audio_streams):
        plan = audio_plans[idx] if idx < len(audio_plans) else None
        depois_stream = (
            orig_stream
            if usou_original
            else (final_streams[idx] if idx < len(final_streams) else orig_stream)
        )
        bytes_antes = estimate_stream_bytes(orig_stream.bit_rate, orig_info.duration_sec)
        bytes_depois = estimate_stream_bytes(
            depois_stream.bit_rate,
            (final_info.duration_sec if final_info else orig_info.duration_sec),
        )
        acao = "mantido_original" if usou_original else (plan.acao if plan else "copy")
        obs = (
            "Arquivo original mantido integralmente."
            if usou_original
            else (plan.motivo if plan else "Copiado sem alteração.")
        )
        avaliacoes.append(
            AudioTrackEvaluation(
                faixa=orig_stream.stream_order,
                idioma=orig_stream.language,
                titulo=orig_stream.title,
                acao=acao,
                codec_antes=orig_stream.codec_name,
                codec_depois=depois_stream.codec_name,
                canais_antes=orig_stream.channels,
                canais_depois=depois_stream.channels,
                bitrate_antes_kbps=orig_stream.bitrate_kbps,
                bitrate_depois_kbps=depois_stream.bitrate_kbps,
                bytes_estimados_antes=bytes_antes,
                bytes_estimados_depois=bytes_depois,
                observacao=obs,
                aviso=None if usou_original else (plan.aviso if plan else None),
            )
        )
    return avaliacoes


def processar_episodio(
    input_path: Path,
    rel_origem: Path,
    output_dir: Path,
    temp_dir: Path,
    config: EncodeConfig,
    *,
    rel_saida_override: Path | None = None,
    logger: logging.Logger | None = None,
    ab_av1_runner: Callable[[Path, EncodeConfig, Path], AbAv1SearchResult] = run_ab_av1_crf_search,
    ffmpeg_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    probe_fn: Callable[[Path], MediaInfo] = probe_media,
) -> tuple[Path, EpisodeReport]:
    """Avalia e reencoda um único arquivo de vídeo.

    Retorna (caminho_arquivo_escolhido, EpisodeReport). Se o reencode não compensar,
    retorna o próprio input_path com nao_compensou=True e o motivo detalhado.
    """
    log = logger or logging.getLogger("reencoding_animes.encoder")
    rel_origem_str = rel_origem.as_posix()
    orig_info = probe_fn(input_path)
    primary_video = orig_info.primary_video

    if primary_video is None:
        motivo = "Arquivo não possui faixa de vídeo válida; mantido original."
        report = EpisodeReport(
            arquivo_relativo_origem=rel_origem_str,
            arquivo_relativo_saida=rel_origem_str,
            tamanho_original_bytes=orig_info.file_size_bytes,
            tamanho_final_bytes=orig_info.file_size_bytes,
            ganho_bytes=0,
            ganho_percent=0.0,
            reencodado=False,
            nao_compensou=True,
            motivo_nao_compensou=motivo,
            acao_video="mantido_original",
            codec_video_antes="nenhum",
            codec_video_depois="nenhum",
            crf_escolhido=None,
            vmaf_estimado=None,
            percentual_estimado_ab_av1=None,
            legendas_preservadas=orig_info.subtitle_count,
            anexos_fontes_preservados=orig_info.attachment_count,
            avaliacao_audio=[],
            avisos=[motivo],
        )
        return input_path, report

    avisos: list[str] = []
    audio_plans = planejar_faixas_audio(orig_info.audio_streams, config)
    for plan in audio_plans:
        if plan.aviso:
            avisos.append(plan.aviso)

    encode_video_av1 = False
    ab_result: AbAv1SearchResult | None = None
    motivo_video_skip: str | None = None

    if primary_video.codec_name == "av1":
        motivo_video_skip = "Vídeo já está em AV1; reencode de vídeo pulado."
        avisos.append(motivo_video_skip)
        log.info("  %s: %s", rel_origem_str, motivo_video_skip)
    else:
        log.info(
            "  %s: executando ab-av1 (preset=%d, min-vmaf=%g, max-size=%g%%)...",
            rel_origem_str,
            config.preset,
            config.min_vmaf,
            config.max_encoded_percent,
        )
        ab_result = ab_av1_runner(input_path, config, temp_dir / "ab_av1_tmp")
        if ab_result.sucesso and ab_result.crf is not None:
            encode_video_av1 = True
            log.info(
                "  %s: ab-av1 escolheu CRF=%g (VMAF=%.2f, estimado=%s%%)",
                rel_origem_str,
                ab_result.crf,
                ab_result.vmaf or 0.0,
                f"{ab_result.predicted_percent:.1f}" if ab_result.predicted_percent is not None else "?",
            )
        else:
            motivo_video_skip = (
                ab_result.motivo_falha
                or "ab-av1 não encontrou CRF adequado; vídeo mantido por cópia."
            )
            avisos.append(f"Vídeo não reencodado: {motivo_video_skip}")
            log.warning("  %s: %s (mantendo vídeo original, avaliando áudio)", rel_origem_str, motivo_video_skip)

    tem_audio_para_converter = any(p.acao == "opus" for p in audio_plans)

    if not encode_video_av1 and not tem_audio_para_converter:
        motivo = motivo_video_skip or "Vídeo e áudio já estão no formato alvo; nada a converter."
        log.warning("  %s: NÃO COMPENSOU — %s", rel_origem_str, motivo)
        report = EpisodeReport(
            arquivo_relativo_origem=rel_origem_str,
            arquivo_relativo_saida=rel_origem_str,
            tamanho_original_bytes=orig_info.file_size_bytes,
            tamanho_final_bytes=orig_info.file_size_bytes,
            ganho_bytes=0,
            ganho_percent=0.0,
            reencodado=False,
            nao_compensou=True,
            motivo_nao_compensou=motivo,
            acao_video="mantido_original",
            codec_video_antes=primary_video.codec_name,
            codec_video_depois=primary_video.codec_name,
            crf_escolhido=None,
            vmaf_estimado=ab_result.vmaf if ab_result else None,
            percentual_estimado_ab_av1=ab_result.predicted_percent if ab_result else None,
            legendas_preservadas=orig_info.subtitle_count,
            anexos_fontes_preservados=orig_info.attachment_count,
            avaliacao_audio=_avaliar_audio(orig_info, None, audio_plans, usou_original=True),
            avisos=avisos,
        )
        return input_path, report

    # Saída sempre em MKV para preservar legendas ASS/fontes/capítulos + Opus + AV1.
    rel_saida = rel_saida_override if rel_saida_override is not None else rel_origem.with_suffix(".mkv")
    rel_saida_str = rel_saida.as_posix()
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / rel_saida.name
    if output_path.resolve() == input_path.resolve():
        output_path = output_dir / f"{rel_saida.stem}.reencoded.mkv"

    ffmpeg_cmd = build_ffmpeg_command(
        input_path=input_path,
        output_path=output_path,
        encode_video_av1=encode_video_av1,
        crf=ab_result.crf if (encode_video_av1 and ab_result) else None,
        config=config,
        audio_plans=audio_plans,
    )
    log.debug("Executando ffmpeg: %s", ffmpeg_cmd)

    if ffmpeg_runner is not None:
        proc = ffmpeg_runner(ffmpeg_cmd)
    else:
        proc = _run_ffmpeg_with_progress(
            ffmpeg_cmd,
            ep_name=rel_origem_str,
            duration_sec=orig_info.duration_sec,
            logger=log,
        )
    if proc.returncode != 0:
        output_path.unlink(missing_ok=True)
        stderr = (proc.stderr or "").strip() or "sem detalhes"
        raise RuntimeError(f"ffmpeg falhou ao processar '{rel_origem_str}': {stderr}")

    if not output_path.is_file() or output_path.stat().st_size == 0:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg gerou arquivo ausente ou vazio para '{rel_origem_str}'.")

    final_info = probe_fn(output_path)
    if final_info.primary_video is None:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(f"Arquivo de saída '{output_path.name}' sem faixa de vídeo após ffmpeg.")

    tamanho_antes = orig_info.file_size_bytes
    tamanho_depois = final_info.file_size_bytes
    ganho_bytes = tamanho_antes - tamanho_depois
    ganho_percent = round((ganho_bytes / tamanho_antes) * 100.0, 2) if tamanho_antes > 0 else 0.0

    # Se o arquivo final ficou maior ou igual ao original, descarta e mantém o original!
    if tamanho_depois >= tamanho_antes:
        output_path.unlink(missing_ok=True)
        motivo = (
            f"Arquivo final ficou maior ou igual ao original "
            f"({tamanho_antes} B -> {tamanho_depois} B; variação {ganho_percent:+.2f}%). "
            + (f"Detalhe vídeo: {motivo_video_skip}" if motivo_video_skip else "Original mantido.")
        )
        avisos.append(motivo)
        log.warning("  %s: NÃO COMPENSOU — %s", rel_origem_str, motivo)
        report = EpisodeReport(
            arquivo_relativo_origem=rel_origem_str,
            arquivo_relativo_saida=rel_origem_str,
            tamanho_original_bytes=tamanho_antes,
            tamanho_final_bytes=tamanho_antes,
            ganho_bytes=0,
            ganho_percent=0.0,
            reencodado=False,
            nao_compensou=True,
            motivo_nao_compensou=motivo,
            acao_video="mantido_original",
            codec_video_antes=primary_video.codec_name,
            codec_video_depois=primary_video.codec_name,
            crf_escolhido=ab_result.crf if (encode_video_av1 and ab_result) else None,
            vmaf_estimado=ab_result.vmaf if ab_result else None,
            percentual_estimado_ab_av1=ab_result.predicted_percent if ab_result else None,
            legendas_preservadas=orig_info.subtitle_count,
            anexos_fontes_preservados=orig_info.attachment_count,
            avaliacao_audio=_avaliar_audio(orig_info, None, audio_plans, usou_original=True),
            avisos=avisos,
        )
        return input_path, report

    # Reencode trouxe ganho real!
    acao_video = "av1" if encode_video_av1 else "copy"
    avaliacao_audio = _avaliar_audio(orig_info, final_info, audio_plans, usou_original=False)
    report = EpisodeReport(
        arquivo_relativo_origem=rel_origem_str,
        arquivo_relativo_saida=rel_saida_str,
        tamanho_original_bytes=tamanho_antes,
        tamanho_final_bytes=tamanho_depois,
        ganho_bytes=ganho_bytes,
        ganho_percent=ganho_percent,
        reencodado=True,
        nao_compensou=False,
        motivo_nao_compensou=None,
        acao_video=acao_video,
        codec_video_antes=primary_video.codec_name,
        codec_video_depois=final_info.primary_video.codec_name,
        crf_escolhido=ab_result.crf if (encode_video_av1 and ab_result) else None,
        vmaf_estimado=ab_result.vmaf if ab_result else None,
        percentual_estimado_ab_av1=ab_result.predicted_percent if ab_result else None,
        legendas_preservadas=final_info.subtitle_count,
        anexos_fontes_preservados=final_info.attachment_count,
        avaliacao_audio=avaliacao_audio,
        avisos=avisos,
    )
    return output_path, report
