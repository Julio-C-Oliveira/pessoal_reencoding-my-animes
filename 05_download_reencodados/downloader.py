"""Lógica do Módulo 05: lista animes reencodados no Google Drive e baixa em streaming (1 episódio ou todos)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Any, Callable

DOWNLOAD_CHUNK_SIZE = 256 * 1024  # 256 KiB (responde rápido à parada antecipada)
EXTRACT_CHUNK_SIZE = 1024 * 1024  # 1 MiB


@dataclass(frozen=True)
class RemoteAnime:
    """Representa um arquivo .tar.gpg reencodado disponível no Google Drive."""

    nome_base: str
    arquivo_tar: str
    drive_file_id: str
    size_bytes: int
    md5_checksum: str
    modified_time: str | None = None
    meta_file_id: str | None = None


@dataclass(frozen=True)
class EpisodeInfo:
    """Metadados de um episódio listados no .meta.json gerado pelo Módulo 03."""

    indice: int
    caminho_relativo: str
    tamanho_bytes: int | None = None
    caminho_relativo_origem: str | None = None
    tamanho_original_bytes: int | None = None
    acao_video: str | None = None
    codec_video_antes: str | None = None
    codec_video: str | None = None
    crf: float | None = None
    vmaf: float | None = None
    vmaf_pior_amostra: float | None = None
    vmaf_medio: float | None = None
    vmaf_p5: float | None = None
    ganho_percent: float | None = None


@dataclass(frozen=True)
class AnimeDetails:
    """Detalhes do anime obtidos a partir do .meta.json remoto (quando disponível)."""

    anime: RemoteAnime
    nome_pasta: str
    arquivo_original: str | None = None
    sha256_esperado: str | None = None
    ganho_tar_percent: float | None = None
    episodios: list[EpisodeInfo] = field(default_factory=list)
    meta_raw: dict[str, Any] | None = None


@dataclass
class DownloadResult:
    """Resumo do download e extração em streaming."""

    anime: RemoteAnime
    modo: str  # "episodio" ou "todos"
    pasta_destino: Path
    arquivos_extraidos: list[Path] = field(default_factory=list)
    arquivos_pulados: list[Path] = field(default_factory=list)
    bytes_baixados: int = 0
    bytes_totais_tar: int = 0
    interrompido_antecipadamente: bool = False
    integridade_verificada: bool = False
    episodio_alvo: str | None = None


@dataclass
class ComparisonResult:
    """Resumo do download comparativo (episódio original + episódio reencodado)."""

    anime_reencodado: RemoteAnime
    anime_original: RemoteAnime
    pasta_comparacao: Path
    resultado_original: DownloadResult
    resultado_reencodado: DownloadResult
    episodio_info: EpisodeInfo | None = None

    @property
    def arquivo_original(self) -> Path | None:
        arquivos = self.resultado_original.arquivos_extraidos or self.resultado_original.arquivos_pulados
        return arquivos[0] if arquivos else None

    @property
    def arquivo_reencodado(self) -> Path | None:
        arquivos = self.resultado_reencodado.arquivos_extraidos or self.resultado_reencodado.arquivos_pulados
        return arquivos[0] if arquivos else None


def format_bytes(num_bytes: int) -> str:
    """Formata bytes em unidade legível (B, KB, MB, GB, TB)."""
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def verificar_dependencia_gpg() -> None:
    """Garante que o binário 'gpg' está disponível no PATH."""
    if shutil.which("gpg") is None:
        raise RuntimeError(
            "Dependência externa 'gpg' não encontrada no PATH. Instale o GnuPG (ex.: apt install gnupg)."
        )


def listar_animes_reencodados(
    client: Any,
    pasta_remota: list[str],
) -> tuple[str | None, list[RemoteAnime]]:
    """Lista todos os pacotes .tar.gpg disponíveis na pasta remota (ex.: Animes/reencodados)."""
    folder_id = client.find_folder_path(pasta_remota)
    if folder_id is None:
        return None, []

    itens = client.list_items_in_folder(folder_id)
    metas_por_base: dict[str, str] = {}
    tars_raw: list[dict[str, Any]] = []

    for item in itens:
        name = str(item.get("name") or "")
        if name.endswith(".meta.json"):
            base = name[: -len(".meta.json")]
            metas_por_base[base] = str(item["id"])
        elif name.endswith(".tar.gpg"):
            tars_raw.append(item)

    animes: list[RemoteAnime] = []
    for item in sorted(tars_raw, key=lambda x: str(x.get("name") or "").lower()):
        nome_arquivo = str(item["name"])
        nome_base = nome_arquivo[: -len(".tar.gpg")]
        raw_size = item.get("size")
        size_bytes = int(raw_size) if raw_size is not None else 0
        animes.append(
            RemoteAnime(
                nome_base=nome_base,
                arquivo_tar=nome_arquivo,
                drive_file_id=str(item["id"]),
                size_bytes=size_bytes,
                md5_checksum=str(item.get("md5Checksum") or "").lower(),
                modified_time=str(item["modifiedTime"]) if item.get("modifiedTime") else None,
                meta_file_id=metas_por_base.get(nome_base),
            )
        )

    return folder_id, animes


def buscar_anime_original(
    client: Any,
    pasta_original: list[str],
    nome_arquivo_tar: str,
) -> RemoteAnime | None:
    """Localiza o .tar.gpg original correspondente em Animes/original no Google Drive."""
    folder_id = client.find_folder_path(pasta_original)
    if folder_id is None:
        return None

    item = client.find_item_in_folder(nome_arquivo_tar, folder_id)
    if item is None:
        return None

    nome_arquivo = str(item.get("name") or nome_arquivo_tar)
    nome_base = nome_arquivo[:-len(".tar.gpg")] if nome_arquivo.endswith(".tar.gpg") else nome_arquivo
    raw_size = item.get("size")
    size_bytes = int(raw_size) if raw_size is not None else 0
    return RemoteAnime(
        nome_base=nome_base,
        arquivo_tar=nome_arquivo,
        drive_file_id=str(item["id"]),
        size_bytes=size_bytes,
        md5_checksum=str(item.get("md5Checksum") or "").lower(),
        modified_time=str(item["modifiedTime"]) if item.get("modifiedTime") else None,
        meta_file_id=None,
    )


def _normalizar_rel_posix(raw: str) -> str:
    cleaned = raw.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    return cleaned


def carregar_detalhes_anime(
    client: Any,
    anime: RemoteAnime,
    *,
    logger: logging.Logger | None = None,
) -> AnimeDetails:
    """Baixa o .meta.json (se existir) para listar os episódios antes de baixar o .tar.gpg."""
    log = logger or logging.getLogger("reencoding_animes.download")
    if not anime.meta_file_id:
        return AnimeDetails(anime=anime, nome_pasta=anime.nome_base)

    try:
        raw_bytes = client.download_bytes(anime.meta_file_id)
        meta = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(meta, dict):
            return AnimeDetails(anime=anime, nome_pasta=anime.nome_base)
    except Exception as exc:
        log.warning("Não foi possível ler '%s.meta.json': %s", anime.nome_base, exc)
        return AnimeDetails(anime=anime, nome_pasta=anime.nome_base)

    nome_pasta = str(meta.get("nome_pasta") or anime.nome_base)
    arq_orig_raw = meta.get("arquivo_original")
    arquivo_original = (
        str(arq_orig_raw).strip()
        if isinstance(arq_orig_raw, str) and arq_orig_raw.strip()
        else anime.arquivo_tar
    )
    sha256_raw = meta.get("sha256_criptografado")
    sha256_esperado = str(sha256_raw).lower() if isinstance(sha256_raw, str) and sha256_raw else None

    rel = meta.get("relatorio_reencode")
    ganho_tar_percent: float | None = None
    episodios: list[EpisodeInfo] = []

    if isinstance(rel, dict):
        if rel.get("ganho_tar_percent") is not None:
            try:
                ganho_tar_percent = float(rel["ganho_tar_percent"])
            except (TypeError, ValueError):
                pass

        raw_eps = rel.get("episodios") or []
        if isinstance(raw_eps, list):
            for idx, ep in enumerate(raw_eps, start=1):
                if not isinstance(ep, dict):
                    continue
                rel_saida = ep.get("arquivo_relativo_saida") or ep.get("arquivo_relativo_origem")
                if not isinstance(rel_saida, str) or not rel_saida.strip():
                    continue
                rel_orig_raw = ep.get("arquivo_relativo_origem")
                rel_origem = (
                    _normalizar_rel_posix(rel_orig_raw)
                    if isinstance(rel_orig_raw, str) and rel_orig_raw.strip()
                    else _normalizar_rel_posix(rel_saida)
                )
                tam = ep.get("tamanho_final_bytes")
                tam_orig = ep.get("tamanho_original_bytes")
                crf = ep.get("crf_escolhido")
                vmaf_pior = ep.get("vmaf_pior_amostra_harmonico")
                vmaf_med = ep.get("vmaf_medio")
                vmaf_p5 = ep.get("vmaf_p5")
                vmaf = ep.get("vmaf_estimado")
                if vmaf is None:
                    vmaf = vmaf_pior
                ganho = ep.get("ganho_percent")
                episodios.append(
                    EpisodeInfo(
                        indice=idx,
                        caminho_relativo=_normalizar_rel_posix(rel_saida),
                        tamanho_bytes=int(tam) if isinstance(tam, (int, float)) else None,
                        caminho_relativo_origem=rel_origem,
                        tamanho_original_bytes=int(tam_orig) if isinstance(tam_orig, (int, float)) else None,
                        acao_video=str(ep["acao_video"]) if ep.get("acao_video") else None,
                        codec_video_antes=str(ep["codec_video_antes"]) if ep.get("codec_video_antes") else None,
                        codec_video=str(ep["codec_video_depois"]) if ep.get("codec_video_depois") else None,
                        crf=float(crf) if isinstance(crf, (int, float)) else None,
                        vmaf=float(vmaf) if isinstance(vmaf, (int, float)) else None,
                        vmaf_pior_amostra=float(vmaf_pior) if isinstance(vmaf_pior, (int, float)) else None,
                        vmaf_medio=float(vmaf_med) if isinstance(vmaf_med, (int, float)) else None,
                        vmaf_p5=float(vmaf_p5) if isinstance(vmaf_p5, (int, float)) else None,
                        ganho_percent=float(ganho) if isinstance(ganho, (int, float)) else None,
                    )
                )

    return AnimeDetails(
        anime=anime,
        nome_pasta=nome_pasta,
        arquivo_original=arquivo_original,
        sha256_esperado=sha256_esperado,
        ganho_tar_percent=ganho_tar_percent,
        episodios=episodios,
        meta_raw=meta,
    )


def _extrair_caminho_seguro(member_name: str, root_prefix: str | None) -> Path | None:
    """Converte o caminho de um membro do tar em Path relativo seguro (bloqueia path traversal)."""
    cleaned = _normalizar_rel_posix(member_name)
    if not cleaned:
        return None

    parts = [p for p in PurePosixPath(cleaned).parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None

    if root_prefix is not None and parts[0] == root_prefix:
        parts = parts[1:]

    if not parts:
        return None

    return Path(*parts)


def _episodio_combina(
    rel_member_posix: str,
    alvo: str,
    *,
    match_substring: bool = False,
) -> bool:
    """Verifica se o caminho relativo de um membro do tar corresponde ao episódio desejado."""
    member_norm = _normalizar_rel_posix(rel_member_posix)
    alvo_norm = _normalizar_rel_posix(alvo)
    if not member_norm or not alvo_norm:
        return False

    member_low = member_norm.lower()
    alvo_low = alvo_norm.lower()

    if member_low == alvo_low:
        return True

    # Se o usuário passou apenas o nome do arquivo (sem subpasta), compara também o basename.
    if "/" not in alvo_low and PurePosixPath(member_low).name == alvo_low:
        return True

    if match_substring and alvo_low in member_low:
        return True

    return False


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


def _escrever_membro_atomico(
    src_stream: IO[bytes],
    destino_file: Path,
    expected_size: int,
) -> int:
    """Extrai um arquivo do stream tar para arquivo temporário no mesmo diretório e faz os.replace."""
    destino_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=destino_file.parent,
        prefix=f".{destino_file.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    written = 0
    try:
        with os.fdopen(fd, "wb") as out_handle:
            while True:
                chunk = src_stream.read(EXTRACT_CHUNK_SIZE)
                if not chunk:
                    break
                out_handle.write(chunk)
                written += len(chunk)
            out_handle.flush()
        if written != expected_size:
            raise RuntimeError(
                f"Extração incompleta de '{destino_file.name}': "
                f"esperado {expected_size} B, gravado {written} B."
            )
        os.replace(tmp_path, destino_file)
        return written
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _aplicar_sufixo_arquivo(rel_path: Path, sufixo: str | None) -> Path:
    if not sufixo:
        return rel_path
    return rel_path.with_name(f"{rel_path.stem}{sufixo}{rel_path.suffix}")


def baixar_e_extrair_streaming(
    client: Any,
    detalhes: AnimeDetails,
    dir_destino: Path,
    passphrase: str,
    *,
    episodio_alvo: str | None = None,
    episodio_tamanho_esperado: int | None = None,
    match_substring: bool = False,
    subpasta_destino_extra: str | None = None,
    sufixo_nome_arquivo: str | None = None,
    force: bool = False,
    logger: logging.Logger | None = None,
    on_download_progress: Callable[[int, int], None] | None = None,
) -> DownloadResult:
    """Baixa .tar.gpg em streaming do Google Drive -> gpg --decrypt -> tarfile (sem salvar .tar.gpg).

    - Se episodio_alvo for None: extrai todos os arquivos e valida GPG MDC + tamanho + MD5/SHA-256.
    - Se episodio_alvo for informado: interrompe o download assim que o episódio for extraído.
    """
    log = logger or logging.getLogger("reencoding_animes.download")
    verificar_dependencia_gpg()

    anime = detalhes.anime
    modo = "episodio" if episodio_alvo is not None else "todos"
    destino_anime = dir_destino / anime.nome_base
    if subpasta_destino_extra:
        destino_anime = destino_anime / subpasta_destino_extra
    destino_anime_resolved = destino_anime.resolve(strict=False)

    # Atalho: se é 1 episódio conhecido e já existe íntegro no disco local (sem --force), evita baixar!
    if episodio_alvo is not None and not match_substring and not force:
        alvo_rel = _extrair_caminho_seguro(episodio_alvo, root_prefix=None)
        if alvo_rel is not None:
            alvo_rel_com_sufixo = _aplicar_sufixo_arquivo(alvo_rel, sufixo_nome_arquivo)
            candidato_local = destino_anime / alvo_rel_com_sufixo
            if candidato_local.is_file():
                tam_local = candidato_local.stat().st_size
                if episodio_tamanho_esperado is None or tam_local == episodio_tamanho_esperado:
                    log.info(
                        "Episódio já existe localmente em '%s' (%s). Use --force para baixar novamente.",
                        candidato_local,
                        format_bytes(tam_local),
                    )
                    return DownloadResult(
                        anime=anime,
                        modo=modo,
                        pasta_destino=destino_anime,
                        arquivos_pulados=[candidato_local],
                        bytes_baixados=0,
                        bytes_totais_tar=anime.size_bytes,
                        interrompido_antecipadamente=False,
                        integridade_verificada=True,
                        episodio_alvo=episodio_alvo,
                    )

    destino_anime.mkdir(parents=True, exist_ok=True)

    r_fd, w_fd = os.pipe()
    gpg_proc: subprocess.Popen[bytes] | None = None
    gpg_stderr_chunks: list[bytes] = []
    stderr_thread: threading.Thread | None = None
    feeder_thread: threading.Thread | None = None

    stop_event = threading.Event()
    md5_hasher = hashlib.md5()
    sha256_hasher = hashlib.sha256()
    bytes_baixados = 0
    feeder_error: list[BaseException | None] = [None]

    arquivos_extraidos: list[Path] = []
    arquivos_pulados: list[Path] = []
    encontrou_alvo = False
    interrompido_antecipadamente = False

    inicio = time.monotonic()
    ultimo_marco_pct = -1
    ultimo_log_ts = inicio

    def _log_progresso_padrao(baixado: int, total: int) -> None:
        nonlocal ultimo_marco_pct, ultimo_log_ts
        now = time.monotonic()
        elapsed = max(0.001, now - inicio)
        vel = baixado / elapsed
        if total > 0:
            pct = min(100, int((baixado * 100) // total))
            marco = (pct // 10) * 10
            if marco > ultimo_marco_pct or (now - ultimo_log_ts >= 10.0):
                ultimo_marco_pct = max(ultimo_marco_pct, marco)
                ultimo_log_ts = now
                log.info(
                    "  Stream '%s': %d%% (%s / %s | %s/s)",
                    anime.arquivo_tar,
                    pct,
                    format_bytes(baixado),
                    format_bytes(total),
                    format_bytes(int(vel)),
                )
        elif now - ultimo_log_ts >= 10.0:
            ultimo_log_ts = now
            log.info(
                "  Stream '%s': %s baixados (%s/s)",
                anime.arquivo_tar,
                format_bytes(baixado),
                format_bytes(int(vel)),
            )

    progress_cb = on_download_progress or _log_progresso_padrao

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

        stderr_thread = threading.Thread(
            target=_drain_stream,
            args=(gpg_proc.stderr, gpg_stderr_chunks),
            daemon=True,
        )
        stderr_thread.start()

        def _feed_gpg_stdin() -> None:
            nonlocal bytes_baixados
            assert gpg_proc is not None and gpg_proc.stdin is not None
            try:
                for chunk in client.iter_download_chunks(
                    anime.drive_file_id,
                    total_size=anime.size_bytes or None,
                    chunk_size=DOWNLOAD_CHUNK_SIZE,
                    stop_event=stop_event,
                ):
                    if stop_event.is_set():
                        break
                    md5_hasher.update(chunk)
                    sha256_hasher.update(chunk)
                    bytes_baixados += len(chunk)
                    progress_cb(bytes_baixados, anime.size_bytes)
                    try:
                        gpg_proc.stdin.write(chunk)
                    except (BrokenPipeError, OSError):
                        # gpg fechou stdin (ex.: parada antecipada ou senha incorreta).
                        break
            except BaseException as exc:
                if not stop_event.is_set():
                    feeder_error[0] = exc
            finally:
                try:
                    gpg_proc.stdin.close()
                except OSError:
                    pass

        feeder_thread = threading.Thread(target=_feed_gpg_stdin, daemon=True)
        feeder_thread.start()

        assert gpg_proc.stdout is not None
        root_prefix: str | None = None
        primeiro_membro = True
        tar_error: Exception | None = None

        try:
            with tarfile.open(fileobj=gpg_proc.stdout, mode="r|") as tar:
                for member in tar:
                    cleaned_raw = _normalizar_rel_posix(member.name)
                    raw_parts = [p for p in PurePosixPath(cleaned_raw).parts if p not in ("", ".")]
                    if primeiro_membro and raw_parts:
                        primeiro_membro = False
                        if member.isdir() and len(raw_parts) == 1:
                            root_prefix = raw_parts[0]
                        elif len(raw_parts) > 1 and raw_parts[0] in {detalhes.nome_pasta, anime.nome_base}:
                            root_prefix = raw_parts[0]

                    rel_path = _extrair_caminho_seguro(member.name, root_prefix=root_prefix)
                    if rel_path is None:
                        continue

                    rel_destino = (
                        _aplicar_sufixo_arquivo(rel_path, sufixo_nome_arquivo)
                        if (modo == "episodio" and sufixo_nome_arquivo)
                        else rel_path
                    )
                    target_path = destino_anime / rel_destino
                    target_resolved = target_path.resolve(strict=False)
                    if destino_anime_resolved not in target_resolved.parents and target_resolved != destino_anime_resolved:
                        log.warning("Caminho ignorado por segurança no tar: %s", member.name)
                        continue

                    if modo == "episodio":
                        assert episodio_alvo is not None
                        if not member.isfile():
                            continue
                        if not _episodio_combina(
                            rel_path.as_posix(),
                            episodio_alvo,
                            match_substring=match_substring,
                        ):
                            continue

                        encontrou_alvo = True
                        if (
                            target_path.is_file()
                            and not force
                            and target_path.stat().st_size == member.size
                        ):
                            log.info(
                                "  Pulado (já existe com mesmo tamanho): %s (%s)",
                                rel_path.as_posix(),
                                format_bytes(member.size),
                            )
                            arquivos_pulados.append(target_path)
                        else:
                            log.info(
                                "  Extraindo episódio: %s (%s)...",
                                rel_path.as_posix(),
                                format_bytes(member.size),
                            )
                            extracted = tar.extractfile(member)
                            if extracted is None:
                                raise RuntimeError(f"Não foi possível ler '{member.name}' do stream tar.")
                            written = _escrever_membro_atomico(extracted, target_path, member.size)
                            if (
                                episodio_tamanho_esperado is not None
                                and written != episodio_tamanho_esperado
                            ):
                                target_path.unlink(missing_ok=True)
                                raise RuntimeError(
                                    f"Tamanho extraído de '{rel_path.as_posix()}' diverge do .meta.json: "
                                    f"extraído={written} B, esperado={episodio_tamanho_esperado} B."
                                )
                            arquivos_extraidos.append(target_path)

                        interrompido_antecipadamente = True
                        stop_event.set()
                        break

                    # Modo "todos": extrai pastas e arquivos preservando estrutura.
                    if member.isdir():
                        target_path.mkdir(parents=True, exist_ok=True)
                    elif member.isfile():
                        if (
                            target_path.is_file()
                            and not force
                            and target_path.stat().st_size == member.size
                        ):
                            log.info(
                                "  Pulado (já existe): %s (%s)",
                                rel_path.as_posix(),
                                format_bytes(member.size),
                            )
                            arquivos_pulados.append(target_path)
                            continue
                        extracted = tar.extractfile(member)
                        if extracted is None:
                            continue
                        _escrever_membro_atomico(extracted, target_path, member.size)
                        log.info(
                            "  Extraído: %s (%s)",
                            rel_path.as_posix(),
                            format_bytes(member.size),
                        )
                        arquivos_extraidos.append(target_path)
        except tarfile.TarError as exc:
            tar_error = exc

        if interrompido_antecipadamente:
            stop_event.set()
            try:
                gpg_proc.stdout.close()
            except OSError:
                pass
            if gpg_proc.poll() is None:
                gpg_proc.terminate()
                try:
                    gpg_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    gpg_proc.kill()
                    gpg_proc.wait()
            feeder_thread.join(timeout=10)
            stderr_thread.join(timeout=5)

            if anime.size_bytes > 0 and bytes_baixados < anime.size_bytes:
                pct_dl = (bytes_baixados / anime.size_bytes) * 100.0
                log.info(
                    "Download interrompido antecipadamente após extrair o episódio: %s baixados de %s (%.1f%%).",
                    format_bytes(bytes_baixados),
                    format_bytes(anime.size_bytes),
                    pct_dl,
                )
            return DownloadResult(
                anime=anime,
                modo=modo,
                pasta_destino=destino_anime,
                arquivos_extraidos=arquivos_extraidos,
                arquivos_pulados=arquivos_pulados,
                bytes_baixados=bytes_baixados,
                bytes_totais_tar=anime.size_bytes,
                interrompido_antecipadamente=True,
                integridade_verificada=True,
                episodio_alvo=episodio_alvo,
            )

        # Download completo: drena eventual padding final do tar para o gpg validar MDC e sair com 0.
        try:
            while gpg_proc.stdout.read(65536):
                pass
        except OSError:
            pass
        try:
            gpg_proc.stdout.close()
        except OSError:
            pass

        feeder_thread.join(timeout=30)
        gpg_rc = gpg_proc.wait()
        stderr_thread.join(timeout=5)

        if feeder_error[0] is not None:
            raise feeder_error[0]

        if gpg_rc != 0:
            err_txt = b"".join(gpg_stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"Falha ao descriptografar '{anime.arquivo_tar}' (gpg código {gpg_rc}; "
                f"verifique ANIME_CRYPTO_PASSPHRASE): {err_txt or 'sem detalhes'}"
            )

        if tar_error is not None:
            raise RuntimeError(f"Erro ao ler stream tar de '{anime.arquivo_tar}': {tar_error}") from tar_error

        # Valida integridade completa do arquivo baixado (tamanho + MD5 do Drive + SHA-256 do meta).
        if anime.size_bytes > 0 and bytes_baixados != anime.size_bytes:
            raise RuntimeError(
                f"Tamanho baixado de '{anime.arquivo_tar}' diverge do Google Drive: "
                f"baixado={bytes_baixados} B, esperado={anime.size_bytes} B."
            )
        if anime.md5_checksum and md5_hasher.hexdigest().lower() != anime.md5_checksum.lower():
            raise RuntimeError(
                f"MD5 baixado de '{anime.arquivo_tar}' diverge do Google Drive: "
                f"baixado={md5_hasher.hexdigest().lower()}, esperado={anime.md5_checksum.lower()}."
            )
        if (
            detalhes.sha256_esperado
            and sha256_hasher.hexdigest().lower() != detalhes.sha256_esperado.lower()
        ):
            raise RuntimeError(
                f"SHA-256 baixado de '{anime.arquivo_tar}' diverge do .meta.json: "
                f"baixado={sha256_hasher.hexdigest().lower()}, esperado={detalhes.sha256_esperado.lower()}."
            )

        if modo == "episodio" and not encontrou_alvo:
            raise FileNotFoundError(
                f"Episódio '{episodio_alvo}' não encontrado dentro de '{anime.arquivo_tar}'."
            )

        return DownloadResult(
            anime=anime,
            modo=modo,
            pasta_destino=destino_anime,
            arquivos_extraidos=arquivos_extraidos,
            arquivos_pulados=arquivos_pulados,
            bytes_baixados=bytes_baixados,
            bytes_totais_tar=anime.size_bytes,
            interrompido_antecipadamente=False,
            integridade_verificada=True,
            episodio_alvo=episodio_alvo,
        )

    except BaseException:
        stop_event.set()
        if gpg_proc is not None and gpg_proc.poll() is None:
            gpg_proc.kill()
            gpg_proc.wait()
        if feeder_thread is not None and feeder_thread.is_alive():
            feeder_thread.join(timeout=5)
        raise
    finally:
        if r_fd >= 0:
            os.close(r_fd)
        if w_fd >= 0:
            os.close(w_fd)


def baixar_comparacao_episodio(
    client: Any,
    detalhes: AnimeDetails,
    pasta_original: list[str],
    dir_destino: Path,
    passphrase: str,
    *,
    episodio_reencodado: str,
    episodio_original: str | None = None,
    tamanho_reencodado_esperado: int | None = None,
    tamanho_original_esperado: int | None = None,
    episodio_info: EpisodeInfo | None = None,
    match_substring: bool = False,
    force: bool = False,
    logger: logging.Logger | None = None,
) -> ComparisonResult:
    """Baixa o episódio ORIGINAL e o REENCODADO lado a lado em <destino>/<Anime>/comparacao/."""
    log = logger or logging.getLogger("reencoding_animes.download")
    pasta_orig_label = "/".join(pasta_original)
    nome_tar_orig = detalhes.arquivo_original or detalhes.anime.arquivo_tar

    original_remote = buscar_anime_original(client, pasta_original, nome_tar_orig)
    if original_remote is None:
        raise FileNotFoundError(
            f"Pacote original '{nome_tar_orig}' não encontrado em '{pasta_orig_label}' no Google Drive. "
            "Verifique --pasta-original ou se o arquivo original ainda está na conta."
        )

    # Garante que ambos os arquivos sejam salvos sob a mesma pasta <Anime>/comparacao/.
    original_para_destino = RemoteAnime(
        nome_base=detalhes.anime.nome_base,
        arquivo_tar=original_remote.arquivo_tar,
        drive_file_id=original_remote.drive_file_id,
        size_bytes=original_remote.size_bytes,
        md5_checksum=original_remote.md5_checksum,
        modified_time=original_remote.modified_time,
        meta_file_id=None,
    )
    detalhes_original = AnimeDetails(
        anime=original_para_destino,
        nome_pasta=detalhes.nome_pasta,
    )

    alvo_orig = episodio_original or episodio_reencodado
    pasta_comparacao = dir_destino / detalhes.anime.nome_base / "comparacao"

    log.info("\n[1/2] Baixando episódio ORIGINAL de '%s/%s'...", pasta_orig_label, original_remote.arquivo_tar)
    res_orig = baixar_e_extrair_streaming(
        client=client,
        detalhes=detalhes_original,
        dir_destino=dir_destino,
        passphrase=passphrase,
        episodio_alvo=alvo_orig,
        episodio_tamanho_esperado=tamanho_original_esperado,
        match_substring=match_substring,
        subpasta_destino_extra="comparacao",
        sufixo_nome_arquivo="__ORIGINAL",
        force=force,
        logger=log,
    )

    log.info("\n[2/2] Baixando episódio REENCODADO de '%s'...", detalhes.anime.arquivo_tar)
    res_reenc = baixar_e_extrair_streaming(
        client=client,
        detalhes=detalhes,
        dir_destino=dir_destino,
        passphrase=passphrase,
        episodio_alvo=episodio_reencodado,
        episodio_tamanho_esperado=tamanho_reencodado_esperado,
        match_substring=match_substring,
        subpasta_destino_extra="comparacao",
        sufixo_nome_arquivo="__REENCODADO",
        force=force,
        logger=log,
    )

    return ComparisonResult(
        anime_reencodado=detalhes.anime,
        anime_original=original_remote,
        pasta_comparacao=pasta_comparacao,
        resultado_original=res_orig,
        resultado_reencodado=res_reenc,
        episodio_info=episodio_info,
    )
