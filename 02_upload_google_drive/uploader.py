"""Pipeline do Módulo 02: envia pacotes de entrada/ para Animes/original no Google Drive."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from gdrive import (
    DriveQuota,
    DriveUploadResult,
    GoogleDriveClient,
    compute_file_md5,
)
from shared.registry import UploadRegistry


class UploadStatus(str, Enum):
    ENVIADO = "enviado"
    JA_EXISTIA = "ja_existia"
    SIMULADO = "simulado"
    ERRO = "erro"


@dataclass
class PendingPackage:
    nome_base: str
    arquivo_gpg: Path
    arquivo_meta: Path | None
    tamanho_bytes: int


@dataclass
class UploadItemResult:
    pacote: PendingPackage
    status: UploadStatus
    drive_file_id: str | None = None
    drive_meta_file_id: str | None = None
    destino_local_gpg: Path | None = None
    destino_local_meta: Path | None = None
    mensagem: str = ""


@dataclass
class UploadBatchSummary:
    pasta_remota: str = ""
    drive_folder_id: str | None = None
    resultados: list[UploadItemResult] = field(default_factory=list)

    @property
    def enviados(self) -> list[UploadItemResult]:
        return [r for r in self.resultados if r.status == UploadStatus.ENVIADO]

    @property
    def ja_existiam(self) -> list[UploadItemResult]:
        return [r for r in self.resultados if r.status == UploadStatus.JA_EXISTIA]

    @property
    def simulados(self) -> list[UploadItemResult]:
        return [r for r in self.resultados if r.status == UploadStatus.SIMULADO]

    @property
    def erros(self) -> list[UploadItemResult]:
        return [r for r in self.resultados if r.status == UploadStatus.ERRO]

    @property
    def teve_erros(self) -> bool:
        return len(self.erros) > 0


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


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


class SessionStore:
    """Persiste URIs de sessões resumíveis em state/sessions.json para retomar uploads interrompidos."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def get_uri(self, key: str, md5: str, size: int) -> str | None:
        entry = self._data.get(key)
        if not isinstance(entry, dict):
            return None
        if entry.get("md5") == md5 and entry.get("size") == size:
            uri = entry.get("uri")
            return str(uri) if isinstance(uri, str) and uri else None
        return None

    def save_uri(self, key: str, uri: str, md5: str, size: int) -> None:
        self._data[key] = {
            "uri": uri,
            "md5": md5,
            "size": size,
            "atualizado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        _atomic_write_json(self.path, self._data)

    def clear_uri(self, key: str) -> None:
        if key in self._data:
            del self._data[key]
            _atomic_write_json(self.path, self._data)


def listar_pacotes_pendentes(pasta_entrada: Path) -> list[PendingPackage]:
    """Lista todos os pacotes .tar.gpg prontos na pasta de entrada (ignora temporários)."""
    if not pasta_entrada.is_dir():
        return []

    pacotes: list[PendingPackage] = []
    for entry in sorted(pasta_entrada.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file() or not entry.name.endswith(".tar.gpg"):
            continue
        nome_base = entry.name[: -len(".tar.gpg")]
        meta_candidate = pasta_entrada / f"{nome_base}.meta.json"
        pacotes.append(
            PendingPackage(
                nome_base=nome_base,
                arquivo_gpg=entry,
                arquivo_meta=meta_candidate if meta_candidate.is_file() else None,
                tamanho_bytes=entry.stat().st_size,
            )
        )
    return pacotes


def _ler_meta_json(meta_path: Path | None) -> dict[str, Any] | None:
    if meta_path is None or not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _obter_md5_pacote(pacote: PendingPackage, meta: dict[str, Any] | None, logger: logging.Logger) -> str:
    if meta is not None:
        md5_meta = meta.get("md5_criptografado")
        size_meta = meta.get("tamanho_criptografado_bytes")
        if (
            isinstance(md5_meta, str)
            and len(md5_meta) == 32
            and size_meta == pacote.tamanho_bytes
        ):
            return md5_meta.lower()

    logger.info("Calculando MD5 local de '%s'...", pacote.arquivo_gpg.name)
    return compute_file_md5(pacote.arquivo_gpg)


def _mover_arquivo(origem: Path, pasta_destino: Path) -> Path:
    pasta_destino.mkdir(parents=True, exist_ok=True)
    destino = pasta_destino / origem.name
    try:
        os.replace(origem, destino)
    except OSError:
        shutil.move(str(origem), str(destino))
    return destino


def _make_progress_logger(nome: str, logger: logging.Logger):
    ultimo_marco = -1

    def _on_progress(enviado: int, total: int) -> None:
        nonlocal ultimo_marco
        if total <= 0:
            return
        pct = int((enviado * 100) // total)
        marco = (pct // 10) * 10
        if marco > ultimo_marco or enviado >= total:
            ultimo_marco = marco
            logger.info(
                "  Progresso '%s': %d%% (%s / %s)",
                nome,
                min(pct, 100),
                format_bytes(enviado),
                format_bytes(total),
            )

    return _on_progress


def executar_upload_lote(
    pasta_entrada: Path,
    pasta_enviados: Path,
    state_dir: Path,
    client: GoogleDriveClient | None,
    *,
    registry_path: Path | None = None,
    pasta_remota_label: str = "Animes/original",
    enviar_meta: bool = True,
    dry_run: bool = False,
    logger: logging.Logger | None = None,
) -> UploadBatchSummary:
    """Envia todos os .tar.gpg (e .meta.json) de pasta_entrada para Animes/original e move para enviados/."""
    log = logger or logging.getLogger("reencoding_animes.upload")
    summary = UploadBatchSummary(pasta_remota=pasta_remota_label)

    pacotes = listar_pacotes_pendentes(pasta_entrada)
    if not pacotes:
        log.info("Nenhum arquivo .tar.gpg pendente em '%s'. Nada a enviar.", pasta_entrada)
        return summary

    if dry_run:
        for idx, pacote in enumerate(pacotes, start=1):
            extra = f" + {pacote.arquivo_meta.name}" if (enviar_meta and pacote.arquivo_meta) else ""
            log.info(
                "[%d/%d] [DRY-RUN] ENVIARIA '%s'%s (%s) -> Google Drive '%s' e moveria para '%s'",
                idx,
                len(pacotes),
                pacote.arquivo_gpg.name,
                extra,
                format_bytes(pacote.tamanho_bytes),
                pasta_remota_label,
                pasta_enviados,
            )
            summary.resultados.append(
                UploadItemResult(
                    pacote=pacote,
                    status=UploadStatus.SIMULADO,
                    mensagem="Simulação de upload.",
                )
            )
        return summary

    if client is None:
        raise RuntimeError("Cliente GoogleDriveClient obrigatório fora do modo --dry-run.")

    quota: DriveQuota = client.get_quota()
    if quota.free_bytes is not None:
        log.info(
            "Conta Google Drive: %s | Espaço livre: %s",
            quota.user_email,
            format_bytes(quota.free_bytes),
        )
    else:
        log.info("Conta Google Drive: %s | Espaço: ilimitado/não informado", quota.user_email)

    _root_id, target_folder_id = client.ensure_animes_original_folder()
    summary.drive_folder_id = target_folder_id
    log.info("Pasta de destino no Google Drive: %s (id=%s)", pasta_remota_label, target_folder_id)

    sessions = SessionStore(state_dir / "sessions.json")
    registry = UploadRegistry(registry_path) if registry_path is not None else None
    free_bytes_restantes = quota.free_bytes
    total = len(pacotes)

    for idx, pacote in enumerate(pacotes, start=1):
        prefixo = f"[{idx}/{total}]"
        nome_gpg = pacote.arquivo_gpg.name
        log.info(
            "%s Preparando upload de '%s' (%s)...",
            prefixo,
            nome_gpg,
            format_bytes(pacote.tamanho_bytes),
        )

        try:
            meta = _ler_meta_json(pacote.arquivo_meta)
            expected_md5 = _obter_md5_pacote(pacote, meta, log)

            # Verifica espaço livre apenas se o arquivo ainda não existir íntegro no Drive.
            if free_bytes_restantes is not None and pacote.tamanho_bytes > free_bytes_restantes:
                existente = client.find_item_in_folder(nome_gpg, target_folder_id)
                ja_ok_no_drive = (
                    existente is not None
                    and str(existente.get("md5Checksum", "")).lower() == expected_md5
                    and int(existente.get("size", -1)) == pacote.tamanho_bytes
                )
                if not ja_ok_no_drive:
                    raise RuntimeError(
                        f"Espaço insuficiente no Google Drive para '{nome_gpg}': "
                        f"necessário {format_bytes(pacote.tamanho_bytes)}, "
                        f"disponível {format_bytes(free_bytes_restantes)}."
                    )

            saved_uri = sessions.get_uri(nome_gpg, md5=expected_md5, size=pacote.tamanho_bytes)

            def _on_session_uri(uri: str, _key: str = nome_gpg, _md5: str = expected_md5, _sz: int = pacote.tamanho_bytes) -> None:
                sessions.save_uri(_key, uri=uri, md5=_md5, size=_sz)

            result_gpg: DriveUploadResult = client.upload_file_resumable(
                local_path=pacote.arquivo_gpg,
                remote_name=nome_gpg,
                parent_id=target_folder_id,
                expected_md5=expected_md5,
                resumable_uri=saved_uri,
                on_session_uri=_on_session_uri,
                on_progress=_make_progress_logger(nome_gpg, log),
                mime_type="application/octet-stream",
            )
            sessions.clear_uri(nome_gpg)

            if not result_gpg.ja_existia and free_bytes_restantes is not None:
                free_bytes_restantes = max(0, free_bytes_restantes - result_gpg.size_bytes)

            drive_meta_id: str | None = None
            if pacote.arquivo_meta is not None:
                # Registra dados do upload no .meta.json local antes de subir e arquivar.
                meta_atualizado = dict(meta) if meta is not None else {}
                meta_atualizado["upload_gdrive"] = {
                    "drive_file_id": result_gpg.file_id,
                    "pasta_remota": pasta_remota_label,
                    "drive_folder_id": target_folder_id,
                    "md5_verificado": result_gpg.md5_checksum,
                    "enviado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
                }
                _atomic_write_json(pacote.arquivo_meta, meta_atualizado)

                if enviar_meta:
                    meta_md5 = compute_file_md5(pacote.arquivo_meta)
                    result_meta = client.upload_file_resumable(
                        local_path=pacote.arquivo_meta,
                        remote_name=pacote.arquivo_meta.name,
                        parent_id=target_folder_id,
                        expected_md5=meta_md5,
                        mime_type="application/json",
                        overwrite_if_different=True,
                    )
                    drive_meta_id = result_meta.file_id

            destino_gpg = _mover_arquivo(pacote.arquivo_gpg, pasta_enviados)
            destino_meta = (
                _mover_arquivo(pacote.arquivo_meta, pasta_enviados)
                if pacote.arquivo_meta is not None
                else None
            )

            if registry is not None:
                registry.registrar_envio(
                    arquivo_tar=nome_gpg,
                    nome_pasta=(meta.get("nome_pasta") if meta else pacote.nome_base),
                    caminho_origem=(meta.get("caminho_origem") if meta else None),
                    caminho_tar_local=str(destino_gpg),
                    caminho_meta_local=str(destino_meta) if destino_meta else None,
                    tamanho_original_bytes=(meta.get("tamanho_original_bytes") if meta else None),
                    tamanho_tar_bytes=result_gpg.size_bytes,
                    sha256_tar=(meta.get("sha256_criptografado") if meta else None),
                    md5_tar=result_gpg.md5_checksum,
                    drive_file_id=result_gpg.file_id,
                    drive_meta_file_id=drive_meta_id,
                    pasta_remota=pasta_remota_label,
                )

            status = UploadStatus.JA_EXISTIA if result_gpg.ja_existia else UploadStatus.ENVIADO
            acao_log = "JÁ EXISTIA NO DRIVE (movido para enviados/)" if result_gpg.ja_existia else "ENVIADO E VERIFICADO"
            log.info(
                "%s %s: %s (drive_id=%s | MD5=%s) -> %s",
                prefixo,
                acao_log,
                nome_gpg,
                result_gpg.file_id,
                result_gpg.md5_checksum,
                destino_gpg,
            )
            summary.resultados.append(
                UploadItemResult(
                    pacote=pacote,
                    status=status,
                    drive_file_id=result_gpg.file_id,
                    drive_meta_file_id=drive_meta_id,
                    destino_local_gpg=destino_gpg,
                    destino_local_meta=destino_meta,
                    mensagem=acao_log,
                )
            )

        except Exception as exc:
            msg = f"Falha no upload de '{nome_gpg}': {exc}"
            log.error("%s %s", prefixo, msg)
            summary.resultados.append(
                UploadItemResult(
                    pacote=pacote,
                    status=UploadStatus.ERRO,
                    mensagem=msg,
                )
            )

    return summary
