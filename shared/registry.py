"""Registro local permanente de pacotes enviados ao Google Drive e limpos localmente."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

REGISTRY_SCHEMA_VERSION = 1
DEFAULT_REGISTRY_REL_PATH = Path("registro") / "historico_envios.json"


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


class UploadRegistry:
    """Mantém o histórico persistente de todos os animes enviados e limpos localmente."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {
                "versao_schema": REGISTRY_SCHEMA_VERSION,
                "atualizado_em": None,
                "itens": {},
            }
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Erro ao ler registro local '{self.path}': {exc}") from exc

        if not isinstance(raw, dict) or not isinstance(raw.get("itens"), dict):
            raise RuntimeError(f"Formato inválido no registro local '{self.path}'.")
        return raw

    def _save(self) -> None:
        self._data["versao_schema"] = REGISTRY_SCHEMA_VERSION
        self._data["atualizado_em"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _atomic_write_json(self.path, self._data)

    @property
    def itens(self) -> dict[str, dict[str, Any]]:
        return self._data["itens"]

    def get(self, arquivo_tar: str) -> dict[str, Any] | None:
        item = self.itens.get(arquivo_tar)
        return dict(item) if isinstance(item, dict) else None

    def registrar_envio(
        self,
        *,
        arquivo_tar: str,
        nome_pasta: str | None,
        caminho_origem: str | None,
        caminho_tar_local: str | None,
        caminho_meta_local: str | None,
        tamanho_original_bytes: int | None,
        tamanho_tar_bytes: int,
        sha256_tar: str | None,
        md5_tar: str,
        drive_file_id: str,
        drive_meta_file_id: str | None,
        pasta_remota: str,
        enviado_em: str | None = None,
    ) -> dict[str, Any]:
        """Registra ou atualiza um pacote enviado com sucesso para o Google Drive."""
        existente = self.itens.get(arquivo_tar)
        ja_limpo = isinstance(existente, dict) and existente.get("status") == "limpo"

        now_iso = enviado_em or datetime.now().astimezone().isoformat(timespec="seconds")
        entry: dict[str, Any] = {
            "arquivo_tar": arquivo_tar,
            "nome_pasta": nome_pasta or (existente.get("nome_pasta") if existente else None),
            "caminho_origem": caminho_origem or (existente.get("caminho_origem") if existente else None),
            "caminho_tar_local": caminho_tar_local or (existente.get("caminho_tar_local") if existente else None),
            "caminho_meta_local": caminho_meta_local or (existente.get("caminho_meta_local") if existente else None),
            "tamanho_original_bytes": (
                tamanho_original_bytes
                if tamanho_original_bytes is not None
                else (existente.get("tamanho_original_bytes") if existente else None)
            ),
            "tamanho_tar_bytes": tamanho_tar_bytes,
            "sha256_tar": sha256_tar or (existente.get("sha256_tar") if existente else None),
            "md5_tar": md5_tar.lower(),
            "drive_file_id": drive_file_id,
            "drive_meta_file_id": drive_meta_file_id or (existente.get("drive_meta_file_id") if existente else None),
            "pasta_remota": pasta_remota,
            "enviado_em": now_iso,
            "status": "limpo" if ja_limpo else "enviado",
            "limpo_em": existente.get("limpo_em") if ja_limpo and existente else None,
            "tar_removido": bool(existente.get("tar_removido")) if ja_limpo and existente else False,
            "origem_removida": bool(existente.get("origem_removida")) if ja_limpo and existente else False,
            "espaco_liberado_bytes": int(existente.get("espaco_liberado_bytes", 0)) if ja_limpo and existente else 0,
        }
        self.itens[arquivo_tar] = entry
        self._save()
        return dict(entry)

    def registrar_limpeza(
        self,
        arquivo_tar: str,
        *,
        tar_removido: bool,
        origem_removida: bool,
        espaco_liberado_bytes: int,
        caminho_meta_arquivado: str | None = None,
    ) -> dict[str, Any]:
        """Marca um item do registro como definitivamente limpo no disco local."""
        entry = self.itens.get(arquivo_tar)
        if not isinstance(entry, dict):
            raise KeyError(f"Item '{arquivo_tar}' não encontrado no registro '{self.path}'.")

        entry["status"] = "limpo"
        entry["limpo_em"] = datetime.now().astimezone().isoformat(timespec="seconds")
        entry["tar_removido"] = tar_removido
        entry["origem_removida"] = origem_removida
        entry["espaco_liberado_bytes"] = espaco_liberado_bytes
        if caminho_meta_arquivado is not None:
            entry["caminho_meta_local"] = caminho_meta_arquivado
        self._save()
        return dict(entry)

    def sincronizar_pasta_enviados(self, pasta_enviados: Path) -> int:
        """Importa para o registro quaisquer .meta.json já presentes em enviados/ ainda não registrados."""
        if not pasta_enviados.is_dir():
            return 0

        importados = 0
        for meta_path in sorted(pasta_enviados.glob("*.meta.json"), key=lambda p: p.name.lower()):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue

            upload_info = meta.get("upload_gdrive")
            if not isinstance(upload_info, dict) or not upload_info.get("drive_file_id"):
                continue

            arquivo_tar = meta.get("arquivo_criptografado")
            if not isinstance(arquivo_tar, str) or not arquivo_tar.endswith(".tar.gpg"):
                continue

            # Se já está marcado como limpo no registro, nunca reverte!
            existente = self.itens.get(arquivo_tar)
            if isinstance(existente, dict) and existente.get("status") == "limpo":
                continue

            tar_local = pasta_enviados / arquivo_tar
            md5 = str(upload_info.get("md5_verificado") or meta.get("md5_criptografado") or "").lower()
            tamanho_tar = int(
                meta.get("tamanho_criptografado_bytes")
                or (tar_local.stat().st_size if tar_local.is_file() else 0)
            )

            self.registrar_envio(
                arquivo_tar=arquivo_tar,
                nome_pasta=meta.get("nome_pasta"),
                caminho_origem=meta.get("caminho_origem"),
                caminho_tar_local=str(tar_local),
                caminho_meta_local=str(meta_path),
                tamanho_original_bytes=meta.get("tamanho_original_bytes"),
                tamanho_tar_bytes=tamanho_tar,
                sha256_tar=meta.get("sha256_criptografado"),
                md5_tar=md5,
                drive_file_id=str(upload_info["drive_file_id"]),
                drive_meta_file_id=None,
                pasta_remota=str(upload_info.get("pasta_remota") or "Animes/original"),
                enviado_em=upload_info.get("enviado_em"),
            )
            importados += 1

        return importados
