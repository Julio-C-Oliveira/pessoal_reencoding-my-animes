"""Orquestrador do Módulo 03: descriptografa .tar.gpg, reencoda com checkpoint criptografado e reempacota."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import IO, Any, Callable

from crf_search import CrfSearchResult
from encoder import (
    EncodeConfig,
    EpisodeReport,
    processar_episodio,
)
from media_probe import MediaInfo, is_video_file, probe_media

CHUNK_SIZE = 1024 * 1024  # 1 MiB
STAGING_DIR_NAME = ".em_andamento"
ENCRYPTION_ALGORITHM = "GPG-AES256-SYMMETRIC-UNCOMPRESSED"
META_SCHEMA_VERSION = 1


class TarStatus(str, Enum):
    REENCODADO = "reencodado"
    NAO_COMPENSOU = "nao_compensou"
    PULADO = "pulado"
    SIMULADO = "simulado"
    ERRO = "erro"


@dataclass
class TarResult:
    nome_base: str
    arquivo_origem: Path
    status: TarStatus
    tar_original_bytes: int = 0
    tar_reencodado_bytes: int | None = None
    ganho_tar_bytes: int = 0
    ganho_tar_percent: float = 0.0
    arquivo_saida_gpg: Path | None = None
    arquivo_relatorio: Path | None = None
    motivo: str = ""
    avisos: list[str] = field(default_factory=list)


@dataclass
class ReencodeBatchSummary:
    resultados: list[TarResult] = field(default_factory=list)
    relatorio_md: Path | None = None
    relatorio_json: Path | None = None

    @property
    def reencodados(self) -> list[TarResult]:
        return [r for r in self.resultados if r.status == TarStatus.REENCODADO]

    @property
    def nao_compensaram(self) -> list[TarResult]:
        return [r for r in self.resultados if r.status == TarStatus.NAO_COMPENSOU]

    @property
    def pulados(self) -> list[TarResult]:
        return [r for r in self.resultados if r.status == TarStatus.PULADO]

    @property
    def simulados(self) -> list[TarResult]:
        return [r for r in self.resultados if r.status == TarStatus.SIMULADO]

    @property
    def erros(self) -> list[TarResult]:
        return [r for r in self.resultados if r.status == TarStatus.ERRO]

    @property
    def teve_erros(self) -> bool:
        return len(self.erros) > 0


def format_bytes(num_bytes: int) -> str:
    sign = "-" if num_bytes < 0 else ""
    value = float(abs(num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{sign}{value:.2f} {unit}" if unit != "B" else f"{sign}{int(value)} B"
        value /= 1024.0
    return f"{sign}{abs(num_bytes)} B"


def format_duration_human(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def coletar_info_sistema(dir_trabalho: Path, dir_saida: Path) -> dict[str, Any]:
    """Coleta informações de CPU, RAM, GPU e espaço livre em disco para exibição antes do reencode."""
    cpu_count = os.cpu_count() or 1
    cpu_model = "desconhecida"
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.lower().startswith("model name") and ":" in line:
                cpu_model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass

    ram_total_bytes: int | None = None
    ram_avail_bytes: int | None = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemTotal:"):
                ram_total_bytes = int(line.split()[1]) * 1024
            elif line.startswith("MemAvailable:"):
                ram_avail_bytes = int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass

    gpu_info: str | None = None
    if shutil.which("nvidia-smi"):
        try:
            proc = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                gpu_info = proc.stdout.strip().splitlines()[0]
        except Exception:
            pass

    def _free_space(path: Path) -> int | None:
        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            return shutil.disk_usage(probe).free
        except OSError:
            return None

    return {
        "cpu_model": cpu_model,
        "cpu_count": cpu_count,
        "ram_total_bytes": ram_total_bytes,
        "ram_avail_bytes": ram_avail_bytes,
        "gpu": gpu_info,
        "free_work_bytes": _free_space(dir_trabalho),
        "free_output_bytes": _free_space(dir_saida),
    }


def _res_factor_para_altura(altura: int) -> float:
    """Fator relativo de custo computacional por resolução (referência: 1080p = 1.0)."""
    if altura <= 540:
        return 0.35
    if altura <= 760:
        return 0.55
    if altura <= 1150:
        return 1.0
    return 3.2


def estimar_tempo_reencode_segundos(
    total_video_sec: float,
    num_episodios_restantes: int,
    *,
    altura_media: int,
    preset: int,
    cpu_count: int,
) -> tuple[float, float]:
    """Estima faixa (otimista, conservadora) em segundos para SVT-AV1 10-bit + busca nativa VMAF.

    Referência aproximada para anime em CPU:
    - 1080p preset 4 com 4 vCPUs ~ 1.15x a 2.40x do tempo real (+ busca nativa 15% com short-circuit).
    - Escala sublinearmente com vCPUs (SVT-AV1 aproveita bem até ~8-12 threads) e com resolução/preset.
    """
    if num_episodios_restantes <= 0 or total_video_sec <= 0:
        return 0.0, 0.0

    res_factor = _res_factor_para_altura(altura_media)

    # Fator de preset relativo ao preset 4 (cada passo mais lento ~1.6x, mais rápido ~0.65x).
    preset_factor = 1.6 ** (4 - preset) if preset < 4 else 0.7 ** (preset - 4)

    # Escala de threads relativa a 4 vCPUs (eficiência sublinear acima de 4 núcleos).
    eff_cpus = max(1.0, float(cpu_count))
    cpu_speedup = (eff_cpus / 4.0) ** 0.72

    # Tempo de encode em segundos por segundo de vídeo (base 1080p, preset 4, 4 vCPUs).
    sec_per_vid_otimista = (1.15 * res_factor * preset_factor) / cpu_speedup
    sec_per_vid_conservador = (2.40 * res_factor * preset_factor) / cpu_speedup

    # Overhead da busca nativa (~15% de amostragem x ~2 a 3.5 equivalentes após short-circuit).
    busca_otimista = total_video_sec * 0.30 * sec_per_vid_otimista
    busca_conservador = total_video_sec * 0.55 * sec_per_vid_conservador

    return (
        total_video_sec * sec_per_vid_otimista + busca_otimista,
        total_video_sec * sec_per_vid_conservador + busca_conservador,
    )


def estimar_tempo_episodios_segundos(
    episodios_pendentes: list[tuple[float, int]],
    *,
    preset: int,
    cpu_count: int,
) -> tuple[float, float]:
    """Soma a estimativa (otimista, conservadora) episódio a episódio com sua duração e altura reais."""
    total_min = 0.0
    total_max = 0.0
    for duracao_sec, altura in episodios_pendentes:
        if duracao_sec <= 0:
            continue
        ep_min, ep_max = estimar_tempo_reencode_segundos(
            duracao_sec,
            1,
            altura_media=altura,
            preset=preset,
            cpu_count=cpu_count,
        )
        total_min += ep_min
        total_max += ep_max
    return total_min, total_max


@lru_cache(maxsize=1)
def _suporta_tar_sort_name() -> bool:
    """Verifica se o binário 'tar' disponível suporta --sort=name (GNU tar >= 1.28)."""
    try:
        proc = subprocess.run(
            ["tar", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return "--sort=" in (proc.stdout + proc.stderr)
    except OSError:
        return False


def verificar_dependencias_reencode() -> None:
    """Verifica se tar, gpg, ffmpeg e ffprobe estão disponíveis no PATH."""
    obrigatorios = ["tar", "gpg", "ffmpeg", "ffprobe"]
    faltando = [cmd for cmd in obrigatorios if shutil.which(cmd) is None]
    if faltando:
        raise RuntimeError(
            f"Dependência(s) externa(s) não encontrada(s) no PATH: {', '.join(faltando)}."
        )


def _atomic_write_json(target_path: Path, data: dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _drain_stream(stream: IO[bytes] | None, target: list[bytes]) -> None:
    if stream is None:
        return
    try:
        while True:
            data = stream.read(8192)
            if not data:
                break
            target.append(data)
    finally:
        stream.close()


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def descriptografar_e_extrair_tar(
    gpg_tar_path: Path,
    destino_dir: Path,
    passphrase: str,
) -> None:
    """Descriptografa .tar.gpg e extrai em streaming direto para destino_dir."""
    destino_dir.mkdir(parents=True, exist_ok=True)
    r_fd, w_fd = os.pipe()
    gpg_proc: subprocess.Popen[bytes] | None = None
    tar_proc: subprocess.Popen[bytes] | None = None
    gpg_err_chunks: list[bytes] = []
    tar_err_chunks: list[bytes] = []

    try:
        gpg_cmd = [
            "gpg",
            "--batch",
            "--yes",
            "--pinentry-mode",
            "loopback",
            "--no-symkey-cache",
            "--passphrase-fd",
            str(r_fd),
            "--decrypt",
            str(gpg_tar_path),
        ]
        tar_cmd = ["tar", "-xf", "-", "-C", str(destino_dir)]

        gpg_proc = subprocess.Popen(
            gpg_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(r_fd,),
        )
        tar_proc = subprocess.Popen(
            tar_cmd,
            stdin=gpg_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if gpg_proc.stdout is not None:
            gpg_proc.stdout.close()
        os.close(r_fd)
        r_fd = -1

        try:
            with os.fdopen(w_fd, "wb") as pass_writer:
                w_fd = -1
                pass_writer.write(passphrase.encode("utf-8") + b"\n")
                pass_writer.flush()
        except BrokenPipeError:
            pass

        t_gpg = threading.Thread(target=_drain_stream, args=(gpg_proc.stderr, gpg_err_chunks), daemon=True)
        t_tar = threading.Thread(target=_drain_stream, args=(tar_proc.stderr, tar_err_chunks), daemon=True)
        t_gpg.start()
        t_tar.start()

        if tar_proc.stdout is not None:
            tar_proc.stdout.read()
            tar_proc.stdout.close()

        tar_rc = tar_proc.wait()
        gpg_rc = gpg_proc.wait()
        t_gpg.join(timeout=5)
        t_tar.join(timeout=5)

        if gpg_rc != 0:
            err = b"".join(gpg_err_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"gpg --decrypt falhou em '{gpg_tar_path.name}' (código {gpg_rc}): {err}")
        if tar_rc != 0:
            err = b"".join(tar_err_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"tar -xf falhou em '{gpg_tar_path.name}' (código {tar_rc}): {err}")

    except BaseException:
        for proc in (tar_proc, gpg_proc):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
        raise
    finally:
        if r_fd >= 0:
            os.close(r_fd)
        if w_fd >= 0:
            os.close(w_fd)


def empacotar_e_criptografar_pasta(
    pasta_origem: Path,
    destino_gpg: Path,
    passphrase: str,
) -> tuple[int, str, str]:
    """Empacota pasta_origem em .tar puro | gpg AES-256 (-z 0) atomicamente.

    Retorna (tamanho_criptografado_bytes, sha256_hex, md5_hex).
    """
    destino_gpg.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = destino_gpg.parent / STAGING_DIR_NAME
    staging_dir.mkdir(parents=True, exist_ok=True)
    tmp_gpg = staging_dir / f"{destino_gpg.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"

    r_fd, w_fd = os.pipe()
    tar_proc: subprocess.Popen[bytes] | None = None
    gpg_proc: subprocess.Popen[bytes] | None = None
    tar_err_chunks: list[bytes] = []
    gpg_err_chunks: list[bytes] = []

    sha256 = hashlib.sha256()
    md5 = hashlib.md5()
    tamanho = 0

    try:
        tar_cmd = ["tar"]
        if _suporta_tar_sort_name():
            tar_cmd.append("--sort=name")
        tar_cmd.extend(["-C", str(pasta_origem.parent), "-cf", "-", pasta_origem.name])
        gpg_cmd = [
            "gpg",
            "--batch",
            "--yes",
            "--pinentry-mode",
            "loopback",
            "--no-symkey-cache",
            "--symmetric",
            "--cipher-algo",
            "AES256",
            "-z",
            "0",
            "--passphrase-fd",
            str(r_fd),
            "--output",
            "-",
        ]

        tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        gpg_proc = subprocess.Popen(
            gpg_cmd,
            stdin=tar_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(r_fd,),
        )
        if tar_proc.stdout is not None:
            tar_proc.stdout.close()
        os.close(r_fd)
        r_fd = -1

        try:
            with os.fdopen(w_fd, "wb") as pass_writer:
                w_fd = -1
                pass_writer.write(passphrase.encode("utf-8") + b"\n")
                pass_writer.flush()
        except BrokenPipeError:
            pass

        t_tar = threading.Thread(target=_drain_stream, args=(tar_proc.stderr, tar_err_chunks), daemon=True)
        t_gpg = threading.Thread(target=_drain_stream, args=(gpg_proc.stderr, gpg_err_chunks), daemon=True)
        t_tar.start()
        t_gpg.start()

        assert gpg_proc.stdout is not None
        with open(tmp_gpg, "wb") as out_handle:
            while True:
                chunk = gpg_proc.stdout.read(CHUNK_SIZE)
                if not chunk:
                    break
                sha256.update(chunk)
                md5.update(chunk)
                out_handle.write(chunk)
                tamanho += len(chunk)
            out_handle.flush()
            os.fsync(out_handle.fileno())
        gpg_proc.stdout.close()

        gpg_rc = gpg_proc.wait()
        tar_rc = tar_proc.wait()
        t_tar.join(timeout=5)
        t_gpg.join(timeout=5)

        if tar_rc != 0:
            err = b"".join(tar_err_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"tar falhou ao empacotar '{pasta_origem.name}' (código {tar_rc}): {err}")
        if gpg_rc != 0:
            err = b"".join(gpg_err_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"gpg falhou ao criptografar '{destino_gpg.name}' (código {gpg_rc}): {err}")
        if tamanho == 0:
            raise RuntimeError(f"Arquivo criptografado '{destino_gpg.name}' ficou vazio.")

        os.replace(tmp_gpg, destino_gpg)
        return tamanho, sha256.hexdigest(), md5.hexdigest()

    except BaseException:
        for proc in (gpg_proc, tar_proc):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
        tmp_gpg.unlink(missing_ok=True)
        raise
    finally:
        if r_fd >= 0:
            os.close(r_fd)
        if w_fd >= 0:
            os.close(w_fd)
        try:
            if staging_dir.is_dir() and not any(staging_dir.iterdir()):
                staging_dir.rmdir()
        except OSError:
            pass


def criptografar_arquivo_para_checkpoint(
    origem_file: Path,
    destino_gpg: Path,
    passphrase: str,
) -> tuple[int, str]:
    """Criptografa um episódio individual com GPG AES-256 (-z 0) para checkpoint no Drive."""
    destino_gpg.parent.mkdir(parents=True, exist_ok=True)
    tmp_gpg = destino_gpg.parent / f".{destino_gpg.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"

    r_fd, w_fd = os.pipe()
    gpg_proc: subprocess.Popen[bytes] | None = None
    gpg_err_chunks: list[bytes] = []
    sha256 = hashlib.sha256()
    tamanho = 0

    try:
        gpg_cmd = [
            "gpg",
            "--batch",
            "--yes",
            "--pinentry-mode",
            "loopback",
            "--no-symkey-cache",
            "--symmetric",
            "--cipher-algo",
            "AES256",
            "-z",
            "0",
            "--passphrase-fd",
            str(r_fd),
            "--output",
            "-",
            str(origem_file),
        ]
        gpg_proc = subprocess.Popen(
            gpg_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(r_fd,),
        )
        os.close(r_fd)
        r_fd = -1

        try:
            with os.fdopen(w_fd, "wb") as pass_writer:
                w_fd = -1
                pass_writer.write(passphrase.encode("utf-8") + b"\n")
                pass_writer.flush()
        except BrokenPipeError:
            pass

        t_gpg = threading.Thread(target=_drain_stream, args=(gpg_proc.stderr, gpg_err_chunks), daemon=True)
        t_gpg.start()

        assert gpg_proc.stdout is not None
        with open(tmp_gpg, "wb") as out_handle:
            while True:
                chunk = gpg_proc.stdout.read(CHUNK_SIZE)
                if not chunk:
                    break
                sha256.update(chunk)
                out_handle.write(chunk)
                tamanho += len(chunk)
            out_handle.flush()
            os.fsync(out_handle.fileno())
        gpg_proc.stdout.close()

        gpg_rc = gpg_proc.wait()
        t_gpg.join(timeout=5)
        if gpg_rc != 0:
            err = b"".join(gpg_err_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"gpg falhou ao salvar checkpoint '{destino_gpg.name}': {err}")
        if tamanho == 0:
            raise RuntimeError(f"Checkpoint criptografado vazio: '{destino_gpg.name}'.")

        os.replace(tmp_gpg, destino_gpg)
        return tamanho, sha256.hexdigest()

    except BaseException:
        if gpg_proc is not None and gpg_proc.poll() is None:
            gpg_proc.kill()
            gpg_proc.wait()
        tmp_gpg.unlink(missing_ok=True)
        raise
    finally:
        if r_fd >= 0:
            os.close(r_fd)
        if w_fd >= 0:
            os.close(w_fd)


def descriptografar_arquivo_de_checkpoint(
    origem_gpg: Path,
    destino_file: Path,
    passphrase: str,
    *,
    expected_sha256: str | None = None,
    meta_checkpoint_path: Path | None = None,
    remover_se_corrompido: bool = False,
) -> None:
    """Descriptografa um episódio do checkpoint validando SHA-256 em passagem única."""
    destino_file.parent.mkdir(parents=True, exist_ok=True)
    r_fd, w_fd = os.pipe()
    gpg_proc: subprocess.Popen[bytes] | None = None
    gpg_err_chunks: list[bytes] = []
    feeder_error: list[BaseException | None] = [None]
    hasher = hashlib.sha256()

    def _limpar_checkpoint_corrompido() -> None:
        if remover_se_corrompido:
            origem_gpg.unlink(missing_ok=True)
            if meta_checkpoint_path is not None:
                meta_checkpoint_path.unlink(missing_ok=True)

    try:
        gpg_cmd = [
            "gpg",
            "--batch",
            "--yes",
            "--pinentry-mode",
            "loopback",
            "--no-symkey-cache",
            "--passphrase-fd",
            str(r_fd),
            "--decrypt",
        ]
        gpg_proc = subprocess.Popen(
            gpg_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(r_fd,),
        )
        os.close(r_fd)
        r_fd = -1

        try:
            with os.fdopen(w_fd, "wb") as pass_writer:
                w_fd = -1
                pass_writer.write(passphrase.encode("utf-8") + b"\n")
                pass_writer.flush()
        except BrokenPipeError:
            pass

        t_gpg = threading.Thread(target=_drain_stream, args=(gpg_proc.stderr, gpg_err_chunks), daemon=True)
        t_gpg.start()

        def _feed_ciphertext() -> None:
            assert gpg_proc is not None and gpg_proc.stdin is not None
            try:
                with open(origem_gpg, "rb") as src_handle:
                    while True:
                        chunk = src_handle.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        try:
                            gpg_proc.stdin.write(chunk)
                        except (BrokenPipeError, OSError):
                            # Continua calculando SHA-256 do restante para diagnóstico preciso.
                            while True:
                                rest = src_handle.read(CHUNK_SIZE)
                                if not rest:
                                    break
                                hasher.update(rest)
                            break
            except BaseException as exc:
                feeder_error[0] = exc
            finally:
                try:
                    gpg_proc.stdin.close()
                except OSError:
                    pass

        t_feed = threading.Thread(target=_feed_ciphertext, daemon=True)
        t_feed.start()

        assert gpg_proc.stdout is not None
        with open(destino_file, "wb") as out_handle:
            while True:
                chunk = gpg_proc.stdout.read(CHUNK_SIZE)
                if not chunk:
                    break
                out_handle.write(chunk)
        gpg_proc.stdout.close()

        t_feed.join(timeout=30)
        gpg_rc = gpg_proc.wait()
        t_gpg.join(timeout=5)

        if feeder_error[0] is not None:
            destino_file.unlink(missing_ok=True)
            raise feeder_error[0]

        if expected_sha256 is not None:
            atual = hasher.hexdigest()
            if atual != expected_sha256:
                destino_file.unlink(missing_ok=True)
                _limpar_checkpoint_corrompido()
                raise RuntimeError(
                    f"Checkpoint corrompido em '{origem_gpg.name}': "
                    f"SHA-256 esperado={expected_sha256}, atual={atual}."
                )

        if gpg_rc != 0:
            destino_file.unlink(missing_ok=True)
            _limpar_checkpoint_corrompido()
            err = b"".join(gpg_err_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"gpg --decrypt falhou no checkpoint '{origem_gpg.name}': {err}")

    except BaseException:
        if gpg_proc is not None and gpg_proc.poll() is None:
            gpg_proc.kill()
            gpg_proc.wait()
        destino_file.unlink(missing_ok=True)
        raise
    finally:
        if r_fd >= 0:
            os.close(r_fd)
        if w_fd >= 0:
            os.close(w_fd)


def _identificar_pasta_raiz_extraida(extracao_dir: Path, fallback_name: str) -> Path:
    entries = [p for p in extracao_dir.iterdir() if not p.name.startswith(".")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    # Caso o .tar contenha arquivos soltos na raiz, embrulha numa subpasta limpa.
    embrulho = extracao_dir / fallback_name
    embrulho.mkdir(exist_ok=True)
    for item in entries:
        if item != embrulho:
            shutil.move(str(item), str(embrulho / item.name))
    return embrulho


def _checkpoint_key(rel_path: Path) -> str:
    return hashlib.sha256(rel_path.as_posix().encode("utf-8")).hexdigest()[:16]


def _carregar_checkpoint_episodio(
    checkpoint_dir: Path,
    rel_origem: Path,
    *,
    verificar_sha256: bool = False,
) -> tuple[Path, Path, dict[str, Any]] | None:
    """Carrega metadados do checkpoint de um episódio.

    Por padrão valida existência, JSON e tamanho exato de .bin.gpg (evitando leituras
    repetidas de dezenas de GB no Google Drive FUSE); o SHA-256 é validado em passagem
    única durante a remontagem final (ou imediatamente se verificar_sha256=True).
    """
    key = _checkpoint_key(rel_origem)
    meta_path = checkpoint_dir / f"{key}.ep.json"
    bin_path = checkpoint_dir / f"{key}.bin.gpg"
    if not meta_path.is_file() or not bin_path.is_file():
        return None
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("report"), dict):
            return None
        expected_sha = payload.get("checkpoint_sha256")
        if not isinstance(expected_sha, str) or not expected_sha:
            return None
        expected_size = payload.get("checkpoint_size_bytes")
        actual_size = bin_path.stat().st_size
        if actual_size <= 0:
            return None
        if isinstance(expected_size, int) and expected_size > 0 and actual_size != expected_size:
            return None
        if verificar_sha256 and _sha256_file(bin_path) != expected_sha:
            return None
        return bin_path, meta_path, payload
    except (OSError, json.JSONDecodeError):
        return None


def _planejar_caminhos_saida(videos: list[tuple[Path, Path]]) -> dict[Path, Path]:
    """Mapeia cada rel_origem para seu caminho .mkv de saída sem colisões na mesma subpasta."""
    reservados: set[str] = set()
    plano: dict[Path, Path] = {}

    # 1ª passagem: arquivos que já são .mkv mantêm o próprio nome.
    for _fpath, rel in videos:
        if rel.suffix.lower() == ".mkv":
            plano[rel] = rel
            reservados.add(rel.as_posix().lower())

    # 2ª passagem: arquivos não-.mkv convertem para .mkv, desambiguando se colidirem.
    for _fpath, rel in videos:
        if rel in plano:
            continue
        candidato = rel.with_suffix(".mkv")
        chave = candidato.as_posix().lower()
        if chave not in reservados:
            plano[rel] = candidato
            reservados.add(chave)
            continue

        ext_tag = rel.suffix.lstrip(".").lower() or "vid"
        desamb = rel.with_name(f"{rel.stem}__{ext_tag}.mkv")
        contador = 2
        while desamb.as_posix().lower() in reservados:
            desamb = rel.with_name(f"{rel.stem}__{ext_tag}_{contador:02d}.mkv")
            contador += 1
        plano[rel] = desamb
        reservados.add(desamb.as_posix().lower())

    return plano


def _subpasta_de_caminho_relativo(rel_str: str) -> str:
    parent = PurePosixPath(rel_str.replace("\\", "/")).parent.as_posix()
    return "." if parent in ("", ".") else parent


def _gerar_resumo_subpastas(episodios_reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Agrupa estatísticas de economia por subpasta ('.' representa arquivos na raiz)."""
    grupos: dict[str, list[dict[str, Any]]] = {}
    for ep in episodios_reports:
        rel_str = str(ep.get("arquivo_relativo_origem") or "")
        sub = _subpasta_de_caminho_relativo(rel_str)
        grupos.setdefault(sub, []).append(ep)

    def _sort_key(sub: str) -> tuple[int, str]:
        return (0, "") if sub == "." else (1, sub.lower())

    resumos: list[dict[str, Any]] = []
    for sub in sorted(grupos.keys(), key=_sort_key):
        eps = grupos[sub]
        orig = sum(int(e.get("tamanho_original_bytes") or 0) for e in eps)
        final = sum(int(e.get("tamanho_final_bytes") or 0) for e in eps)
        ganho = orig - final
        ganho_pct = round((ganho / orig) * 100.0, 2) if orig > 0 else 0.0
        video_av1 = sum(1 for e in eps if e.get("acao_video") == "av1" and e.get("reencodado"))
        reencodados = sum(1 for e in eps if e.get("reencodado"))
        nao_comp = sum(1 for e in eps if e.get("nao_compensou"))
        resumos.append(
            {
                "subpasta": sub,
                "total_episodios": len(eps),
                "reencodados": reencodados,
                "video_av1": video_av1,
                "video_copiado_ou_mantido": len(eps) - video_av1,
                "nao_compensaram": nao_comp,
                "original_bytes": orig,
                "final_bytes": final,
                "ganho_bytes": ganho,
                "ganho_percent": ganho_pct,
            }
        )
    return resumos


def atualizar_relatorio_consolidado(dir_saida: Path) -> tuple[Path, Path]:
    """Gera/atualiza relatorio_reencode.json e relatorio_reencode.md com todos os tars em dir_saida."""
    dir_saida.mkdir(parents=True, exist_ok=True)
    registros: list[dict[str, Any]] = []

    for meta_path in sorted(dir_saida.glob("*.meta.json"), key=lambda p: p.name.lower()):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rel = data.get("relatorio_reencode")
        if not isinstance(rel, dict):
            continue
        resumo_sub = rel.get("resumo_subpastas")
        if not isinstance(resumo_sub, list):
            eps_raw = rel.get("episodios")
            resumo_sub = _gerar_resumo_subpastas(eps_raw) if isinstance(eps_raw, list) and eps_raw else []
        registros.append(
            {
                "nome": meta_path.name[: -len(".meta.json")],
                "status": "reencodado",
                "tar_original_bytes": int(rel.get("tar_original_bytes", 0)),
                "tar_reencodado_bytes": int(rel.get("tar_reencodado_bytes", 0)),
                "ganho_tar_bytes": int(rel.get("ganho_tar_bytes", 0)),
                "ganho_tar_percent": float(rel.get("ganho_tar_percent", 0.0)),
                "resumo_episodios": rel.get("resumo_episodios") or {},
                "resumo_subpastas": resumo_sub,
                "avisos_nao_compensou": rel.get("avisos_nao_compensou") or [],
                "atualizado_em": data.get("criado_em"),
            }
        )

    for nc_path in sorted(dir_saida.glob("*.nao_compensou.json"), key=lambda p: p.name.lower()):
        try:
            data = json.loads(nc_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        resumo_sub_nc = data.get("resumo_subpastas")
        if not isinstance(resumo_sub_nc, list):
            eps_raw = data.get("episodios")
            resumo_sub_nc = _gerar_resumo_subpastas(eps_raw) if isinstance(eps_raw, list) and eps_raw else []
        registros.append(
            {
                "nome": nc_path.name[: -len(".nao_compensou.json")],
                "status": "nao_compensou",
                "tar_original_bytes": int(data.get("tar_original_bytes", 0)),
                "tar_reencodado_bytes": None,
                "ganho_tar_bytes": 0,
                "ganho_tar_percent": 0.0,
                "motivo": data.get("motivo_nao_compensou") or "",
                "resumo_episodios": data.get("resumo_episodios") or {},
                "resumo_subpastas": resumo_sub_nc,
                "avisos_nao_compensou": data.get("avisos_nao_compensou") or [],
                "atualizado_em": data.get("avaliado_em"),
            }
        )

    registros.sort(key=lambda r: r["nome"].lower())

    total_orig_reenc = sum(r["tar_original_bytes"] for r in registros if r["status"] == "reencodado")
    total_final_reenc = sum(r["tar_reencodado_bytes"] or 0 for r in registros if r["status"] == "reencodado")
    total_ganho = total_orig_reenc - total_final_reenc
    total_ganho_pct = round((total_ganho / total_orig_reenc) * 100.0, 2) if total_orig_reenc > 0 else 0.0

    consolidado = {
        "atualizado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
        "totais": {
            "tars_reencodados": sum(1 for r in registros if r["status"] == "reencodado"),
            "tars_nao_compensaram": sum(1 for r in registros if r["status"] == "nao_compensou"),
            "original_reencodados_bytes": total_orig_reenc,
            "final_reencodados_bytes": total_final_reenc,
            "ganho_total_bytes": total_ganho,
            "ganho_total_percent": total_ganho_pct,
        },
        "tars": registros,
    }

    json_path = dir_saida / "relatorio_reencode.json"
    md_path = dir_saida / "relatorio_reencode.md"
    _atomic_write_json(json_path, consolidado)

    linhas = [
        "# Relatório Consolidado de Reencode (AV1 + Opus)",
        "",
        f"- **Atualizado em**: {consolidado['atualizado_em']}",
        f"- **Tars reencodados**: {consolidado['totais']['tars_reencodados']}",
        f"- **Tars que não compensaram**: {consolidado['totais']['tars_nao_compensaram']}",
        f"- **Economia total (tars reencodados)**: **{format_bytes(total_ganho)} ({total_ganho_pct:.2f}%)** "
        f"({format_bytes(total_orig_reenc)} -> {format_bytes(total_final_reenc)})",
        "",
        "## Ganho por `.tar`",
        "",
        "| Anime (.tar) | Status | Original | Reencodado | Ganho | % Ganho | Episódios (AV1 / Copiados) |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for reg in registros:
        res_ep = reg.get("resumo_episodios") or {}
        ep_txt = f"{res_ep.get('video_av1', 0)} AV1 / {res_ep.get('video_copiado_ou_mantido', 0)} mantidos"
        reenc_str = (
            format_bytes(reg["tar_reencodado_bytes"])
            if reg["tar_reencodado_bytes"] is not None
            else "—"
        )
        ganho_str = format_bytes(reg["ganho_tar_bytes"]) if reg["status"] == "reencodado" else "—"
        pct_str = f"{reg['ganho_tar_percent']:.2f}%" if reg["status"] == "reencodado" else "—"
        linhas.append(
            f"| {reg['nome']} | `{reg['status']}` | {format_bytes(reg['tar_original_bytes'])} | "
            f"{reenc_str} | {ganho_str} | {pct_str} | {ep_txt} |"
        )

    tars_com_subpastas = [
        reg
        for reg in registros
        if any(s.get("subpasta") != "." for s in (reg.get("resumo_subpastas") or []))
    ]
    if tars_com_subpastas:
        linhas.extend(["", "## Detalhamento por Subpasta", ""])
        for reg in tars_com_subpastas:
            linhas.append(f"### {reg['nome']} (`{reg['status']}`)")
            linhas.append("")
            linhas.append("| Subpasta | Episódios (AV1 / Mantidos) | Original | Final | Ganho | % Ganho |")
            linhas.append("| --- | --- | ---: | ---: | ---: | ---: |")
            for sub in reg.get("resumo_subpastas") or []:
                label_sub = "(raiz)" if sub.get("subpasta") == "." else str(sub.get("subpasta"))
                ep_sub = f"{sub.get('video_av1', 0)} AV1 / {sub.get('video_copiado_ou_mantido', 0)} mantidos"
                linhas.append(
                    f"| {label_sub} | {ep_sub} | {format_bytes(int(sub.get('original_bytes', 0)))} | "
                    f"{format_bytes(int(sub.get('final_bytes', 0)))} | "
                    f"{format_bytes(int(sub.get('ganho_bytes', 0)))} | "
                    f"{float(sub.get('ganho_percent', 0.0)):.2f}% |"
                )
            linhas.append("")

    linhas.extend(["", "## Avisos — Itens que Não Compensaram Reencodar e Motivos", ""])
    tem_aviso = False
    for reg in registros:
        motivo_tar = reg.get("motivo")
        avisos_reg = reg.get("avisos_nao_compensou") or []
        if motivo_tar or avisos_reg:
            tem_aviso = True
            linhas.append(f"### {reg['nome']} (`{reg['status']}`)")
            if motivo_tar:
                linhas.append(f"- **Motivo no `.tar`**: {motivo_tar}")
            for av in avisos_reg:
                linhas.append(f"- {av}")
            linhas.append("")
    if not tem_aviso:
        linhas.append("Nenhum aviso registrado — todos os episódios e `.tar` compensaram reencodar.")
        linhas.append("")

    _atomic_write_text(md_path, "\n".join(linhas))
    return json_path, md_path


def processar_tar_anime(
    tar_gpg_path: Path,
    dir_saida: Path,
    dir_checkpoint: Path,
    dir_trabalho: Path,
    passphrase: str,
    config: EncodeConfig,
    *,
    force: bool = False,
    logger: logging.Logger | None = None,
    crf_search_runner: Callable[[Path, EncodeConfig, Path], CrfSearchResult] | None = None,
    ffmpeg_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    probe_fn: Callable[[Path], MediaInfo] = probe_media,
) -> TarResult:
    """Executa todo o ciclo de um .tar.gpg: extrair -> reencodar c/ checkpoint -> reempacotar."""
    log = logger or logging.getLogger("reencoding_animes.reencoder")
    nome_base = tar_gpg_path.name[: -len(".tar.gpg")]
    tar_orig_bytes = tar_gpg_path.stat().st_size

    destino_gpg = dir_saida / f"{nome_base}.tar.gpg"
    destino_meta = dir_saida / f"{nome_base}.meta.json"
    destino_nc = dir_saida / f"{nome_base}.nao_compensou.json"

    if not force:
        if destino_gpg.is_file() and destino_meta.is_file():
            msg = f"Já reencodado anteriormente em '{destino_gpg.name}' (use --force para refazer)."
            log.info("PULADO: %s — %s", nome_base, msg)
            return TarResult(
                nome_base=nome_base,
                arquivo_origem=tar_gpg_path,
                status=TarStatus.PULADO,
                tar_original_bytes=tar_orig_bytes,
                arquivo_saida_gpg=destino_gpg,
                arquivo_relatorio=destino_meta,
                motivo=msg,
            )
        if destino_nc.is_file():
            msg = f"Já avaliado anteriormente como não compensando ('{destino_nc.name}'; use --force para reavaliar)."
            log.info("PULADO: %s — %s", nome_base, msg)
            return TarResult(
                nome_base=nome_base,
                arquivo_origem=tar_gpg_path,
                status=TarStatus.PULADO,
                tar_original_bytes=tar_orig_bytes,
                arquivo_relatorio=destino_nc,
                motivo=msg,
            )

    checkpoint_anime = dir_checkpoint / nome_base
    if force and checkpoint_anime.is_dir():
        shutil.rmtree(checkpoint_anime, ignore_errors=True)
    checkpoint_anime.mkdir(parents=True, exist_ok=True)

    work_anime = dir_trabalho / f"{nome_base}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    extracao_dir = work_anime / "origem"
    encode_tmp_dir = work_anime / "encode_tmp"
    montagem_dir = work_anime / "montagem"

    try:
        log.info("Extraindo '%s' (%s) para disco de trabalho...", tar_gpg_path.name, format_bytes(tar_orig_bytes))
        descriptografar_e_extrair_tar(tar_gpg_path, extracao_dir, passphrase)
        pasta_raiz = _identificar_pasta_raiz_extraida(extracao_dir, fallback_name=nome_base)

        videos: list[tuple[Path, Path]] = []
        nao_videos: list[tuple[Path, Path]] = []
        for root, dirs, files in os.walk(pasta_raiz):
            dirs.sort(key=str.lower)
            root_path = Path(root)
            for fname in sorted(files, key=str.lower):
                fpath = root_path / fname
                rel = fpath.relative_to(pasta_raiz)
                if is_video_file(fpath):
                    videos.append((fpath, rel))
                else:
                    nao_videos.append((fpath, rel))

        videos.sort(key=lambda item: item[1].as_posix().lower())
        bytes_nao_videos = sum(p.stat().st_size for p, _ in nao_videos)
        subpastas_unicas = sorted(
            {_subpasta_de_caminho_relativo(rel.as_posix()) for _, rel in videos},
            key=lambda s: (0, "") if s == "." else (1, s.lower()),
        )
        tem_subpastas = any(s != "." for s in subpastas_unicas)
        sub_txt = f" em {len(subpastas_unicas)} pasta(s)/subpasta(s)" if tem_subpastas else ""
        log.info(
            "Conteúdo de '%s': %d vídeo(s)%s + %d arquivo(s) auxiliar(es) (%s).",
            nome_base,
            len(videos),
            sub_txt,
            len(nao_videos),
            format_bytes(bytes_nao_videos),
        )

        if not videos:
            motivo = "Nenhum arquivo de vídeo encontrado dentro do .tar."
            log.warning("NÃO COMPENSOU '%s': %s", nome_base, motivo)
            nc_payload = {
                "versao_schema": META_SCHEMA_VERSION,
                "nome_pasta": pasta_raiz.name,
                "arquivo_original": tar_gpg_path.name,
                "tar_original_bytes": tar_orig_bytes,
                "motivo_nao_compensou": motivo,
                "resumo_episodios": {"total": 0, "video_av1": 0, "video_copiado_ou_mantido": 0},
                "resumo_subpastas": [],
                "avisos_nao_compensou": [motivo],
                "episodios": [],
                "avaliado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            _atomic_write_json(destino_nc, nc_payload)
            shutil.rmtree(checkpoint_anime, ignore_errors=True)
            return TarResult(
                nome_base=nome_base,
                arquivo_origem=tar_gpg_path,
                status=TarStatus.NAO_COMPENSOU,
                tar_original_bytes=tar_orig_bytes,
                arquivo_relatorio=destino_nc,
                motivo=motivo,
                avisos=[motivo],
            )

        rel_saida_map = _planejar_caminhos_saida(videos)
        episodios_reports: list[dict[str, Any]] = []
        checkpoint_refs: list[tuple[Path, Path, str, str]] = []  # (bin_gpg, meta_ep, sha256, rel_saida)

        # Raio-X rápido do anime antes de iniciar o reencode (por subpasta, duração, codecs e checkpoints).
        # Valida checkpoints por metadados/tamanho (0 GB lidos do Drive) e faz ffprobe apenas dos pendentes.
        checkpoints_cache: dict[Path, tuple[Path, Path, dict[str, Any]]] = {}
        episodios_pendentes_specs: list[tuple[float, int]] = []
        peso_por_rel: dict[Path, float] = {}
        total_duracao_restante = 0.0
        codecs_video_ctr: Counter[str] = Counter()
        codecs_audio_ctr: Counter[str] = Counter()
        subpastas_stats: dict[str, dict[str, Any]] = {
            sub: {
                "total": 0,
                "ck": 0,
                "duracao_restante": 0.0,
                "codecs_v": Counter(),
            }
            for sub in subpastas_unicas
        }

        for video_path, rel_origem in videos:
            sub = _subpasta_de_caminho_relativo(rel_origem.as_posix())
            st_sub = subpastas_stats[sub]
            st_sub["total"] += 1

            ck_loaded = _carregar_checkpoint_episodio(checkpoint_anime, rel_origem, verificar_sha256=False)
            if ck_loaded is not None:
                checkpoints_cache[rel_origem] = ck_loaded
                st_sub["ck"] += 1
                rep_ck = ck_loaded[2].get("report") or {}
                c_antes = rep_ck.get("codec_video_antes")
                if isinstance(c_antes, str) and c_antes:
                    codecs_video_ctr[c_antes] += 1
                    st_sub["codecs_v"][c_antes] += 1
                continue

            dur_ep = 0.0
            alt_ep = 1080
            try:
                info = probe_fn(video_path)
                if info.primary_video:
                    pv = info.primary_video
                    v_label = f"{pv.codec_name} {pv.height}p" if pv.height else pv.codec_name
                    codecs_video_ctr[v_label] += 1
                    st_sub["codecs_v"][v_label] += 1
                    if pv.height:
                        alt_ep = pv.height
                for a in info.audio_streams:
                    codecs_audio_ctr[f"{a.codec_name} {a.channels}ch"] += 1
                if info.duration_sec:
                    dur_ep = info.duration_sec
                    total_duracao_restante += dur_ep
                    st_sub["duracao_restante"] += dur_ep
            except Exception:
                pass

            if dur_ep > 0:
                episodios_pendentes_specs.append((dur_ep, alt_ep))
                peso_por_rel[rel_origem] = dur_ep * _res_factor_para_altura(alt_ep)

        ja_no_checkpoint = len(checkpoints_cache)
        eps_restantes_init = len(videos) - ja_no_checkpoint
        cpu_count = os.cpu_count() or 1
        est_min, est_max = estimar_tempo_episodios_segundos(
            episodios_pendentes_specs,
            preset=config.preset,
            cpu_count=cpu_count,
        )
        log.info("  --- Plano do anime '%s' ---", nome_base)
        if codecs_video_ctr:
            log.info("  Vídeo origem      : %s", ", ".join(f"{k} (x{v})" for k, v in codecs_video_ctr.items()))
        if codecs_audio_ctr:
            log.info("  Áudio origem      : %s", ", ".join(f"{k} (x{v})" for k, v in codecs_audio_ctr.items()))
        log.info(
            "  Episódios         : %d total | %d já no checkpoint | %d a processar",
            len(videos),
            ja_no_checkpoint,
            eps_restantes_init,
        )
        if tem_subpastas:
            log.info("  Subpastas (%d):", len(subpastas_unicas))
            for sub in subpastas_unicas:
                st_sub = subpastas_stats[sub]
                label_sub = "(raiz)" if sub == "." else sub
                pendentes_sub = st_sub["total"] - st_sub["ck"]
                codecs_txt = (
                    ", ".join(f"{k} x{v}" for k, v in st_sub["codecs_v"].items())
                    if st_sub["codecs_v"]
                    else "—"
                )
                dur_txt = (
                    f" | {format_duration_human(st_sub['duracao_restante'])} restantes"
                    if st_sub["duracao_restante"] > 0
                    else ""
                )
                log.info(
                    "    - %s: %d vídeo(s) (%d ck / %d pendentes%s) [%s]",
                    label_sub,
                    st_sub["total"],
                    st_sub["ck"],
                    pendentes_sub,
                    dur_txt,
                    codecs_txt,
                )
        if eps_restantes_init > 0 and total_duracao_restante > 0:
            log.info(
                "  Duração restante  : %s de vídeo | Estimativa inicial (%d vCPUs, preset %d): ~%s a %s",
                format_duration_human(total_duracao_restante),
                cpu_count,
                config.preset,
                format_duration_human(est_min),
                format_duration_human(est_max),
            )
            log.info("  (A estimativa se recalibra automaticamente com o ritmo real ponderado após o 1º episódio.)")

        tempos_reais_ep: list[float] = []
        tempo_ponderado_acum = 0.0
        peso_concluido_acum = 0.0
        peso_restante_total = sum(peso_por_rel.values())
        eps_pendentes_faltando = eps_restantes_init

        for idx, (video_path, rel_origem) in enumerate(videos, start=1):
            rel_origem_str = rel_origem.as_posix()
            log.info("  [%d/%d] Episódio: %s", idx, len(videos), rel_origem_str)
            ep_key = _checkpoint_key(rel_origem)
            ck_loaded = checkpoints_cache.get(rel_origem)

            if ck_loaded is not None:
                bin_path, meta_ck_path, payload = ck_loaded
                ep_report_dict = payload["report"]
                log.info(
                    "  [%d/%d] RETOMADO DO CHECKPOINT: %s (economia: %s | %.2f%%)",
                    idx,
                    len(videos),
                    rel_origem_str,
                    format_bytes(int(ep_report_dict["ganho_bytes"])),
                    float(ep_report_dict["ganho_percent"]),
                )
                # Libera imediatamente o vídeo original extraído (já existe salvo no checkpoint).
                video_path.unlink(missing_ok=True)
                episodios_reports.append(ep_report_dict)
                checkpoint_refs.append(
                    (
                        bin_path,
                        meta_ck_path,
                        str(payload["checkpoint_sha256"]),
                        str(ep_report_dict["arquivo_relativo_saida"]),
                    )
                )
                continue

            t_ep_inicio = time.monotonic()
            ep_out_dir = encode_tmp_dir / ep_key
            chosen_path, ep_report = processar_episodio(
                input_path=video_path,
                rel_origem=rel_origem,
                output_dir=ep_out_dir,
                temp_dir=encode_tmp_dir / f"{ep_key}_tmp",
                config=config,
                rel_saida_override=rel_saida_map[rel_origem],
                logger=log,
                crf_search_runner=crf_search_runner,
                ffmpeg_runner=ffmpeg_runner,
                probe_fn=probe_fn,
            )

            # Salva imediatamente o episódio escolhido criptografado no checkpoint do Drive.
            ck_bin_path = checkpoint_anime / f"{ep_key}.bin.gpg"
            ck_meta_path = checkpoint_anime / f"{ep_key}.ep.json"
            ck_size, ck_sha = criptografar_arquivo_para_checkpoint(chosen_path, ck_bin_path, passphrase)

            ep_report_dict = ep_report.to_dict()
            _atomic_write_json(
                ck_meta_path,
                {
                    "arquivo_relativo_origem": rel_origem_str,
                    "checkpoint_sha256": ck_sha,
                    "checkpoint_size_bytes": ck_size,
                    "report": ep_report_dict,
                },
            )

            # Libera imediatamente os temporários e o vídeo original extraído do disco do Colab.
            shutil.rmtree(ep_out_dir, ignore_errors=True)
            shutil.rmtree(encode_tmp_dir / f"{ep_key}_tmp", ignore_errors=True)
            video_path.unlink(missing_ok=True)

            duracao_ep_real = time.monotonic() - t_ep_inicio
            tempos_reais_ep.append(duracao_ep_real)
            eps_pendentes_faltando = max(0, eps_pendentes_faltando - 1)

            peso_ep = peso_por_rel.get(rel_origem, 0.0)
            if peso_ep > 0:
                tempo_ponderado_acum += duracao_ep_real
                peso_concluido_acum += peso_ep
                peso_restante_total = max(0.0, peso_restante_total - peso_ep)

            eta_info = ""
            if eps_pendentes_faltando > 0:
                if peso_concluido_acum > 0 and peso_restante_total > 0:
                    eta_seg = (tempo_ponderado_acum / peso_concluido_acum) * peso_restante_total
                    eta_info = (
                        f" | faltam {eps_pendentes_faltando} ep(s) "
                        f"(~{format_duration_human(eta_seg)} ponderado)"
                    )
                else:
                    media_ep = sum(tempos_reais_ep) / len(tempos_reais_ep)
                    eta_info = (
                        f" | ritmo real: ~{format_duration_human(media_ep)}/ep -> "
                        f"faltam {eps_pendentes_faltando} ep(s) (~{format_duration_human(media_ep * eps_pendentes_faltando)})"
                    )

            log.info(
                "  [%d/%d] Checkpoint salvo (%s): %s (%s -> %s | ganho: %s / %.2f%%)%s",
                idx,
                len(videos),
                format_duration_human(duracao_ep_real),
                rel_origem_str,
                format_bytes(ep_report.tamanho_original_bytes),
                format_bytes(ep_report.tamanho_final_bytes),
                format_bytes(ep_report.ganho_bytes),
                ep_report.ganho_percent,
                eta_info,
            )
            episodios_reports.append(ep_report_dict)
            checkpoint_refs.append((ck_bin_path, ck_meta_path, ck_sha, ep_report.arquivo_relativo_saida))

        # Consolida métricas e avisos do anime inteiro (e por subpasta).
        bytes_videos_orig = sum(int(ep["tamanho_original_bytes"]) for ep in episodios_reports)
        bytes_videos_final = sum(int(ep["tamanho_final_bytes"]) for ep in episodios_reports)
        total_conteudo_orig = bytes_videos_orig + bytes_nao_videos
        total_conteudo_final = bytes_videos_final + bytes_nao_videos
        ganho_conteudo_bytes = total_conteudo_orig - total_conteudo_final
        ganho_conteudo_pct = (
            round((ganho_conteudo_bytes / total_conteudo_orig) * 100.0, 2)
            if total_conteudo_orig > 0
            else 0.0
        )

        video_av1_count = sum(1 for ep in episodios_reports if ep["acao_video"] == "av1" and ep["reencodado"])
        reencodados_count = sum(1 for ep in episodios_reports if ep["reencodado"])
        nao_compensaram_eps = [ep for ep in episodios_reports if ep["nao_compensou"]]

        avisos_consolidados: list[str] = []
        for ep in episodios_reports:
            if ep["nao_compensou"]:
                avisos_consolidados.append(
                    f"{ep['arquivo_relativo_origem']}: NÃO COMPENSOU — {ep['motivo_nao_compensou']}"
                )
            for av in ep.get("avisos") or []:
                if not (ep["nao_compensou"] and av == ep["motivo_nao_compensou"]):
                    avisos_consolidados.append(f"{ep['arquivo_relativo_origem']}: {av}")

        resumo_episodios = {
            "total": len(episodios_reports),
            "reencodados": reencodados_count,
            "video_av1": video_av1_count,
            "video_copiado_ou_mantido": len(episodios_reports) - video_av1_count,
            "nao_compensaram": len(nao_compensaram_eps),
        }
        resumo_subpastas = _gerar_resumo_subpastas(episodios_reports)

        motivo_tar_nc: str | None = None
        if reencodados_count == 0:
            motivo_tar_nc = (
                "Nenhum episódio obteve redução de tamanho após análise (busca VMAF / áudio)."
            )
        elif ganho_conteudo_bytes <= 0 or ganho_conteudo_pct < config.min_tar_saving_percent:
            motivo_tar_nc = (
                f"Economia total do conteúdo ({format_bytes(ganho_conteudo_bytes)} / {ganho_conteudo_pct:.2f}%) "
                f"ficou abaixo do ganho mínimo configurado ({config.min_tar_saving_percent:g}%)."
            )

        if motivo_tar_nc is not None:
            log.warning("NÃO COMPENSOU '.tar' '%s': %s", nome_base, motivo_tar_nc)
            if destino_gpg.exists() and force:
                destino_gpg.unlink(missing_ok=True)
                destino_meta.unlink(missing_ok=True)
            nc_payload = {
                "versao_schema": META_SCHEMA_VERSION,
                "nome_pasta": pasta_raiz.name,
                "arquivo_original": tar_gpg_path.name,
                "tar_original_bytes": tar_orig_bytes,
                "conteudo_original_bytes": total_conteudo_orig,
                "conteudo_simulado_final_bytes": total_conteudo_final,
                "ganho_conteudo_bytes": ganho_conteudo_bytes,
                "ganho_conteudo_percent": ganho_conteudo_pct,
                "motivo_nao_compensou": motivo_tar_nc,
                "resumo_episodios": resumo_episodios,
                "resumo_subpastas": resumo_subpastas,
                "avisos_nao_compensou": avisos_consolidados,
                "episodios": episodios_reports,
                "avaliado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            _atomic_write_json(destino_nc, nc_payload)
            shutil.rmtree(checkpoint_anime, ignore_errors=True)
            return TarResult(
                nome_base=nome_base,
                arquivo_origem=tar_gpg_path,
                status=TarStatus.NAO_COMPENSOU,
                tar_original_bytes=tar_orig_bytes,
                arquivo_relatorio=destino_nc,
                motivo=motivo_tar_nc,
                avisos=avisos_consolidados,
            )

        # Remonta a pasta final: copia auxiliares, remove origem/ para liberar disco e só então descriptografa checkpoints.
        pasta_montagem = montagem_dir / pasta_raiz.name
        pasta_montagem.mkdir(parents=True, exist_ok=True)

        for src_aux, rel_aux in nao_videos:
            dst_aux = pasta_montagem / rel_aux
            dst_aux.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_aux, dst_aux, follow_symlinks=False)

        shutil.rmtree(extracao_dir, ignore_errors=True)

        for bin_gpg, meta_ck_path, expected_sha, rel_saida_str in checkpoint_refs:
            dst_ep = pasta_montagem / rel_saida_str
            descriptografar_arquivo_de_checkpoint(
                bin_gpg,
                dst_ep,
                passphrase,
                expected_sha256=expected_sha,
                meta_checkpoint_path=meta_ck_path,
                remover_se_corrompido=True,
            )

        log.info("Empacotando e criptografando resultado final em '%s'...", destino_gpg.name)
        tar_final_bytes, sha256_final, md5_final = empacotar_e_criptografar_pasta(
            pasta_montagem,
            destino_gpg,
            passphrase,
        )

        ganho_tar_bytes = tar_orig_bytes - tar_final_bytes
        ganho_tar_pct = round((ganho_tar_bytes / tar_orig_bytes) * 100.0, 2) if tar_orig_bytes > 0 else 0.0

        # Verificação final real de tamanho do .tar.gpg resultante!
        if ganho_tar_bytes <= 0 or ganho_tar_pct < config.min_tar_saving_percent:
            destino_gpg.unlink(missing_ok=True)
            motivo_final = (
                f"Tamanho final do .tar.gpg ({format_bytes(tar_final_bytes)}) não trouxe ganho "
                f"suficiente sobre o .tar.gpg original ({format_bytes(tar_orig_bytes)}): "
                f"{format_bytes(ganho_tar_bytes)} ({ganho_tar_pct:.2f}% < {config.min_tar_saving_percent:g}%)."
            )
            log.warning("NÃO COMPENSOU '.tar' '%s': %s", nome_base, motivo_final)
            nc_payload = {
                "versao_schema": META_SCHEMA_VERSION,
                "nome_pasta": pasta_raiz.name,
                "arquivo_original": tar_gpg_path.name,
                "tar_original_bytes": tar_orig_bytes,
                "tar_simulado_final_bytes": tar_final_bytes,
                "ganho_tar_bytes": ganho_tar_bytes,
                "ganho_tar_percent": ganho_tar_pct,
                "motivo_nao_compensou": motivo_final,
                "resumo_episodios": resumo_episodios,
                "resumo_subpastas": resumo_subpastas,
                "avisos_nao_compensou": avisos_consolidados,
                "episodios": episodios_reports,
                "avaliado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            _atomic_write_json(destino_nc, nc_payload)
            shutil.rmtree(checkpoint_anime, ignore_errors=True)
            return TarResult(
                nome_base=nome_base,
                arquivo_origem=tar_gpg_path,
                status=TarStatus.NAO_COMPENSOU,
                tar_original_bytes=tar_orig_bytes,
                arquivo_relatorio=destino_nc,
                motivo=motivo_final,
                avisos=avisos_consolidados,
            )

        if destino_nc.exists():
            destino_nc.unlink(missing_ok=True)

        meta_payload = {
            "versao_schema": META_SCHEMA_VERSION,
            "nome_pasta": pasta_raiz.name,
            "arquivo_criptografado": destino_gpg.name,
            "arquivo_original": tar_gpg_path.name,
            "tamanho_original_bytes": total_conteudo_final,
            "total_arquivos": len(videos) + len(nao_videos),
            "tamanho_criptografado_bytes": tar_final_bytes,
            "sha256_criptografado": sha256_final,
            "md5_criptografado": md5_final,
            "algoritmo_criptografia": ENCRYPTION_ALGORITHM,
            "criado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
            "relatorio_reencode": {
                "tar_original_bytes": tar_orig_bytes,
                "tar_reencodado_bytes": tar_final_bytes,
                "ganho_tar_bytes": ganho_tar_bytes,
                "ganho_tar_percent": ganho_tar_pct,
                "conteudo_original_bytes": total_conteudo_orig,
                "conteudo_final_bytes": total_conteudo_final,
                "ganho_conteudo_bytes": ganho_conteudo_bytes,
                "ganho_conteudo_percent": ganho_conteudo_pct,
                "parametros": {
                    "motor_busca_crf": "nativo_vmaf_harmonico_pior_amostra",
                    "encoder_video": "libsvtav1",
                    "pix_fmt": config.pix_fmt,
                    "preset": config.preset,
                    "min_vmaf": config.min_vmaf,
                    "min_vmaf_p5": config.min_vmaf_p5,
                    "min_crf": config.min_crf,
                    "max_crf": config.max_crf,
                    "svt_params": config.svt_params,
                    "sample_percent": config.sample_percent,
                    "sample_duration_sec": config.sample_duration_sec,
                    "min_samples": config.min_samples,
                    "max_samples": config.max_samples,
                    "vmaf_model": config.vmaf_model or "auto (vmaf_v0.6.1 / vmaf_4k_v0.6.1)",
                    "max_encoded_percent": config.max_encoded_percent,
                    "audio_bitrate_stereo_kbps": config.audio_bitrate_stereo_kbps,
                    "audio_bitrate_surround_kbps": config.audio_bitrate_surround_kbps,
                    "min_tar_saving_percent": config.min_tar_saving_percent,
                },
                "resumo_episodios": resumo_episodios,
                "resumo_subpastas": resumo_subpastas,
                "avisos_nao_compensou": avisos_consolidados,
                "episodios": episodios_reports,
            },
        }
        _atomic_write_json(destino_meta, meta_payload)
        shutil.rmtree(checkpoint_anime, ignore_errors=True)

        log.info(
            "CONCLUÍDO '%s': %s -> %s (GANHO: %s | %.2f%%)",
            nome_base,
            format_bytes(tar_orig_bytes),
            format_bytes(tar_final_bytes),
            format_bytes(ganho_tar_bytes),
            ganho_tar_pct,
        )
        return TarResult(
            nome_base=nome_base,
            arquivo_origem=tar_gpg_path,
            status=TarStatus.REENCODADO,
            tar_original_bytes=tar_orig_bytes,
            tar_reencodado_bytes=tar_final_bytes,
            ganho_tar_bytes=ganho_tar_bytes,
            ganho_tar_percent=ganho_tar_pct,
            arquivo_saida_gpg=destino_gpg,
            arquivo_relatorio=destino_meta,
            motivo="Reencodado e salvo em Animes/reencodados com sucesso.",
            avisos=avisos_consolidados,
        )

    finally:
        shutil.rmtree(work_anime, ignore_errors=True)


def executar_reencode_lote(
    dir_entrada: Path,
    dir_saida: Path,
    dir_checkpoint: Path,
    dir_trabalho: Path,
    passphrase: str | None,
    config: EncodeConfig,
    *,
    apenas: list[str] | None = None,
    force: bool = False,
    dry_run: bool = False,
    logger: logging.Logger | None = None,
    crf_search_runner: Callable[[Path, EncodeConfig, Path], CrfSearchResult] | None = None,
    ffmpeg_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    probe_fn: Callable[[Path], MediaInfo] = probe_media,
) -> ReencodeBatchSummary:
    """Processa todos os .tar.gpg em dir_entrada (Animes/original) um a um."""
    log = logger or logging.getLogger("reencoding_animes.reencoder")
    summary = ReencodeBatchSummary()

    if not dir_entrada.is_dir():
        raise FileNotFoundError(f"Pasta de entrada não encontrada: '{dir_entrada}'.")

    if not dry_run:
        verificar_dependencias_reencode()
        if not passphrase:
            raise RuntimeError("Passphrase obrigatória fora do modo --dry-run.")

    tars = sorted(
        (p for p in dir_entrada.iterdir() if p.is_file() and p.name.endswith(".tar.gpg")),
        key=lambda p: p.name.lower(),
    )

    if apenas:
        filtros = {
            f.strip().removesuffix(".tar.gpg").removesuffix(".tar").lower()
            for f in apenas
            if f.strip()
        }
        tars = [p for p in tars if p.name[: -len(".tar.gpg")].lower() in filtros]

    if not tars:
        log.info("Nenhum arquivo .tar.gpg encontrado em '%s'. Nada a processar.", dir_entrada)
        return summary

    dir_saida.mkdir(parents=True, exist_ok=True)
    total = len(tars)

    for idx, tar_path in enumerate(tars, start=1):
        nome_base = tar_path.name[: -len(".tar.gpg")]
        log.info("=" * 60)
        log.info("[%d/%d] Processando '%s' (%s)", idx, total, tar_path.name, format_bytes(tar_path.stat().st_size))

        if dry_run:
            destino_gpg = dir_saida / f"{nome_base}.tar.gpg"
            destino_meta = dir_saida / f"{nome_base}.meta.json"
            destino_nc = dir_saida / f"{nome_base}.nao_compensou.json"
            if not force and ((destino_gpg.is_file() and destino_meta.is_file()) or destino_nc.is_file()):
                log.info("[%d/%d] [DRY-RUN] PULARIA '%s' (já processado).", idx, total, nome_base)
                summary.resultados.append(
                    TarResult(
                        nome_base=nome_base,
                        arquivo_origem=tar_path,
                        status=TarStatus.PULADO,
                        tar_original_bytes=tar_path.stat().st_size,
                        motivo="Simulação: já processado.",
                    )
                )
            else:
                ck_exists = (dir_checkpoint / nome_base).is_dir() and any((dir_checkpoint / nome_base).glob("*.ep.json"))
                acao = "RETOMARIA DO CHECKPOINT E REENCODARIA" if ck_exists else "REENCODARIA"
                log.info(
                    "[%d/%d] [DRY-RUN] %s '%s' -> '%s'",
                    idx,
                    total,
                    acao,
                    tar_path.name,
                    destino_gpg,
                )
                summary.resultados.append(
                    TarResult(
                        nome_base=nome_base,
                        arquivo_origem=tar_path,
                        status=TarStatus.SIMULADO,
                        tar_original_bytes=tar_path.stat().st_size,
                        motivo=f"Simulação: {acao.lower()}.",
                    )
                )
            continue

        try:
            assert passphrase is not None
            res = processar_tar_anime(
                tar_gpg_path=tar_path,
                dir_saida=dir_saida,
                dir_checkpoint=dir_checkpoint,
                dir_trabalho=dir_trabalho,
                passphrase=passphrase,
                config=config,
                force=force,
                logger=log,
                crf_search_runner=crf_search_runner,
                ffmpeg_runner=ffmpeg_runner,
                probe_fn=probe_fn,
            )
            summary.resultados.append(res)
            json_rel, md_rel = atualizar_relatorio_consolidado(dir_saida)
            summary.relatorio_json = json_rel
            summary.relatorio_md = md_rel
        except Exception as exc:
            msg = f"Erro ao processar '{tar_path.name}': {exc}"
            log.error("[%d/%d] %s", idx, total, msg)
            summary.resultados.append(
                TarResult(
                    nome_base=nome_base,
                    arquivo_origem=tar_path,
                    status=TarStatus.ERRO,
                    tar_original_bytes=tar_path.stat().st_size,
                    motivo=msg,
                )
            )

    return summary
